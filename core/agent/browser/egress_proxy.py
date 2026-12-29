"""Allowlisted, DNS-pinned HTTPS CONNECT egress proxy for the isolated browser container."""

from __future__ import annotations

import argparse
import logging
import os
import select
import signal
import socket
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlsplit

from core.agent.web_policy import WebAccessError, public_address
from .policy import BrowserAccessError, BrowserPolicy, validate_browser_url

logger = logging.getLogger("tim.agent.browser.proxy")

MAX_AUDIT_LOG_ENTRIES = 500
_RELAY_CHUNK_BYTES = 16384


def _default_resolve(host: str, port: int) -> list[tuple[int, tuple]]:
    answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    out: list[tuple[int, tuple]] = []
    for family, _, _, _, sockaddr in answers:
        if family in {socket.AF_INET, socket.AF_INET6}:
            out.append((family, sockaddr))
    return out


class BrowserEgressProxy:
    """Egress-only HTTPS CONNECT proxy with domain allowlist, DNS pinning, quota, and audit log."""

    def __init__(
        self,
        policy: BrowserPolicy,
        *,
        bind_host: str = "127.0.0.1",
        port: int = 0,
        allow_proxy_fake_ip: bool = False,
        resolver: Callable[[str, int], list[tuple[int, tuple]]] | None = None,
        connect_timeout: float = 8.0,
        idle_timeout: float = 60.0,
        label: str = "隔离浏览器",
        thread_prefix: str = "BrowserEgressProxy",
    ) -> None:
        self.policy = policy
        self.bind_host = bind_host
        self.requested_port = int(port)
        self.allow_proxy_fake_ip = bool(allow_proxy_fake_ip)
        self._resolver = resolver or _default_resolve
        self.connect_timeout = float(connect_timeout)
        self.idle_timeout = float(idle_timeout)
        self.label = str(label or "隔离浏览器")
        self._thread_prefix = str(thread_prefix or "BrowserEgressProxy")

        self._lock = threading.Lock()
        self._active_tunnels: int = 0
        self._host_timestamps: dict[str, deque[float]] = {}
        self._bytes_relayed: int = 0
        self._audit_log: deque[dict[str, Any]] = deque(maxlen=MAX_AUDIT_LOG_ENTRIES)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.bound_port: int = 0

    def _record_audit(
        self,
        *,
        host: str,
        port: int,
        allowed: bool,
        reason: str,
        pinned_ip: str = "",
    ) -> None:
        entry = {
            "ts": round(time.time(), 3),
            "host": host,
            "port": port,
            "allowed": bool(allowed),
            "reason": reason,
            "pinned_ip": pinned_ip,
        }
        with self._lock:
            self._audit_log.append(entry)

    def _check_egress_budget(self) -> bool:
        limit_mb = int(self.policy.max_egress_mb)
        if limit_mb <= 0:
            return True
        limit_bytes = limit_mb * 1024 * 1024
        with self._lock:
            return self._bytes_relayed < limit_bytes

    def _record_relayed_bytes(self, count: int) -> bool:
        limit_mb = int(self.policy.max_egress_mb)
        with self._lock:
            self._bytes_relayed += max(0, int(count))
            if limit_mb <= 0:
                return True
            return self._bytes_relayed <= limit_mb * 1024 * 1024

    def _consume_host_quota(self, host: str) -> bool:
        limit = int(self.policy.per_host_requests_per_minute)
        if limit <= 0:
            return True
        now = time.monotonic()
        cutoff = now - 60.0
        key = (host or "").strip().lower()
        with self._lock:
            if len(self._host_timestamps) > 64:
                stale_hosts = [h for h, dq in self._host_timestamps.items() if not dq or dq[-1] < cutoff]
                for h in stale_hosts:
                    self._host_timestamps.pop(h, None)
            dq = self._host_timestamps.get(key)
            if dq is None:
                dq = deque()
                self._host_timestamps[key] = dq
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= limit:
                return False
            dq.append(now)
            return True

    def _acquire_tunnel_slot(self) -> bool:
        with self._lock:
            if self._active_tunnels >= int(self.policy.max_concurrent_connections):
                return False
            self._active_tunnels += 1
            return True

    def _release_tunnel_slot(self) -> None:
        with self._lock:
            self._active_tunnels = max(0, self._active_tunnels - 1)

    def _authorize_and_resolve(self, host: str, port: int, *, scheme: str = "https") -> list[tuple[int, tuple, str]]:
        norm_scheme = (scheme or "https").lower()
        allowed = (norm_scheme == "https" and port == 443) or (
            norm_scheme == "http" and port == 80 and self.policy.allow_http
        )
        if not allowed:
            suffix = " 与 HTTP 80 端口" if self.policy.allow_http else " 端口"
            raise BrowserAccessError(f"{self.label}代理仅允许 HTTPS 443{suffix}")
        _, canonical_host, _ = validate_browser_url(
            f"{norm_scheme}://{host}/",
            self.policy,
            is_navigation=False,
        )
        try:
            answers = self._resolver(canonical_host, port)
        except OSError as exc:
            raise BrowserAccessError(f"域名解析失败: {canonical_host}") from exc
        if not answers:
            raise BrowserAccessError(f"域名解析结果为空: {canonical_host}")

        candidates: list[tuple[int, tuple, str]] = []
        seen: set[tuple[int, str]] = set()
        for family, sockaddr in answers[:32]:
            ip_str = str(sockaddr[0])
            try:
                addr = public_address(ip_str, allow_proxy_fake_ip=self.allow_proxy_fake_ip)
            except WebAccessError as exc:
                raise BrowserAccessError(str(exc)) from exc
            resolved_ip = str(addr)
            dedup_key = (family, resolved_ip)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            pinned_addr = (resolved_ip, port) if family == socket.AF_INET else (resolved_ip, port, 0, 0)
            candidates.append((family, pinned_addr, resolved_ip))
        # Prefer IPv4 before IPv6 so dual-stack hosts without IPv6 routing fail over smoothly.
        candidates.sort(key=lambda item: 0 if item[0] == socket.AF_INET else 1)
        return candidates

    def _relay(self, client_sock: socket.socket, upstream_sock: socket.socket, *, host: str = "") -> None:
        sockets = [client_sock, upstream_sock]
        deadline = time.monotonic() + self.idle_timeout
        try:
            while time.monotonic() < deadline:
                readable, _, exceptional = select.select(sockets, [], sockets, 1.0)
                if exceptional:
                    break
                if not readable:
                    continue
                for sock in readable:
                    data = sock.recv(_RELAY_CHUNK_BYTES)
                    if not data:
                        return
                    target = upstream_sock if sock is client_sock else client_sock
                    target.sendall(data)
                    if not self._record_relayed_bytes(len(data)):
                        self._record_audit(
                            host=host,
                            port=443,
                            allowed=False,
                            reason=f"已达单会话出网流量上限（{self.policy.max_egress_mb} MB）",
                        )
                        return
                    deadline = time.monotonic() + self.idle_timeout
        except OSError:
            return

    def start(self) -> str:
        if self._server is not None:
            return f"http://{self.bind_host}:{self.bound_port}"

        proxy = self

        class _ProxyHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _deny(self, status: int, message: str) -> None:
                body = message.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_CONNECT(self) -> None:  # noqa: N802
                raw_target = str(self.path or "").strip()
                if ":" in raw_target:
                    host_part, port_part = raw_target.rsplit(":", 1)
                    try:
                        port = int(port_part)
                    except ValueError:
                        proxy._record_audit(host=raw_target, port=0, allowed=False, reason="端口无效")
                        self._deny(400, "Invalid CONNECT port")
                        return
                else:
                    host_part, port = raw_target, 443

                host_clean = host_part.strip().strip("[]")
                connect_scheme = "http" if (port == 80 and proxy.policy.allow_http) else "https"
                try:
                    candidates = proxy._authorize_and_resolve(host_clean, port, scheme=connect_scheme)
                except BrowserAccessError as exc:
                    proxy._record_audit(host=host_clean, port=port, allowed=False, reason=str(exc))
                    self._deny(403, str(exc))
                    return

                if not proxy._check_egress_budget():
                    proxy._record_audit(
                        host=host_clean,
                        port=port,
                        allowed=False,
                        reason=f"已达单会话出网流量上限（{proxy.policy.max_egress_mb} MB）",
                    )
                    self._deny(429, "Browser session egress bandwidth quota exceeded")
                    return

                if not proxy._consume_host_quota(host_clean.lower()):
                    proxy._record_audit(
                        host=host_clean,
                        port=port,
                        allowed=False,
                        reason=(
                            f"目标域名 {host_clean} 触发单域防洪限流"
                            f"（上限 {proxy.policy.per_host_requests_per_minute} 次/分钟）"
                        ),
                    )
                    self._deny(429, "Per-host egress rate limit exceeded")
                    return

                if not proxy._acquire_tunnel_slot():
                    proxy._record_audit(
                        host=host_clean,
                        port=port,
                        allowed=False,
                        reason=f"超出最大并发连接数上限（{proxy.policy.max_concurrent_connections} 条）",
                    )
                    self._deny(429, "Max concurrent browser connections exceeded")
                    return

                upstream: socket.socket | None = None
                try:
                    pinned_ip = ""
                    last_exc: OSError | None = None
                    for family, sockaddr, candidate_ip in candidates:
                        pinned_ip = candidate_ip
                        sock_try: socket.socket | None = None
                        try:
                            sock_try = socket.socket(family, socket.SOCK_STREAM)
                            sock_try.settimeout(proxy.connect_timeout)
                            sock_try.connect(sockaddr)
                            sock_try.settimeout(None)
                            upstream = sock_try
                            break
                        except OSError as exc:
                            last_exc = exc
                            if sock_try is not None:
                                sock_try.close()

                    if upstream is None:
                        proxy._record_audit(
                            host=host_clean,
                            port=port,
                            allowed=False,
                            reason=f"上游连接失败: {last_exc}",
                            pinned_ip=pinned_ip,
                        )
                        self._deny(502, "Upstream connection failed")
                        return

                    proxy._record_audit(host=host_clean, port=port, allowed=True, reason="ok", pinned_ip=pinned_ip)
                    self.connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    proxy._relay(self.connection, upstream, host=host_clean)
                finally:
                    if upstream is not None:
                        try:
                            upstream.close()
                        except OSError:
                            pass
                    proxy._release_tunnel_slot()

            def _handle_http_proxy(self) -> None:
                if not proxy.policy.allow_http:
                    proxy._record_audit(
                        host=str(self.headers.get("Host") or ""),
                        port=80,
                        allowed=False,
                        reason="拒绝明文 HTTP 代理请求",
                    )
                    self._deny(403, "Only HTTPS CONNECT is permitted")
                    return

                raw_url = str(self.path or "").strip()
                parsed = urlsplit(raw_url)
                if (
                    parsed.scheme.lower() != "http"
                    or not parsed.hostname
                    or parsed.username is not None
                    or parsed.password is not None
                ):
                    proxy._record_audit(host=raw_url[:120], port=80, allowed=False, reason="无效的 HTTP 代理 URL")
                    self._deny(403, "Invalid HTTP proxy URL")
                    return
                port = parsed.port if parsed.port is not None else 80
                host_clean = parsed.hostname.strip().strip("[]")
                try:
                    candidates = proxy._authorize_and_resolve(host_clean, port, scheme="http")
                except BrowserAccessError as exc:
                    proxy._record_audit(host=host_clean, port=port, allowed=False, reason=str(exc))
                    self._deny(403, str(exc))
                    return

                if not proxy._check_egress_budget():
                    proxy._record_audit(
                        host=host_clean,
                        port=port,
                        allowed=False,
                        reason=f"已达单会话出网流量上限（{proxy.policy.max_egress_mb} MB）",
                    )
                    self._deny(429, "Browser session egress bandwidth quota exceeded")
                    return

                if not proxy._consume_host_quota(host_clean.lower()):
                    proxy._record_audit(
                        host=host_clean,
                        port=port,
                        allowed=False,
                        reason=(
                            f"目标域名 {host_clean} 触发单域防洪限流"
                            f"（上限 {proxy.policy.per_host_requests_per_minute} 次/分钟）"
                        ),
                    )
                    self._deny(429, "Per-host egress rate limit exceeded")
                    return

                if not proxy._acquire_tunnel_slot():
                    proxy._record_audit(
                        host=host_clean,
                        port=port,
                        allowed=False,
                        reason=f"超出最大并发连接数上限（{proxy.policy.max_concurrent_connections} 条）",
                    )
                    self._deny(429, "Max concurrent browser connections exceeded")
                    return

                # Read bounded request body if present
                req_body = b""
                raw_cl = self.headers.get("Content-Length")
                if raw_cl is not None:
                    try:
                        cl = int(raw_cl)
                        if cl < 0 or cl > 10 * 1024 * 1024:
                            proxy._release_tunnel_slot()
                            self._deny(413, "Request body too large")
                            return
                        if cl > 0:
                            req_body = self.rfile.read(cl)
                    except ValueError:
                        proxy._release_tunnel_slot()
                        self._deny(400, "Invalid Content-Length")
                        return

                origin_path = parsed.path or "/"
                if not origin_path.startswith("/"):
                    origin_path = "/" + origin_path
                if parsed.query:
                    origin_path = f"{origin_path}?{parsed.query}"

                upstream: socket.socket | None = None
                try:
                    pinned_ip = ""
                    last_exc: OSError | None = None
                    for family, sockaddr, candidate_ip in candidates:
                        pinned_ip = candidate_ip
                        sock_try: socket.socket | None = None
                        try:
                            sock_try = socket.socket(family, socket.SOCK_STREAM)
                            sock_try.settimeout(proxy.connect_timeout)
                            sock_try.connect(sockaddr)
                            sock_try.settimeout(proxy.idle_timeout)
                            upstream = sock_try
                            break
                        except OSError as exc:
                            last_exc = exc
                            if sock_try is not None:
                                sock_try.close()
                    if upstream is None:
                        proxy._record_audit(
                            host=host_clean,
                            port=port,
                            allowed=False,
                            reason=f"上游连接失败: {last_exc}",
                            pinned_ip=pinned_ip,
                        )
                        self._deny(502, "Upstream connection failed")
                        return

                    lines = [f"{self.command} {origin_path} HTTP/1.1"]
                    saw_host = False
                    for key, value in self.headers.items():
                        kl = key.lower()
                        if kl in {"proxy-connection", "proxy-authorization", "connection", "keep-alive", "te"}:
                            continue
                        if kl == "host":
                            saw_host = True
                        lines.append(f"{key}: {value}")
                    if not saw_host:
                        lines.append(f"Host: {host_clean}")
                    lines.append("Connection: close")
                    raw_head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", errors="replace")
                    upstream.sendall(raw_head)
                    if req_body:
                        upstream.sendall(req_body)
                        proxy._record_relayed_bytes(len(req_body))
                    proxy._record_audit(host=host_clean, port=port, allowed=True, reason="ok", pinned_ip=pinned_ip)

                    while True:
                        chunk = upstream.recv(_RELAY_CHUNK_BYTES)
                        if not chunk:
                            break
                        self.connection.sendall(chunk)
                        if not proxy._record_relayed_bytes(len(chunk)):
                            proxy._record_audit(
                                host=host_clean,
                                port=port,
                                allowed=False,
                                reason=f"已达单会话出网流量上限（{proxy.policy.max_egress_mb} MB）",
                            )
                            break
                except OSError:
                    return
                finally:
                    if upstream is not None:
                        try:
                            upstream.close()
                        except OSError:
                            pass
                    proxy._release_tunnel_slot()

            do_GET = _handle_http_proxy  # noqa: N815
            do_POST = _handle_http_proxy  # noqa: N815
            do_PUT = _handle_http_proxy  # noqa: N815
            do_DELETE = _handle_http_proxy  # noqa: N815
            do_HEAD = _handle_http_proxy  # noqa: N815
            do_PATCH = _handle_http_proxy  # noqa: N815
            do_OPTIONS = _handle_http_proxy  # noqa: N815

        class _Server(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        server = _Server((self.bind_host, self.requested_port), _ProxyHandler)
        self._server = server
        self.bound_port = int(server.server_address[1])
        thread = threading.Thread(
            target=server.serve_forever,
            daemon=True,
            name=f"{self._thread_prefix}-{self.bound_port}",
        )
        thread.start()
        self._thread = thread
        return f"http://{self.bind_host}:{self.bound_port}"

    def stop(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=2.0)

    def snapshot_audit_log(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._audit_log)


def _split_csv(raw: str | None) -> list[str]:
    return [item.strip() for item in str(raw or "").split(",") if item.strip()]


def parse_egress_proxy_sidecar_args(
    argv: list[str] | None = None,
) -> tuple[str, int, BrowserPolicy, bool]:
    """Parse CLI args (with NOVA_STUDIO_BROWSER_SIDECAR_* env fallbacks) for standalone proxy mode."""
    parser = argparse.ArgumentParser(
        prog="nova-browser-egress-proxy",
        description="Standalone DNS-pinned HTTPS CONNECT egress proxy sidecar for isolated browser containers.",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("NOVA_STUDIO_BROWSER_SIDECAR_HOST", "0.0.0.0"),
        help="Bind host (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("NOVA_STUDIO_BROWSER_SIDECAR_PORT", "18080") or 18080),
        help="Bind port (default: 18080)",
    )
    parser.add_argument(
        "--mode",
        choices=("allowlist", "all_public"),
        default=os.environ.get("NOVA_STUDIO_BROWSER_SIDECAR_MODE", "allowlist"),
        help="Access mode (default: allowlist)",
    )
    parser.add_argument(
        "--allowed-domains",
        default=os.environ.get("NOVA_STUDIO_BROWSER_SIDECAR_ALLOWED_DOMAINS", ""),
        help="Comma-separated allowlist domain patterns",
    )
    parser.add_argument(
        "--denied-domains",
        default=os.environ.get("NOVA_STUDIO_BROWSER_SIDECAR_DENIED_DOMAINS", ""),
        help="Comma-separated denylist domain patterns",
    )
    parser.add_argument(
        "--max-concurrent-connections",
        type=int,
        default=int(os.environ.get("NOVA_STUDIO_BROWSER_SIDECAR_MAX_CONNS", "64") or 64),
        help="Max concurrent active CONNECT tunnels (default: 64, range: 8..256)",
    )
    parser.add_argument(
        "--per-host-rpm",
        type=int,
        default=(
            int(os.environ["NOVA_STUDIO_BROWSER_SIDECAR_PER_HOST_RPM"])
            if os.environ.get("NOVA_STUDIO_BROWSER_SIDECAR_PER_HOST_RPM", "").strip()
            else None
        ),
        help="Per-host CONNECT requests/min flood limit (default: 180, 0 disables)",
    )
    parser.add_argument(
        "--max-egress-mb",
        type=int,
        default=int(os.environ.get("NOVA_STUDIO_BROWSER_SIDECAR_MAX_EGRESS_MB", "200") or 200),
        help="Per-session egress traffic cap in MB (default: 200, 0 disables)",
    )
    parser.add_argument(
        "--requests-per-minute",
        type=int,
        default=None,
        help="Deprecated alias for --per-host-rpm",
    )
    parser.add_argument(
        "--https-only",
        action="store_true",
        default=os.environ.get("NOVA_STUDIO_BROWSER_SIDECAR_HTTPS_ONLY", "").strip().lower()
        in {"1", "true", "yes", "on"},
        help="Disallow plain HTTP port 80 traffic and enforce HTTPS 443 only",
    )
    parser.add_argument(
        "--allow-proxy-fake-ip",
        action="store_true",
        default=os.environ.get("NOVA_STUDIO_BROWSER_SIDECAR_ALLOW_FAKE_IP", "").strip().lower()
        in {"1", "true", "yes", "on"},
        help="Allow Clash/Surge TUN Fake-IP ranges (198.18.0.0/15)",
    )
    args = parser.parse_args(argv)
    max_conns = max(8, min(int(args.max_concurrent_connections), 256))
    raw_per_host = args.per_host_rpm if args.per_host_rpm is not None else args.requests_per_minute
    per_host_rpm = 180 if raw_per_host is None else max(0, min(int(raw_per_host), 2000))
    max_egress_mb = max(0, min(int(args.max_egress_mb), 2048))
    policy = BrowserPolicy(
        mode=args.mode,
        allow_http=not bool(args.https_only),
        allowed_domains=_split_csv(args.allowed_domains),
        denied_domains=_split_csv(args.denied_domains),
        max_concurrent_connections=max_conns,
        per_host_requests_per_minute=per_host_rpm,
        max_egress_mb=max_egress_mb,
    )
    return str(args.host).strip() or "0.0.0.0", int(args.port), policy, bool(args.allow_proxy_fake_ip)


def run_egress_proxy_sidecar(argv: list[str] | None = None) -> int:
    """Run BrowserEgressProxy as a long-lived sidecar process until SIGINT/SIGTERM."""
    host, port, policy, allow_fake_ip = parse_egress_proxy_sidecar_args(argv)
    proxy = BrowserEgressProxy(
        policy,
        bind_host=host,
        port=port,
        allow_proxy_fake_ip=allow_fake_ip,
    )
    stop_event = threading.Event()

    def _handle_stop(_signum: int, _frame: Any) -> None:
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_stop)
        except ValueError:
            # Non-main thread (e.g. unit tests) cannot register signal handlers.
            pass

    listen_url = proxy.start()
    logger.info(
        "Browser egress proxy sidecar listening on %s (mode=%s, allowed=%d, denied=%d)",
        listen_url,
        policy.mode,
        len(policy.allowed_domains),
        len(policy.denied_domains),
    )
    try:
        while not stop_event.wait(0.5):
            continue
    finally:
        proxy.stop()
        logger.info("Browser egress proxy sidecar stopped.")
    return 0


__all__ = [
    "BrowserEgressProxy",
    "parse_egress_proxy_sidecar_args",
    "run_egress_proxy_sidecar",
]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    raise SystemExit(run_egress_proxy_sidecar())
