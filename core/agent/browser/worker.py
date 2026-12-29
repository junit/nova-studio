"""Isolated container-side Chromium + Playwright RPC worker.

Communicates over fd-isolated 4-byte length-prefixed JSON-RPC frames so Chromium
warnings on stdout/stderr never corrupt framing. Exposes ONLY fixed, reviewed
browser operations (no arbitrary JS eval, no raw CDP).
"""

from __future__ import annotations

import base64
from collections import deque
import fnmatch
import os
import re
import select
import shutil
import socket
import struct
import subprocess
import sys
import time
from contextlib import suppress
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

try:
    from ..executor_transport import decode_message, encode_message
except ImportError:
    _HERE = os.path.dirname(os.path.abspath(__file__))
    if _HERE not in sys.path:
        sys.path.insert(0, _HERE)
    from executor_transport import decode_message, encode_message  # noqa: E402

MAX_IPC_BYTES = 16 * 1024 * 1024
_REF_RE = re.compile(r"^e\d+$")
_SENSITIVE_QUERY_KEYS_RE = re.compile(
    r"(token|key|secret|password|passwd|auth|sig|signature|cookie|session|jwt|ticket)",
    re.IGNORECASE,
)


def _sanitize_log_url(raw_url: str) -> str:
    text = str(raw_url or "").strip()
    if not text:
        return ""
    if text.startswith(("data:", "blob:")):
        return f"{text.split(':', 1)[0]}:[omitted]"
    try:
        parsed = urlsplit(text)
    except ValueError:
        return text[:400]
    netloc = parsed.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[-1]
    query = parsed.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        redacted = [
            (k, "[REDACTED]" if _SENSITIVE_QUERY_KEYS_RE.search(k) else v)
            for k, v in pairs
        ]
        query = urlencode(redacted, doseq=True)
    cleaned = urlunsplit((parsed.scheme, netloc, parsed.path, query, ""))
    return cleaned[:400]


def _validate_ref(ref: str) -> str:
    clean = str(ref or "").strip()
    if not _REF_RE.fullmatch(clean):
        raise ValueError(f"非法元素引用 ID: {clean!r}，仅允许 e1/e2 等数字索引")
    return clean


class _ProtocolChannel:
    def __init__(self, in_stream: Any, out_stream: Any) -> None:
        self._in = in_stream
        self._out = out_stream

    def send(self, message: dict[str, Any]) -> None:
        payload = encode_message(message, MAX_IPC_BYTES)
        self._out.write(struct.pack("!I", len(payload)) + payload)
        self._out.flush()

    def wait_readable(self, timeout: float = 1.0) -> bool:
        try:
            ready, _, _ = select.select([self._in], [], [], max(0.05, float(timeout)))
            return bool(ready)
        except (OSError, ValueError, TypeError):
            return True

    def recv(self) -> dict[str, Any]:
        header = self._read_exact(4)
        size = struct.unpack("!I", header)[0]
        if size > MAX_IPC_BYTES:
            raise ValueError("Browser IPC frame exceeds limit")
        return decode_message(self._read_exact(size), MAX_IPC_BYTES)

    def _read_exact(self, size: int) -> bytes:
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = self._in.read(remaining)
            if not chunk:
                raise EOFError("browser RPC stdin closed")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)


def _host_matches(host: str, patterns: list[str]) -> bool:
    norm = (host or "").strip().lower().rstrip(".")
    if not norm:
        return False
    for raw in patterns or []:
        pat = str(raw or "").strip().lower().rstrip(".")
        if not pat:
            continue
        if pat.startswith("*."):
            suffix = pat[1:]
            if norm.endswith(suffix) and len(norm) > len(suffix):
                return True
        elif fnmatch.fnmatchcase(norm, pat):
            return True
    return False


