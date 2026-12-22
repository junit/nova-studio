"""Unified HTTP transport abstraction (SSRF-guarded runtime + mock transport) and response decoders."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
import os
import re
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from .models import CompiledHttpRequest, ExecutionContext, InvocationPayload

DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class RawHttpResponse:
    """Raw HTTP response returned by an HttpTransport implementation."""

    status_code: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    cost_ms: int = 0


class HttpTransport(ABC):
    """Transport boundary shared by all HTTP-based ProtocolDrivers."""

    @abstractmethod
    def send(
        self,
        compiled: CompiledHttpRequest,
        *,
        timeout: float = 15.0,
        ctx: ExecutionContext | None = None,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> RawHttpResponse:
        """Execute ``compiled`` and return raw HTTP response bytes."""


def _normalize_origin_str(raw: str) -> str:
    from core.extensions.network import origin

    scheme, host, port = origin(raw)
    host_part = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    port_part = "" if port == default_port else f":{port}"
    return f"{scheme}://{host_part}{port_part}"


def build_guarded_network_policy(
    ctx: ExecutionContext | None = None,
    *,
    db_path: str | None = None,
):
    """Build SSRF-safe NetworkPolicy merging deployment private origins + env overrides."""
    from core.extensions.network import NetworkPolicy
    from core.network_settings import deployment_network, network_store
    from core.runtime_context import runtime_auth_scope

    active_scope = ctx.auth_scope if ctx is not None else runtime_auth_scope.get()
    deployment_vals = deployment_network(network_store(db_path))["values"]
    approved: list[str] = list(deployment_vals.get("extension_private_origins") or [])
    extra_raw = os.environ.get("NOVA_STUDIO_OPENAPI_PRIVATE_ORIGINS", "")
    for item in extra_raw.split(","):
        cleaned = item.strip()
        if cleaned:
            approved.append(_normalize_origin_str(cleaned))
    deduped = list(dict.fromkeys(_normalize_origin_str(item) for item in approved))
    return NetworkPolicy(
        approved_origins=deduped,
        allow_proxy_fake_ip=bool(deployment_vals.get("allow_proxy_fake_ip", False)),
        scope=active_scope,
        database_path=db_path,
    )


class GuardedHttpTransport(HttpTransport):
    """Production HTTP transport backed by GuardedTransport (DNS pinning + SSRF guard)."""

    def __init__(self, *, db_path: str | None = None) -> None:
        self._db_path = db_path

    async def _send_async(
        self,
        compiled: CompiledHttpRequest,
        *,
        timeout: float,
        ctx: ExecutionContext | None,
        max_response_bytes: int,
    ) -> RawHttpResponse:
        import httpx2
        from core.extensions.network import GuardedTransport

        url = compiled.full_url(redact=False)
        policy = build_guarded_network_policy(ctx, db_path=self._db_path)
        policy.check_resolved(url)
        transport = GuardedTransport(
            policy,
            resource_url=url,
            secret_headers=set(compiled.secret_header_names),
            max_response_bytes=max_response_bytes,
        )
        t0 = time.monotonic()
        async with httpx2.AsyncClient(
            transport=transport,
            follow_redirects=False,
            timeout=httpx2.Timeout(float(timeout)),
        ) as client:
            req_kwargs: dict[str, Any] = {
                "method": compiled.method.upper(),
                "url": url,
                "headers": dict(compiled.headers),
            }
            if compiled.method.upper() not in {"GET", "HEAD", "OPTIONS"} and compiled.body_bytes is not None:
                req_kwargs["content"] = compiled.body_bytes
            response = await client.request(**req_kwargs)
            resp_headers = {str(k): str(v) for k, v in response.headers.items()}
            body = bytes(response.content)
            cost_ms = int((time.monotonic() - t0) * 1000)
            return RawHttpResponse(
                status_code=int(response.status_code),
                headers=resp_headers,
                body=body,
                cost_ms=cost_ms,
            )

    def send(
        self,
        compiled: CompiledHttpRequest,
        *,
        timeout: float = 15.0,
        ctx: ExecutionContext | None = None,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> RawHttpResponse:
        coro_kwargs = {
            "compiled": compiled,
            "timeout": timeout,
            "ctx": ctx,
            "max_response_bytes": max_response_bytes,
        }
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self._send_async(**coro_kwargs))

        import contextvars

        captured_ctx = contextvars.copy_context()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(captured_ctx.run, lambda: asyncio.run(self._send_async(**coro_kwargs)))
            return future.result(timeout=float(timeout) + 5.0)


class InMemoryMockTransport(HttpTransport):
    """Deterministic in-memory transport for unit tests without real network I/O."""

    def __init__(
        self,
        handler: Callable[[CompiledHttpRequest, float], RawHttpResponse] | None = None,
        responses: list[RawHttpResponse] | None = None,
    ) -> None:
        self._handler = handler
        self._queue = list(responses or [])
        self.sent_requests: list[CompiledHttpRequest] = []

    def send(
        self,
        compiled: CompiledHttpRequest,
        *,
        timeout: float = 15.0,
        ctx: ExecutionContext | None = None,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> RawHttpResponse:
        self.sent_requests.append(compiled)
        if self._handler is not None:
            return self._handler(compiled, float(timeout))
        if self._queue:
            return self._queue.pop(0)
        return RawHttpResponse(status_code=200, headers={}, body=b"{}", cost_ms=1)


def _extract_filename_from_disposition(header_val: str) -> str:
    if not header_val:
        return ""
    match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', header_val, re.IGNORECASE)
    return match.group(1).strip() if match else ""


def classify_response_payload(
    raw_body: bytes,
    resp_headers: dict[str, str],
) -> InvocationPayload:
    """Decode raw HTTP bytes into a typed InvocationPayload (JSON/XML/HTML/Text/Image/Binary)."""
    headers_lower = {str(k).lower(): str(v) for k, v in (resp_headers or {}).items()}
    raw_ct = headers_lower.get("content-type", "")
    ct = raw_ct.split(";", 1)[0].strip().lower()
    disposition = headers_lower.get("content-disposition", "")
    filename = _extract_filename_from_disposition(disposition)
    size_bytes = len(raw_body)

    if not raw_body:
        return InvocationPayload(kind="empty", data="", content_type=ct, size_bytes=0)

    is_image = ct.startswith("image/")
    is_binary_ct = (
        is_image
        or ct.startswith(("audio/", "video/"))
        or ct
        in {
            "application/octet-stream",
            "application/pdf",
            "application/zip",
            "application/gzip",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "application/vnd.ms-excel",
        }
        or "attachment" in disposition.lower()
    )

    if is_binary_ct or b"\x00" in raw_body[:1024]:
        kind = "image" if is_image else "binary"
        resolved_ct = ct or "application/octet-stream"
        b64 = base64.b64encode(raw_body).decode("ascii")
        return InvocationPayload(
            kind=kind,
            data={
                "_binary": True,
                "content_type": resolved_ct,
                "size_bytes": size_bytes,
                "filename": filename,
            },
            content_type=resolved_ct,
            size_bytes=size_bytes,
            base64=b64,
            filename=filename,
        )

    text_body = raw_body.decode("utf-8", errors="replace")
    if ct == "application/json" or (ct.startswith("application/") and ct.endswith("+json")):
        try:
            parsed = json.loads(text_body) if text_body.strip() else {}
            return InvocationPayload(
                kind="json",
                data=parsed,
                content_type=ct,
                size_bytes=size_bytes,
            )
        except Exception:
            return InvocationPayload(
                kind="text",
                data=text_body,
                content_type=ct,
                size_bytes=size_bytes,
            )

    if ct in {"application/xml", "text/xml"} or ct.endswith("+xml"):
        parsed_xml = _try_parse_xml(raw_body)
        return InvocationPayload(
            kind="xml",
            data=text_body,
            parsed_data=parsed_xml,
            content_type=ct,
            size_bytes=size_bytes,
        )
    if ct == "text/html":
        return InvocationPayload(kind="html", data=text_body, content_type=ct, size_bytes=size_bytes)

    stripped = text_body.lstrip()
    if stripped:
        try:
            parsed = json.loads(text_body)
            return InvocationPayload(
                kind="json",
                data=parsed,
                content_type=ct or "application/json",
                size_bytes=size_bytes,
            )
        except Exception:
            pass
        if stripped.lower().startswith(("<!doctype html", "<html")):
            return InvocationPayload(
                kind="html",
                data=text_body,
                content_type=ct or "text/html",
                size_bytes=size_bytes,
            )
        if stripped.startswith("<?xml"):
            parsed_xml = _try_parse_xml(raw_body)
            return InvocationPayload(
                kind="xml",
                data=text_body,
                parsed_data=parsed_xml,
                content_type=ct or "application/xml",
                size_bytes=size_bytes,
            )

    return InvocationPayload(
        kind="text",
        data=text_body,
        content_type=ct or "text/plain",
        size_bytes=size_bytes,
    )


def _try_parse_xml(raw_body: bytes) -> dict[str, Any] | None:
    try:
        from .xml_codec import parse_xml_to_dict

        parsed = parse_xml_to_dict(raw_body)
        return parsed if parsed else None
    except Exception:
        return None


def parse_response_cookies(resp_headers: dict[str, str]) -> list[dict[str, str]]:
    """Extract Set-Cookie entries without splitting comma inside Expires attributes."""
    raw_sc = ""
    for k, v in (resp_headers or {}).items():
        if str(k).lower() == "set-cookie":
            raw_sc = str(v)
            break
    if not raw_sc:
        return []
    cookies: list[dict[str, str]] = []
    parts = re.split(r",\s*(?=[A-Za-z0-9_.-]+=)", raw_sc)
    for item in parts:
        segs = [s.strip() for s in item.split(";") if s.strip()]
        if not segs or "=" not in segs[0]:
            continue
        name, value = segs[0].split("=", 1)
        cookies.append(
            {
                "name": name.strip(),
                "value": value.strip(),
                "attributes": "; ".join(segs[1:]),
            }
        )
    return cookies


def extract_host_from_endpoint(endpoint_or_url: str) -> str:
    raw = str(endpoint_or_url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"https://{raw}"
    return urlsplit(raw).netloc.lower()
