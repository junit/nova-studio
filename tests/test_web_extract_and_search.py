"""Tests for upgraded web_fetch extraction/redirects/gzip and pluggable web_search."""

from __future__ import annotations

import gzip
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.agent import web_access
from core.agent.bot_manager import BotManager
from core.agent.web_extract import extract_web_content
from core.agent.web_policy import WebAccessError, WebFetchPolicy
from core.agent.web_search import (
    WebSearchConfig,
    WebSearchError,
    execute_web_search,
    load_web_search_config,
    masked_web_search_config,
    save_web_search_config,
)
from core.runtime_context import (
    AuthScope,
    is_untrusted_web_tainted,
    runtime_auth_scope,
    runtime_is_admin,
    runtime_user_id,
    untrusted_web_taint_scope,
)


def _enter_scope(subject: str = "admin", tenant: str = "t1"):
    return (
        runtime_auth_scope.set(AuthScope(issuer="https://idp.test", tenant_id=tenant, subject=subject)),
        runtime_user_id.set(subject),
        runtime_is_admin.set(True),
    )


def _exit_scope(tokens):
    ts, tu, ta = tokens
    runtime_is_admin.reset(ta)
    runtime_user_id.reset(tu)
    runtime_auth_scope.reset(ts)


def test_extract_web_content_html_markdown_meta_and_spa():
    noisy_html = """
    <html>
      <head>
        <title>深入理解容器沙箱</title>
        <meta name="author" content="Alice">
        <meta property="article:published_time" content="2026-12-01">
        <meta name="description" content="双沙箱架构实战">
      </head>
      <body>
        <nav><a href="/home">首页</a><a href="/pricing">定价</a></nav>
        <div class="sidebar">侧边栏推荐链接</div>
        <article>
          <h1>双沙箱架构</h1>
          <p>这是正文第一段，包含 <a href="/docs/guide">指南链接</a> 和 <code>runsc</code>。</p>
          <pre><code class="language-python">print("hello")</code></pre>
          <table>
            <tr><th>沙箱</th><th>网络</th></tr>
            <tr><td>Python</td><td>none</td></tr>
          </table>
        </article>
        <footer>© 2026 Nova Studio</footer>
        <script>alert('evil')</script>
      </body>
    </html>
    """
    res = extract_web_content(
        noisy_html,
        content_type="text/html",
        base_url="https://docs.example.com/blog/sandbox",
    )
    assert res["title"] == "深入理解容器沙箱"
    assert res["metadata"]["author"] == "Alice"
    assert res["metadata"]["published_at"] == "2026-12-01"
    assert res["js_required"] is False
    md = res["markdown"]
    assert "# 双沙箱架构" in md
    assert "[指南链接](https://docs.example.com/docs/guide)" in md
    assert "```python" in md and 'print("hello")' in md
    assert "| 沙箱 | 网络 |" in md
    assert "首页" not in md
    assert "侧边栏推荐链接" not in md
    assert "2026 Nova Studio" not in md
    assert "alert" not in md

    # SPA empty shell detection
    spa_html = """
    <html><head><title>App</title></head>
    <body><div id="root"></div><noscript>Please enable JavaScript to run this app.</noscript><script src="/app.js"></script></body>
    </html>
    """
    spa_res = extract_web_content(spa_html, content_type="text/html")
    assert spa_res["js_required"] is True

    # JSON pretty-print
    json_res = extract_web_content('{"a":1,"msg":"你好"}', content_type="application/json")
    assert '  "msg": "你好"' in json_res["text"]

    # RSS feed summary
    rss_xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Tech Feed</title>
      <item><title>Post One</title><link>https://example.com/1</link><pubDate>Mon, 01 Dec 2026</pubDate><description>Summary 1</description></item>
    </channel></rss>"""
    rss_res = extract_web_content(rss_xml, content_type="application/rss+xml")
    assert rss_res["title"] == "Tech Feed"
    assert "**[Post One](https://example.com/1)**" in rss_res["markdown"]
    assert "Summary 1" in rss_res["markdown"]


class _UpgradedHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/r1":
            self.send_response(302)
            self.send_header("Location", "/final")
            self.end_headers()
            return
        if self.path == "/r-evil":
            self.send_response(302)
            self.send_header("Location", "https://evil.example.test/steal")
            self.end_headers()
            return
        if self.path == "/loop":
            self.send_response(302)
            self.send_header("Location", "/loop")
            self.end_headers()
            return
        if self.path == "/final":
            body = b"<html><title>Final</title><article><h1>Arrived</h1><p>Content after redirect.</p></article></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/gzip-ok":
            raw = b"<html><title>Gzip</title><p>Compressed hello world</p></html>"
            gz = gzip.compress(raw)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(gz)))
            self.end_headers()
            self.wfile.write(gz)
            return
        if self.path == "/gzip-bomb":
            raw = b"A" * 16_384
            gz = gzip.compress(raw)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(gz)))
            self.end_headers()
            self.wfile.write(gz)
            return
        if self.path == "/json":
            body = b'{"status":"ok","items":[1,2,3]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


@pytest.fixture(scope="module")
def upgraded_tls_server(tmp_path_factory):
    if not shutil.which("openssl"):
        pytest.skip("openssl required")
    root = tmp_path_factory.mktemp("web-up-tls")
    cert, key = root / "cert.pem", root / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-keyout", str(key), "-out", str(cert), "-subj", "/CN=pages.example.test",
            "-addext", "subjectAltName=DNS:pages.example.test",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), _UpgradedHandler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield server, cert
    server.shutdown()
    server.server_close()
    t.join(2)


def test_web_fetch_redirects_gzip_and_json(upgraded_tls_server, monkeypatch):
    server, cert = upgraded_tls_server
    port = server.server_port
    orig_ctx = ssl.create_default_context
    monkeypatch.setattr(web_access, "_resolve_public_addresses", lambda *a, **kw: [(socket.AF_INET, ("127.0.0.1", port))])
    monkeypatch.setattr(web_access.ssl, "create_default_context", lambda: orig_ctx(cafile=str(cert)))

    # Controlled redirect followed safely
    redir_policy = WebFetchPolicy(allowed_domains=["pages.example.test"], max_redirects=2)
    res = web_access._fetch_page("https://pages.example.test/r1", redir_policy)
    assert res["url"] == "https://pages.example.test/final"
    assert res["redirects"] == 1
    assert "Arrived" in res["markdown"]

    # Redirect to unapproved domain blocked
    with pytest.raises(WebAccessError, match="302"):
        web_access._fetch_page("https://pages.example.test/r-evil", redir_policy)

    # Redirect loop stopped at cap
    with pytest.raises(WebAccessError, match="超过上限"):
        web_access._fetch_page("https://pages.example.test/loop", redir_policy)

    # Safe gzip decompression when enabled
    gz_policy = WebFetchPolicy(allowed_domains=["pages.example.test"], max_response_bytes=2048, allow_compression=True)
    gz_res = web_access._fetch_page("https://pages.example.test/gzip-ok", gz_policy)
    assert "Compressed hello world" in gz_res["text"]

    # Anti-zip-bomb blocks oversized decompressed payload
    with pytest.raises(WebAccessError, match="防压缩炸弹"):
        web_access._fetch_page("https://pages.example.test/gzip-bomb", gz_policy)

    # JSON response supported
    json_res = web_access._fetch_page("https://pages.example.test/json", gz_policy)
    assert '"status": "ok"' in json_res["text"]


def _fake_http_client(response_json: dict, status_code: int = 200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = response_json
    client = MagicMock()
    client.post.return_value = resp
    client.get.return_value = resp
    return client


def test_web_search_providers_taint_and_config_routes(tmp_path, monkeypatch):
    # Stub outbound URL DNS resolution so mocked-client tests don't depend on local TUN Fake-IP DNS
    monkeypatch.setattr("core.agent.web_search.validate_model_base_url", lambda url: url)

    # Provider normalizers + taint guard
    with untrusted_web_taint_scope(inherit=False):
        assert not is_untrusted_web_tainted()
        tavily_res = execute_web_search(
            "Nova Studio",
            config=WebSearchConfig(provider="tavily", api_key="tvly-secret-123456"),
            http_client=_fake_http_client(
                {"results": [{"title": "Nova", "url": "https://example.com/n", "content": "desc", "published_date": "2026-12-01"}]}
            ),
        )
        assert is_untrusted_web_tainted()
        assert tavily_res["untrusted"] is True
        assert tavily_res["results"][0]["title"] == "Nova"

    bocha_res = execute_web_search(
        "直播",
        config=WebSearchConfig(provider="bocha", api_key="bocha-key-123456"),
        http_client=_fake_http_client(
            {"data": {"webPages": {"value": [{"name": "博查结果", "url": "https://example.com/b", "snippet": "摘要"}]}}}
        ),
    )
    assert bocha_res["results"][0]["title"] == "博查结果"

    brave_res = execute_web_search(
        "docker",
        config=WebSearchConfig(provider="brave", api_key="brave-key-123456"),
        http_client=_fake_http_client(
            {"web": {"results": [{"title": "Docker", "url": "https://docker.com", "description": "containers"}]}}
        ),
    )
    assert brave_res["results"][0]["url"] == "https://docker.com"

    searx_res = execute_web_search(
        "python",
        config=WebSearchConfig(provider="searxng", base_url="https://search.example.com"),
        http_client=_fake_http_client(
            {"results": [{"title": "Python", "url": "https://python.org", "content": "lang"}]}
        ),
    )
    assert searx_res["results"][0]["title"] == "Python"

    # Missing key fails clearly
    with pytest.raises(WebSearchError, match="API Key"):
        execute_web_search("x", config=WebSearchConfig(provider="tavily", api_key=""))

    # Masked config persistence & admin HTTP routes
    from apis import agent_dependencies, agent_runtime_routes
    from core.auth import CurrentUser, require_admin

    tokens = _enter_scope()
    orig_mgr = agent_dependencies.bot_manager
    try:
        mgr = BotManager(data_dir=str(tmp_path / "bots"))
        save_web_search_config(
            mgr.settings_store,
            provider="tavily",
            api_key="tvly-super-secret-9876",
            max_results=6,
            timeout_seconds=15,
        )
        masked = masked_web_search_config(mgr.settings_store)
        assert masked["has_api_key"] is True
        assert "super-secret" not in masked["api_key_masked"]
        assert load_web_search_config(mgr.settings_store).max_results == 6

        # Saving masked value preserves original key
        save_web_search_config(
            mgr.settings_store,
            provider="tavily",
            api_key=masked["api_key_masked"],
            max_results=4,
            timeout_seconds=12,
        )
        assert load_web_search_config(mgr.settings_store).api_key == "tvly-super-secret-9876"

        agent_dependencies.bot_manager = mgr
        app = FastAPI()
        app.include_router(agent_runtime_routes.router, prefix="/api/agent")
        app.dependency_overrides[require_admin] = lambda: CurrentUser(
            subject="admin",
            roles=frozenset({"admin"}),
            claims={"iss": "https://idp.test", "tenant_id": "t1"},
        )
        client = TestClient(app)

        r_get = client.get("/api/agent/web-search/config")
        assert r_get.status_code == 200
        assert r_get.json()["config"]["has_api_key"] is True
        assert len(r_get.json()["providers"]) == 4

        r_put = client.put(
            "/api/agent/web-search/config",
            json={"provider": "bocha", "api_key": "", "max_results": 8, "timeout_seconds": 10},
        )
        assert r_put.status_code == 200
        assert r_put.json()["config"]["provider"] == "bocha"
        assert r_put.json()["config"]["max_results"] == 8
        assert r_put.json()["config"]["has_api_key"] is True  # preserved

        r_clear = client.put(
            "/api/agent/web-search/config",
            json={"provider": "tavily", "clear_api_key": True, "max_results": 5, "timeout_seconds": 12},
        )
        assert r_clear.status_code == 200
        assert r_clear.json()["config"]["has_api_key"] is False
    finally:
        agent_dependencies.bot_manager = orig_mgr
        _exit_scope(tokens)


def test_web_fetch_first_class_tool_normalize_pdf_and_cache(monkeypatch, tmp_path):
    from core.agent.capabilities import CAPABILITY_CATALOG
    from core.agent.native_agent import _CORE_TOOL_NAMES
    from core.agent.web_access import WebFetchTool, _WEB_READ_CACHE, _cache_get, _cache_set
    from core.agent.web_extract import extract_pdf_bytes
    from core.agent.web_policy import normalize_llm_web_url, validate_web_url

    # 1. Promoted to first-class core tool
    web_def = next(d for d in CAPABILITY_CATALOG.definitions() if d.id == "web_fetch")
    assert "web_fetch" in web_def.tool_names
    assert "web_fetch" in web_def.exports
    assert "web_fetch" in _CORE_TOOL_NAMES
    assert WebFetchTool.concurrent_safe is True

    # 2. normalize_llm_web_url strips #fragment and percent-encodes UTF-8 paths
    policy = WebFetchPolicy(allowed_domains=["docs.example.test"], allow_http=True)
    norm_zh = normalize_llm_web_url("https://docs.example.test/指南/首页?q=测试#section-1")
    assert "#" not in norm_zh
    full_url, host, target = validate_web_url(norm_zh, policy)
    assert host == "docs.example.test" and "#" not in full_url and target.startswith("/%")

    # allow_http=True accepts http:// on port 80; default allow_http=False rejects it
    assert validate_web_url("http://docs.example.test/page", policy)[1] == "docs.example.test"
    with pytest.raises(WebAccessError):
        validate_web_url("http://docs.example.test/page", WebFetchPolicy(allowed_domains=["docs.example.test"]))

    # 3. Online PDF extraction via pypdf
    from unittest.mock import MagicMock, patch
    fake_page = MagicMock()
    fake_page.extract_text.return_value = "Quarterly Revenue: $123M"
    fake_reader = MagicMock()
    fake_reader.is_encrypted = False
    fake_reader.metadata = MagicMock(title="Q4 Report")
    fake_reader.pages = [fake_page]
    with patch("pypdf.PdfReader", return_value=fake_reader):
        pdf_res = extract_pdf_bytes(b"%PDF-1.4 fake", max_chars=2000)
    assert pdf_res["title"] == "Q4 Report"
    assert "Quarterly Revenue: $123M" in pdf_res["markdown"]
    assert pdf_res["metadata"]["pages"] == "1"

    # 4. Short-TTL cache hit returns cached copy
    _WEB_READ_CACHE.clear()
    ck = ("iss", "t1", "fp", "https://docs.example.test/cached")
    _cache_set(ck, {"url": "https://docs.example.test/cached", "text": "hello"})
    hit = _cache_get(ck)
    assert hit is not None and hit["text"] == "hello"


def test_webxtract_tiny_gbdt_integration_and_spa_fallback():
    from core.agent.web_extract import extract_web_content

    article_html = """
    <html>
      <head>
        <title>Understanding Quantized GBDT Extraction</title>
        <meta property="article:published_time" content="2026-10-12" />
      </head>
      <body>
        <header><nav><a href="/">Home</a><a href="/blog">Blog</a><a href="/about">About</a></nav></header>
        <article>
          <h1>Understanding Quantized GBDT Extraction</h1>
          <p class="byline">By Alice Example</p>
          <p>Modern web pages contain substantial navigation chrome, cookie banners, sidebars, and footer links that clutter language model context windows when passed verbatim without proper boilerplate removal.</p>
          <p>Using a compact gradient boosted decision tree checkpoint trained on HTML block features allows fast, deterministic, zero-network extraction directly on the CPU with only a tiny binary weight file.</p>
          <p>When paired with a clean fallback heuristic and SPA shell detection, the extractor handles prose articles, documentation pages, JSON payloads, RSS feeds, and online PDFs reliably across languages.</p>
        </article>
        <footer><p>Copyright 2026 Example Inc. All rights reserved.</p></footer>
      </body>
    </html>
    """
    res = extract_web_content(article_html, content_type="text/html", base_url="https://example.com/article")
    assert "gbdt_confidence" in res["metadata"]
    assert res["metadata"]["extractor"] in {"webxtract-tiny-gbdt", "dom-heuristic"}
    assert "gradient boosted decision tree" in res["text"]
    assert res["js_required"] is False

    # SPA empty shell must still be flagged and skip GBDT body override.
    spa_html = '<html><body><div id="root"></div><script src="/bundle.js"></script><script src="/vendor.js"></script></body></html>'
    spa = extract_web_content(spa_html, content_type="text/html", base_url="https://example.com/app")
    assert spa["js_required"] is True
    assert spa["metadata"]["extractor"] == "dom-heuristic"