class _BrowserWorkerSession:
    def __init__(self) -> None:
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._page: Any = None
        self._policy: dict[str, Any] = {}
        self._refs: dict[str, dict[str, Any]] = {}
        self._console_logs: deque[dict[str, Any]] = deque(maxlen=200)
        self._network_logs: deque[dict[str, Any]] = deque(maxlen=200)
        self._attached_page_ids: set[int] = set()
        self._page_tab_ids: dict[int, int] = {}
        self._next_tab_id: int = 1
        self._desktop_procs: list[subprocess.Popen[Any]] = []
        self._live_desktop_ready: bool = False
        self._proxy_url: str = ""
        self._launch_args: list[str] = []

    def _attach_page_observers(self, page: Any) -> None:
        if page is None:
            return
        pid = id(page)
        if pid in self._attached_page_ids:
            return
        self._attached_page_ids.add(pid)
        if not hasattr(page, "on"):
            return

        def _on_console(msg: Any) -> None:
            with suppress(Exception):
                loc = getattr(msg, "location", None)
                loc_dict = loc if isinstance(loc, dict) else {}
                self._console_logs.append(
                    {
                        "ts": round(time.time(), 3),
                        "level": str(getattr(msg, "type", "log") or "log").lower(),
                        "text": str(getattr(msg, "text", "") or "")[:1000],
                        "url": _sanitize_log_url(str(loc_dict.get("url") or "")),
                        "line": loc_dict.get("lineNumber"),
                        "page_url": _sanitize_log_url(str(getattr(page, "url", "") or "")),
                    }
                )

        def _on_pageerror(exc: Any) -> None:
            with suppress(Exception):
                self._console_logs.append(
                    {
                        "ts": round(time.time(), 3),
                        "level": "pageerror",
                        "text": str(exc)[:1000],
                        "url": "",
                        "line": None,
                        "page_url": _sanitize_log_url(str(getattr(page, "url", "") or "")),
                    }
                )

        def _on_response(resp: Any) -> None:
            with suppress(Exception):
                req = getattr(resp, "request", None)
                status_code = int(getattr(resp, "status", 0) or 0)
                headers = getattr(resp, "headers", None)
                ctype = str((headers.get("content-type") if isinstance(headers, dict) else "") or "")[:120]
                self._network_logs.append(
                    {
                        "ts": round(time.time(), 3),
                        "method": str(getattr(req, "method", "GET") or "GET").upper(),
                        "url": _sanitize_log_url(
                            str(getattr(resp, "url", "") or getattr(req, "url", "") or "")
                        ),
                        "status": status_code,
                        "ok": 200 <= status_code < 400,
                        "resource_type": str(getattr(req, "resource_type", "") or ""),
                        "content_type": ctype,
                        "failed": status_code >= 400,
                        "error": "",
                    }
                )

        def _on_requestfailed(req: Any) -> None:
            with suppress(Exception):
                failure = getattr(req, "failure", None)
                self._network_logs.append(
                    {
                        "ts": round(time.time(), 3),
                        "method": str(getattr(req, "method", "GET") or "GET").upper(),
                        "url": _sanitize_log_url(str(getattr(req, "url", "") or "")),
                        "status": 0,
                        "ok": False,
                        "resource_type": str(getattr(req, "resource_type", "") or ""),
                        "content_type": "",
                        "failed": True,
                        "error": str(failure or "request_failed")[:300],
                    }
                )

        with suppress(Exception):
            page.on("console", _on_console)
        with suppress(Exception):
            page.on("pageerror", _on_pageerror)
        with suppress(Exception):
            page.on("response", _on_response)
        with suppress(Exception):
            page.on("requestfailed", _on_requestfailed)

    def _wait_for_port(self, host: str, port: int, timeout: float = 4.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with suppress(OSError):
                with socket.create_connection((host, port), timeout=0.3):
                    return True
            time.sleep(0.1)
        return False

    def _stop_live_desktop(self) -> None:
        procs = list(reversed(self._desktop_procs))
        self._desktop_procs.clear()
        self._live_desktop_ready = False
        for proc in procs:
            with suppress(Exception):
                proc.terminate()
        for proc in procs:
            with suppress(Exception):
                proc.wait(timeout=1.5)
        for proc in procs:
            if proc.poll() is None:
                with suppress(Exception):
                    proc.kill()
        with suppress(OSError):
            os.remove("/tmp/.nova_vncpass")

    def _start_live_desktop(self, vnc_password: str) -> bool:
        if self._live_desktop_ready:
            return True
        xvfb_bin = shutil.which("Xvfb")
        x11vnc_bin = shutil.which("x11vnc")
        websockify_bin = shutil.which("websockify")
        if not (xvfb_bin and x11vnc_bin and websockify_bin and os.path.isdir("/usr/share/novnc")):
            return False

        started: list[subprocess.Popen[Any]] = []
        try:
            xvfb = subprocess.Popen(
                [xvfb_bin, ":99", "-screen", "0", "1280x800x24", "-ac", "-nolisten", "tcp"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={**os.environ, "HOME": "/tmp"},
            )
            started.append(xvfb)
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline and not os.path.exists("/tmp/.X11-unix/X99"):
                if xvfb.poll() is not None:
                    raise RuntimeError("Xvfb exited early")
                time.sleep(0.05)
            if not os.path.exists("/tmp/.X11-unix/X99"):
                raise RuntimeError("Xvfb display socket not ready")

            xsetroot_bin = shutil.which("xsetroot")
            if xsetroot_bin:
                with suppress(Exception):
                    subprocess.run(
                        [xsetroot_bin, "-display", ":99", "-solid", "#1e293b"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=2.0,
                        check=False,
                    )

            pw = (vnc_password or "").strip()
            auth_args: list[str]
            if pw:
                pw_path = "/tmp/.nova_vncpass"
                res = subprocess.run(
                    [x11vnc_bin, "-storepasswd", pw, pw_path],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                )
                if res.returncode == 0 and os.path.isfile(pw_path):
                    with suppress(OSError):
                        os.chmod(pw_path, 0o600)
                    auth_args = ["-rfbauth", pw_path]
                else:
                    auth_args = ["-passwd", pw]
            else:
                auth_args = ["-nopw"]

            x11vnc = subprocess.Popen(
                [
                    x11vnc_bin,
                    "-display",
                    ":99",
                    "-forever",
                    "-shared",
                    *auth_args,
                    "-listen",
                    "127.0.0.1",
                    "-rfbport",
                    "5900",
                    "-xkb",
                    "-noxdamage",
                    "-quiet",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={**os.environ, "HOME": "/tmp"},
            )
            started.append(x11vnc)
            if not self._wait_for_port("127.0.0.1", 5900, timeout=4.0):
                raise RuntimeError("x11vnc port 5900 not ready")

            websockify = subprocess.Popen(
                [websockify_bin, "--web=/usr/share/novnc", "0.0.0.0:6080", "127.0.0.1:5900"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={**os.environ, "HOME": "/tmp"},
            )
            started.append(websockify)
            if not self._wait_for_port("127.0.0.1", 6080, timeout=4.0):
                raise RuntimeError("websockify port 6080 not ready")

            os.environ["DISPLAY"] = ":99"
            self._desktop_procs = started
            self._live_desktop_ready = True
            return True
        except Exception:
            self._desktop_procs = started
            self._stop_live_desktop()
            return False

    def _host_allowed(self, url: str, *, is_navigation: bool) -> bool:
        try:
            parsed = urlsplit(str(url or ""))
        except ValueError:
            return False
        if parsed.scheme in {"about", "data", "blob"}:
            return not is_navigation
        allow_http = bool(self._policy.get("allow_http", True))
        if parsed.scheme == "https":
            port = parsed.port if parsed.port is not None else 443
            if port != 443:
                return False
        elif parsed.scheme == "http" and allow_http:
            port = parsed.port if parsed.port is not None else 80
            if port != 80:
                return False
        else:
            return False
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host:
            return False
        if _host_matches(host, self._policy.get("denied_domains") or []):
            return False
        mode = str(self._policy.get("mode") or "disabled")
        if mode == "disabled":
            return False
        if mode == "all_public":
            return True
        if _host_matches(host, self._policy.get("allowed_domains") or []):
            return True
        return False

    def _close_browser_only(self) -> None:
        for attr in ("_page", "_context", "_browser"):
            obj = getattr(self, attr, None)
            setattr(self, attr, None)
            if obj is not None:
                with suppress(Exception):
                    obj.close()
        self._refs.clear()
        self._console_logs.clear()
        self._network_logs.clear()
        self._attached_page_ids.clear()
        self._page_tab_ids.clear()

    def _tab_id_for_page(self, page: Any) -> int:
        pid = id(page)
        tid = self._page_tab_ids.get(pid)
        if tid is None:
            tid = self._next_tab_id
            self._next_tab_id += 1
            self._page_tab_ids[pid] = tid
        return tid

    def _open_pages(self) -> list[Any]:
        if self._context is None:
            return []
        pages: list[Any] = []
        with suppress(Exception):
            pages = [p for p in (self._context.pages or []) if not p.is_closed()]
        return pages

    def _launch_browser_window(self) -> None:
        if self._pw is None:
            return
        launch_kwargs: dict[str, Any] = {
            "headless": not self._live_desktop_ready,
            "args": list(self._launch_args),
        }
        if self._proxy_url:
            launch_kwargs["proxy"] = {"server": self._proxy_url}
        self._browser = self._pw.chromium.launch(**launch_kwargs)
        self._context = self._browser.new_context(
            accept_downloads=bool(self._policy.get("allow_downloads", False)),
            ignore_https_errors=False,
            viewport={"width": 1280, "height": 800},
        )

        # Do NOT register context.route("**/*") in sync Playwright: callbacks pause
        # Chromium network requests while worker.py waits in channel.recv(), freezing
        # all human takeover browsing (links, search, new tabs). Egress security
        # (HTTPS 443/80, domain allow/deny list, private-IP blocking, DNS pinning,
        # rate limits, and audit logging) is enforced by BrowserEgressProxy.
        def _on_new_page(new_page: Any) -> None:
            with suppress(Exception):
                new_page.set_default_timeout(20000)
            self._attach_page_observers(new_page)
            self._page = new_page

        self._context.on("page", _on_new_page)
        self._page = self._context.new_page()
        self._page.set_default_timeout(20000)
        self._attach_page_observers(self._page)

    def ensure_desktop_window_alive(self) -> bool:
        """Keep the visible desktop browser alive if the user closed its last window/tab."""
        if not self._live_desktop_ready or self._pw is None:
            return False
        browser_connected = False
        if self._browser is not None:
            try:
                browser_connected = bool(self._browser.is_connected())
            except Exception:
                browser_connected = False
        if not browser_connected:
            self._close_browser_only()
            self._launch_browser_window()
            return True
        if self._context is not None:
            pages: list[Any] = []
            with suppress(Exception):
                pages = [p for p in (self._context.pages or []) if not p.is_closed()]
            if not pages:
                self._page = self._context.new_page()
                with suppress(Exception):
                    self._page.set_default_timeout(20000)
                self._attach_page_observers(self._page)
                return True
        return False

    def restart_browser(self) -> dict[str, Any]:
        """Restart Chromium/Playwright browser inside the live Xvfb desktop without dropping VNC."""
        if self._pw is None:
            raise RuntimeError("浏览器会话尚未初始化")
        self._close_browser_only()
        self._launch_browser_window()
        return {"restarted": True, "live_desktop_ready": bool(self._live_desktop_ready)}

    def configure(self, message: dict[str, Any]) -> dict[str, Any]:
        self._policy = dict(message.get("policy") or {})
        proxy_url = str(message.get("proxy_url") or os.environ.get("HTTPS_PROXY") or "").strip()
        want_desktop = bool(message.get("live_desktop", False))
        vnc_password = str(message.get("vnc_password") or "")
        from playwright.sync_api import sync_playwright

        self.close()
        desktop_ready = self._start_live_desktop(vnc_password) if want_desktop else False
        self._pw = sync_playwright().start()
        launch_args = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-quic",
            "--disable-component-update",
            "--disable-sync",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=AutofillServerCommunication,OptimizationHints,MediaRouter,Translate,CertificateTransparencyComponentUpdater,InterestFeedContentSuggestions",
            "--disable-client-side-phishing-detection",
            "--disable-domain-reliability",
            "--metrics-recording-only",
            "--enable-features=HttpsUpgrades",
        ]
        if desktop_ready:
            launch_args.extend(
                [
                    "--window-size=1280,800",
                    "--window-position=0,0",
                    "--start-maximized",
                    "--disable-infobars",
                ]
            )
        self._proxy_url = proxy_url
        self._launch_args = launch_args
        self._launch_browser_window()
        return {"live_desktop_ready": bool(desktop_ready)}

    def _require_page(self) -> Any:
        page = self._page
        if page is not None:
            is_closed = False
            with suppress(Exception):
                is_closed = bool(page.is_closed())
            if not is_closed:
                return page
        if self._context is not None:
            pages: list[Any] = []
            with suppress(Exception):
                pages = [p for p in (self._context.pages or []) if not p.is_closed()]
            if pages:
                self._page = pages[-1]
                return self._page
        raise RuntimeError("浏览器会话尚未初始化")

    def _tag_and_collect_refs(self, page: Any) -> list[dict[str, Any]]:
        """Assign stable data-nova-ref attributes to visible interactive elements."""
        items = page.evaluate(
            """() => {
                const prev = document.querySelectorAll('[data-nova-ref]');
                for (const el of prev) el.removeAttribute('data-nova-ref');
                const selector = 'a[href], button, input, textarea, select, [role="button"], [role="link"], [role="textbox"]';
                const nodes = Array.from(document.querySelectorAll(selector)).slice(0, 120);
                const out = [];
                let idx = 1;
                for (const el of nodes) {
                    const rect = el.getBoundingClientRect();
                    if (rect.width <= 0 || rect.height <= 0) continue;
                    const ref = 'e' + idx++;
                    el.setAttribute('data-nova-ref', ref);
                    const tag = el.tagName.toLowerCase();
                    const typeAttr = (el.getAttribute('type') || '').toLowerCase();
                    const role = el.getAttribute('role') || (typeAttr === 'submit' ? 'submit' : tag);
                    const label = (
                        el.getAttribute('aria-label') ||
                        el.innerText ||
                        el.getAttribute('placeholder') ||
                        el.getAttribute('value') ||
                        el.getAttribute('title') ||
                        ''
                    ).replace(/\\s+/g, ' ').trim().slice(0, 120);
                    out.push({
                        ref,
                        tag,
                        role,
                        input_type: tag === 'input' ? (typeAttr || 'text') : '',
                        text: label,
                        href: tag === 'a' ? (el.getAttribute('href') || '').slice(0, 240) : '',
                    });
                }
                return out;
            }"""
        )
        self._refs = {item["ref"]: item for item in (items or []) if isinstance(item, dict) and item.get("ref")}
        return list(self._refs.values())

    def open_url(self, url: str) -> dict[str, Any]:
        page = self._require_page()
        if not self._host_allowed(url, is_navigation=True):
            raise ValueError(f"域名未获浏览器白名单批准: {url}")
        resp = page.goto(url, wait_until="domcontentloaded", timeout=25000)
        final_url = page.url
        if not self._host_allowed(final_url, is_navigation=True):
            page.goto("about:blank")
            raise ValueError(f"页面跳转到未批准域名，已阻断: {final_url}")
        return {
            "url": final_url,
            "title": page.title() or "",
            "status": resp.status if resp is not None else 0,
        }

    def snapshot(self, *, max_chars: int = 12000) -> dict[str, Any]:
        page = self._require_page()
        refs = self._tag_and_collect_refs(page)
        body_text = page.evaluate("() => (document.body && document.body.innerText) ? document.body.innerText : ''") or ""
        text = str(body_text).strip()
        if len(text) > max_chars:
            text = text[:max_chars] + "\n...[页面正文已按字符上限截断]..."
        lines = [text] if text else []
        if refs:
            lines.append("\n[可交互元素索引]")
            for item in refs[:80]:
                desc = item.get("text") or item.get("href") or item.get("tag")
                lines.append(f"- [{item['ref']}] <{item['role']}> {desc}")
        return {
            "url": page.url,
            "title": page.title() or "",
            "content": "\n".join(lines),
            "refs": refs,
        }

    def inspect_element(self, ref: str) -> dict[str, Any]:
        clean_ref = _validate_ref(ref)
        page = self._require_page()
        info = self._refs.get(clean_ref)
        if not info:
            self._tag_and_collect_refs(page)
            info = self._refs.get(clean_ref)
        if not info:
            raise ValueError(f"未找到元素引用 '{clean_ref}'，请先调用 browser_snapshot 获取最新索引")
        return {"url": page.url, "title": page.title() or "", **info}

    def screenshot(self, *, full_page: bool = False, highlight_ref: str | None = None) -> dict[str, Any]:
        clean_highlight = _validate_ref(highlight_ref) if highlight_ref else None
        page = self._require_page()
        highlighted = False
        if clean_highlight:
            with suppress(Exception):
                highlighted = bool(
                    page.evaluate(
                        """(ref) => {
                            const el = document.querySelector(`[data-nova-ref="${ref}"]`);
                            if (!el) return false;
                            el.scrollIntoView({ behavior: 'instant', block: 'center' });
                            el.dataset.novaPrevOutline = el.style.outline || '';
                            el.style.outline = '4px solid #ef4444';
                            return true;
                        }""",
                        clean_highlight,
                    )
                )
        try:
            try:
                raw = page.screenshot(
                    type="png",
                    full_page=bool(full_page),
                    animations="disabled",
                    timeout=8000,
                )
            except TypeError:
                raw = page.screenshot(type="png", full_page=bool(full_page))
            except Exception as exc:
                is_timeout = (
                    isinstance(exc, TimeoutError)
                    or "Timeout" in type(exc).__name__
                    or "Timeout" in str(exc)
                )
                if not is_timeout or self._context is None or not hasattr(self._context, "new_cdp_session"):
                    raise
                cdp = None
                try:
                    cdp = self._context.new_cdp_session(page)
                    res = cdp.send(
                        "Page.captureScreenshot",
                        {"format": "png", "captureBeyondViewport": bool(full_page)},
                    )
                    b64_data = str((res or {}).get("data") or "")
                    if not b64_data:
                        raise exc
                    raw = base64.b64decode(b64_data)
                except Exception:
                    raise exc
                finally:
                    if cdp is not None:
                        with suppress(Exception):
                            cdp.detach()
        finally:
            if highlighted and clean_highlight:
                with suppress(Exception):
                    page.evaluate(
                        """(ref) => {
                            const el = document.querySelector(`[data-nova-ref="${ref}"]`);
                            if (!el) return;
                            el.style.outline = el.dataset.novaPrevOutline || '';
                            delete el.dataset.novaPrevOutline;
                        }""",
                        clean_highlight,
                    )
        return {
            "url": page.url,
            "title": page.title() or "",
            "content_b64": base64.b64encode(raw).decode("ascii"),
            "size": len(raw),
        }

    def click(self, ref: str) -> dict[str, Any]:
        clean_ref = _validate_ref(ref)
        page = self._require_page()
        loc = page.locator(f'[data-nova-ref="{clean_ref}"]')
        if loc.count() == 0:
            raise ValueError(f"未找到元素引用 '{clean_ref}'，请先刷新 browser_snapshot")
        loc.first.click(timeout=15000)
        with suppress(Exception):
            page.wait_for_load_state("domcontentloaded", timeout=8000)
        final_url = page.url
        if final_url and not final_url.startswith("about:") and not self._host_allowed(final_url, is_navigation=True):
            page.goto("about:blank")
            raise ValueError(f"点击后页面跳转到未批准域名，已阻断: {final_url}")
        return {"url": final_url, "title": page.title() or "", "clicked": clean_ref}

    def type_text(self, ref: str, text: str, *, submit: bool = False) -> dict[str, Any]:
        clean_ref = _validate_ref(ref)
        page = self._require_page()
        loc = page.locator(f'[data-nova-ref="{clean_ref}"]')
        if loc.count() == 0:
            raise ValueError(f"未找到元素引用 '{clean_ref}'，请先刷新 browser_snapshot")
        loc.first.fill(str(text or ""), timeout=15000)
        if submit:
            loc.first.press("Enter")
            with suppress(Exception):
                page.wait_for_load_state("domcontentloaded", timeout=8000)
            final_url = page.url
            if final_url and not final_url.startswith("about:") and not self._host_allowed(final_url, is_navigation=True):
                page.goto("about:blank")
                raise ValueError(f"提交后页面跳转到未批准域名，已阻断: {final_url}")
        return {"url": page.url, "title": page.title() or "", "typed": clean_ref, "submitted": bool(submit)}

    def press_key(self, key: str, *, ref: str | None = None) -> dict[str, Any]:
        clean_key = str(key or "").strip()
        if not clean_key:
            raise ValueError("按键名称不能为空")
        page = self._require_page()
        if ref and str(ref).strip():
            clean_ref = _validate_ref(ref)
            loc = page.locator(f'[data-nova-ref="{clean_ref}"]')
            if loc.count() == 0:
                raise ValueError(f"未找到元素引用 '{clean_ref}'，请先刷新 browser_snapshot")
            loc.first.press(clean_key, timeout=15000)
        else:
            page.keyboard.press(clean_key)
        with suppress(Exception):
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        final_url = page.url
        if final_url and not final_url.startswith("about:") and not self._host_allowed(final_url, is_navigation=True):
            page.goto("about:blank")
            raise ValueError(f"按键后页面跳转到未批准域名，已阻断: {final_url}")
        return {"url": final_url, "title": page.title() or "", "pressed": clean_key, "ref": ref or ""}

    def scroll(
        self,
        *,
        direction: str = "down",
        amount: int = 600,
        ref: str | None = None,
    ) -> dict[str, Any]:
        dir_norm = str(direction or "down").strip().lower()
        if dir_norm not in {"down", "up", "left", "right", "top", "bottom"}:
            dir_norm = "down"
        clamped = max(50, min(5000, int(amount if amount is not None else 600)))
        page = self._require_page()
        clean_ref = _validate_ref(ref) if (ref and str(ref).strip()) else None
        if clean_ref:
            info = page.evaluate(
                """([ref, dir, amt]) => {
                    const el = document.querySelector(`[data-nova-ref="${ref}"]`);
                    if (!el) return null;
                    if (dir === 'top') el.scrollTop = 0;
                    else if (dir === 'bottom') el.scrollTop = el.scrollHeight;
                    else if (dir === 'up') el.scrollBy(0, -amt);
                    else if (dir === 'left') el.scrollBy(-amt, 0);
                    else if (dir === 'right') el.scrollBy(amt, 0);
                    else el.scrollBy(0, amt);
                    return {
                        scroll_y: Math.round(el.scrollTop || 0),
                        scroll_height: Math.round(el.scrollHeight || 0),
                        viewport_height: Math.round(el.clientHeight || 0),
                    };
                }""",
                [clean_ref, dir_norm, clamped],
            )
            if info is None:
                raise ValueError(f"未找到元素引用 '{clean_ref}'，请先刷新 browser_snapshot")
        else:
            info = page.evaluate(
                """([dir, amt]) => {
                    if (dir === 'top') window.scrollTo(0, 0);
                    else if (dir === 'bottom') window.scrollTo(0, document.documentElement.scrollHeight || document.body.scrollHeight || 0);
                    else if (dir === 'up') window.scrollBy(0, -amt);
                    else if (dir === 'left') window.scrollBy(-amt, 0);
                    else if (dir === 'right') window.scrollBy(amt, 0);
                    else window.scrollBy(0, amt);
                    return {
                        scroll_y: Math.round(window.scrollY || 0),
                        scroll_height: Math.round(document.documentElement.scrollHeight || document.body.scrollHeight || 0),
                        viewport_height: Math.round(window.innerHeight || 0),
                    };
                }""",
                [dir_norm, clamped],
            )
        return {
            "url": page.url,
            "title": page.title() or "",
            "direction": dir_norm,
            "amount": clamped,
            **(info if isinstance(info, dict) else {}),
        }

    def hover(self, ref: str) -> dict[str, Any]:
        clean_ref = _validate_ref(ref)
        page = self._require_page()
        loc = page.locator(f'[data-nova-ref="{clean_ref}"]')
        if loc.count() == 0:
            raise ValueError(f"未找到元素引用 '{clean_ref}'，请先刷新 browser_snapshot")
        loc.first.hover(timeout=15000)
        with suppress(Exception):
            page.wait_for_load_state("domcontentloaded", timeout=3000)
        final_url = page.url
        if final_url and not final_url.startswith("about:") and not self._host_allowed(final_url, is_navigation=True):
            page.goto("about:blank")
            raise ValueError(f"悬停后页面跳转到未批准域名，已阻断: {final_url}")
        return {"url": final_url, "title": page.title() or "", "hovered": clean_ref}

    def select_option(self, ref: str, values: list[str] | str) -> dict[str, Any]:
        clean_ref = _validate_ref(ref)
        if isinstance(values, str):
            norm_values = [values]
        else:
            norm_values = [str(v) for v in (values or ())]
        if not norm_values:
            raise ValueError("请至少提供一个下拉选项值或标签")
        page = self._require_page()
        loc = page.locator(f'[data-nova-ref="{clean_ref}"]')
        if loc.count() == 0:
            raise ValueError(f"未找到元素引用 '{clean_ref}'，请先刷新 browser_snapshot")
        selected = loc.first.select_option(norm_values, timeout=15000)
        with suppress(Exception):
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        final_url = page.url
        if final_url and not final_url.startswith("about:") and not self._host_allowed(final_url, is_navigation=True):
            page.goto("about:blank")
            raise ValueError(f"选择选项后页面跳转到未批准域名，已阻断: {final_url}")
        return {
            "url": final_url,
            "title": page.title() or "",
            "ref": clean_ref,
            "selected": list(selected) if isinstance(selected, list) else norm_values,
        }

    def navigate_history(self, action: str) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act not in {"back", "forward", "reload"}:
            raise ValueError(f"不支持的导航动作: {act}（仅允许 back / forward / reload）")
        page = self._require_page()
        if act == "back":
            page.go_back(wait_until="domcontentloaded", timeout=20000)
        elif act == "forward":
            page.go_forward(wait_until="domcontentloaded", timeout=20000)
        else:
            page.reload(wait_until="domcontentloaded", timeout=20000)
        final_url = page.url
        if final_url and not final_url.startswith("about:") and not self._host_allowed(final_url, is_navigation=True):
            page.goto("about:blank")
            raise ValueError(f"导航后页面跳转到未批准域名，已阻断: {final_url}")
        return {"url": final_url, "title": page.title() or "", "action": act}

    def manage_tabs(
        self,
        action: str,
        *,
        scope: str = "all",
        tab_id: int | None = None,
        url: str = "",
        reason: str = "",
    ) -> dict[str, Any]:
        del scope, reason
        act = str(action or "").strip().lower()
        if act in {"borrow", "return"}:
            raise ValueError("云端隔离浏览器沙箱仅管理自身创建的标签页，不支持借用或归还本机浏览器标签页")
        self._require_page()
        pages = self._open_pages()
        if act == "list":
            tabs = []
            active_tab_id = None
            for p in pages:
                tid = self._tab_id_for_page(p)
                is_active = p is self._page
                if is_active:
                    active_tab_id = tid
                p_url = ""
                p_title = ""
                with suppress(Exception):
                    p_url = str(p.url or "")
                with suppress(Exception):
                    p_title = str(p.title() or "")
                tabs.append(
                    {
                        "tab_id": tid,
                        "url": p_url,
                        "title": p_title,
                        "active": is_active,
                        "owned": True,
                        "borrowed": False,
                    }
                )
            return {"tabs": tabs, "active_tab_id": active_tab_id, "scope": "task"}
        if act == "create":
            clean_url = str(url or "").strip()
            if clean_url and not self._host_allowed(clean_url, is_navigation=True):
                raise ValueError(f"域名未获浏览器白名单批准: {clean_url}")
            new_page = self._context.new_page()
            new_page.set_default_timeout(20000)
            self._attach_page_observers(new_page)
            self._page = new_page
            tid = self._tab_id_for_page(new_page)
            if clean_url:
                new_page.goto(clean_url, wait_until="domcontentloaded", timeout=25000)
                final_url = new_page.url
                if final_url and not final_url.startswith("about:") and not self._host_allowed(final_url, is_navigation=True):
                    new_page.goto("about:blank")
                    raise ValueError(f"新标签页跳转到未批准域名，已阻断: {final_url}")
            return {
                "tab_id": tid,
                "url": new_page.url,
                "title": new_page.title() or "",
                "created": True,
            }
        if act == "select":
            if tab_id is None:
                raise ValueError("切换标签页必须指定 tab_id")
            target = next((p for p in pages if self._tab_id_for_page(p) == int(tab_id)), None)
            if target is None:
                raise ValueError(f"未找到标签页 ID: {tab_id}")
            self._page = target
            with suppress(Exception):
                target.bring_to_front()
            return {
                "tab_id": int(tab_id),
                "url": target.url,
                "title": target.title() or "",
                "selected": True,
            }
        if act == "close":
            if tab_id is None:
                raise ValueError("关闭标签页必须指定 tab_id")
            target = next((p for p in pages if self._tab_id_for_page(p) == int(tab_id)), None)
            if target is None:
                raise ValueError(f"未找到标签页 ID: {tab_id}")
            self._page_tab_ids.pop(id(target), None)
            target.close()
            remaining = self._open_pages()
            if self._page is target:
                self._page = remaining[-1] if remaining else None
            return {
                "closed": True,
                "tab_id": int(tab_id),
                "has_active_tab": bool(remaining),
            }
        raise ValueError(f"不支持的标签页操作: {act}")

    def download(self, ref: str, *, max_bytes: int = 10 * 1024 * 1024) -> dict[str, Any]:
        clean_ref = _validate_ref(ref)
        page = self._require_page()
        loc = page.locator(f'[data-nova-ref="{clean_ref}"]')
        if loc.count() == 0:
            raise ValueError(f"未找到元素引用 '{clean_ref}'，请先刷新 browser_snapshot")
        with page.expect_download(timeout=20000) as dl_info:
            loc.first.click(timeout=15000)
        dl = dl_info.value
        tmp_path = dl.path()
        if not tmp_path or not os.path.isfile(tmp_path):
            raise RuntimeError("浏览器未能落盘下载临时文件")
        size = os.path.getsize(tmp_path)
        if size > max_bytes:
            raise ValueError(f"下载文件大小（{size} 字节）超出上限（{max_bytes} 字节）")
        with open(tmp_path, "rb") as fh:
            data = fh.read()
        return {
            "filename": dl.suggested_filename or "download.bin",
            "source_url": dl.url or page.url,
            "content_b64": base64.b64encode(data).decode("ascii"),
            "size": size,
        }

    def get_console_logs(self, *, level: str = "all", limit: int = 50, clear: bool = False) -> dict[str, Any]:
        page = self._require_page()
        level_norm = str(level or "all").strip().lower()
        clamped = max(1, min(200, int(limit or 50)))
        items = list(self._console_logs)
        error_count = sum(1 for item in items if item.get("level") in {"error", "pageerror"})
        if level_norm == "error":
            filtered = [item for item in items if item.get("level") in {"error", "pageerror"}]
        elif level_norm == "warning":
            filtered = [item for item in items if item.get("level") in {"warning", "warn", "error", "pageerror"}]
        elif level_norm == "log":
            filtered = [item for item in items if item.get("level") in {"log", "info", "debug"}]
        else:
            filtered = items
        selected = filtered[-clamped:]
        total_buffered = len(items)
        if clear:
            self._console_logs.clear()
        return {
            "url": _sanitize_log_url(str(getattr(page, "url", "") or "")),
            "title": str(page.title() or "") if hasattr(page, "title") else "",
            "level": level_norm or "all",
            "total_buffered": total_buffered,
            "error_count": error_count,
            "returned": len(selected),
            "entries": selected,
        }

    def get_network_logs(
        self,
        *,
        status: str = "all",
        url_contains: str = "",
        resource_type: str = "",
        limit: int = 50,
        clear: bool = False,
    ) -> dict[str, Any]:
        page = self._require_page()
        status_norm = str(status or "all").strip().lower()
        url_sub = str(url_contains or "").strip().lower()
        rtype_norm = str(resource_type or "").strip().lower()
        clamped = max(1, min(200, int(limit or 50)))
        items = list(self._network_logs)
        failed_count = sum(1 for item in items if bool(item.get("failed")))
        filtered: list[dict[str, Any]] = []
        for item in items:
            if status_norm == "failed" and not bool(item.get("failed")):
                continue
            if status_norm == "4xx_5xx" and int(item.get("status") or 0) < 400:
                continue
            if status_norm == "ok" and not bool(item.get("ok")):
                continue
            if url_sub and url_sub not in str(item.get("url") or "").lower():
                continue
            if rtype_norm and rtype_norm != str(item.get("resource_type") or "").lower():
                continue
            filtered.append(item)
        selected = filtered[-clamped:]
        total_buffered = len(items)
        if clear:
            self._network_logs.clear()
        return {
            "url": _sanitize_log_url(str(getattr(page, "url", "") or "")),
            "title": str(page.title() or "") if hasattr(page, "title") else "",
            "status_filter": status_norm or "all",
            "total_buffered": total_buffered,
            "failed_count": failed_count,
            "returned": len(selected),
            "entries": selected,
        }

    def close(self) -> None:
        for attr in ("_page", "_context", "_browser", "_pw"):
            obj = getattr(self, attr, None)
            setattr(self, attr, None)
            if obj is not None:
                with suppress(Exception):
                    if attr == "_pw":
                        obj.stop()
                    else:
                        obj.close()
        self._refs.clear()
        self._console_logs.clear()
        self._network_logs.clear()
        self._attached_page_ids.clear()
        self._page_tab_ids.clear()
        self._stop_live_desktop()


def main() -> None:
    proto_in_fd = os.dup(0)
    proto_out_fd = os.dup(1)
    os.set_inheritable(proto_in_fd, False)
    os.set_inheritable(proto_out_fd, False)
    devnull_fd = os.open(os.devnull, os.O_RDWR)
    try:
        os.dup2(devnull_fd, 0)
        os.dup2(devnull_fd, 1)
        os.dup2(devnull_fd, 2)
    finally:
        os.close(devnull_fd)

    in_stream = os.fdopen(proto_in_fd, "rb", buffering=0)
    out_stream = os.fdopen(proto_out_fd, "wb", buffering=0)
    channel = _ProtocolChannel(in_stream, out_stream)
    session = _BrowserWorkerSession()
    try:
        channel.send({"kind": "ready"})
        while True:
            if not channel.wait_readable(timeout=1.0):
                with suppress(Exception):
                    session.ensure_desktop_window_alive()
                continue
            msg = channel.recv()
            kind = str(msg.get("kind") or "")
            if kind == "close":
                session.close()
                channel.send({"kind": "closed", "ok": True})
                return
            try:
                if kind == "init":
                    data = session.configure(msg)
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "restart_browser":
                    data = session.restart_browser()
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "open":
                    data = session.open_url(str(msg.get("url") or ""))
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "snapshot":
                    data = session.snapshot(max_chars=int(msg.get("max_chars") or 12000))
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "inspect_element":
                    data = session.inspect_element(str(msg.get("ref") or ""))
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "screenshot":
                    data = session.screenshot(
                        full_page=bool(msg.get("full_page")),
                        highlight_ref=msg.get("highlight_ref"),
                    )
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "click":
                    data = session.click(str(msg.get("ref") or ""))
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "type":
                    data = session.type_text(
                        str(msg.get("ref") or ""),
                        str(msg.get("text") or ""),
                        submit=bool(msg.get("submit")),
                    )
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "press":
                    data = session.press_key(
                        str(msg.get("key") or ""),
                        ref=msg.get("ref"),
                    )
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "scroll":
                    data = session.scroll(
                        direction=str(msg.get("direction") or "down"),
                        amount=int(msg.get("amount") or 600),
                        ref=msg.get("ref"),
                    )
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "hover":
                    data = session.hover(str(msg.get("ref") or ""))
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "select":
                    data = session.select_option(
                        str(msg.get("ref") or ""),
                        msg.get("values") or [],
                    )
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "navigate_history":
                    data = session.navigate_history(str(msg.get("action") or ""))
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "tabs":
                    raw_tid = msg.get("tab_id")
                    data = session.manage_tabs(
                        str(msg.get("action") or "list"),
                        scope=str(msg.get("scope") or "all"),
                        tab_id=int(raw_tid) if raw_tid is not None else None,
                        url=str(msg.get("url") or ""),
                        reason=str(msg.get("reason") or ""),
                    )
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "download":
                    data = session.download(
                        str(msg.get("ref") or ""),
                        max_bytes=int(msg.get("max_bytes") or 10 * 1024 * 1024),
                    )
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "console_logs":
                    data = session.get_console_logs(
                        level=str(msg.get("level") or "all"),
                        limit=int(msg.get("limit") or 50),
                        clear=bool(msg.get("clear")),
                    )
                    channel.send({"kind": "result", "ok": True, "data": data})
                elif kind == "network_logs":
                    data = session.get_network_logs(
                        status=str(msg.get("status") or "all"),
                        url_contains=str(msg.get("url_contains") or ""),
                        resource_type=str(msg.get("resource_type") or ""),
                        limit=int(msg.get("limit") or 50),
                        clear=bool(msg.get("clear")),
                    )
                    channel.send({"kind": "result", "ok": True, "data": data})
                else:
                    channel.send({"kind": "result", "ok": False, "error": f"不支持的浏览器命令: {kind}"})
            except Exception as exc:
                channel.send({"kind": "result", "ok": False, "error": f"{type(exc).__name__}: {exc}"})
    except EOFError:
        return
    finally:
        session.close()
        with suppress(Exception):
            in_stream.close()
        with suppress(Exception):
            out_stream.close()


if __name__ == "__main__":
    main()
