"""Stateful OAuth2 & Service Account token exchange + tenant-isolated TTL cache."""

from __future__ import annotations

from abc import ABC, abstractmethod
import base64
from dataclasses import dataclass, field
import hashlib
import json
import threading
import time
from typing import Any, Callable
from urllib.parse import urlencode

from core.runtime_context import runtime_auth_scope

from .models import CompiledHttpRequest, ExecutionContext, ResolvedCredentialProfile
from .transport import GuardedHttpTransport, HttpTransport, parse_response_cookies


@dataclass(frozen=True)
class CachedToken:
    """Short-lived access token returned by a TokenProvider."""

    access_token: str
    token_type: str = "Bearer"
    expires_at: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def is_expired(self, *, now: float | None = None, skew_seconds: float = 60.0) -> bool:
        if not self.access_token:
            return True
        if self.expires_at <= 0:
            return True
        current = float(now if now is not None else time.time())
        return current >= (self.expires_at - max(0.0, float(skew_seconds)))


MAX_TOKEN_CACHE_ENTRIES = 2048


def token_cache_profile_key(profile: ResolvedCredentialProfile) -> str:
    """Namespace TokenCache entries by service_id:env_id so services never collide on 'default'."""
    sid = str(getattr(profile, "service_id", "") or "").strip().lower()
    eid = str(profile.env_id or "").strip()
    return f"{sid}:{eid}" if sid else eid


class TokenCache:
    """Thread-safe, bounded, tenant/service/profile-scoped in-memory TTL cache for tokens."""

    def __init__(
        self,
        clock: Callable[[], float] | None = None,
        *,
        max_entries: int = MAX_TOKEN_CACHE_ENTRIES,
    ) -> None:
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._max_entries = max(16, int(max_entries))
        self._entries: dict[tuple[str, str, str, str, str], CachedToken] = {}

    @staticmethod
    def _scope_tuple(ctx: ExecutionContext | None) -> tuple[str, str, str]:
        scope = ctx.auth_scope if ctx is not None else runtime_auth_scope.get()
        return (
            str(scope.issuer or ""),
            str(scope.tenant_id or ""),
            str(scope.subject or "local"),
        )

    def get(
        self,
        profile_id: str,
        cache_key: str,
        *,
        ctx: ExecutionContext | None = None,
        skew_seconds: float = 60.0,
    ) -> CachedToken | None:
        issuer, tenant_id, subject = self._scope_tuple(ctx)
        full_key = (issuer, tenant_id, subject, str(profile_id or ""), cache_key)
        with self._lock:
            entry = self._entries.get(full_key)
            if entry is None:
                return None
            if entry.is_expired(now=self._clock(), skew_seconds=skew_seconds):
                self._entries.pop(full_key, None)
                return None
            return entry

    def set(
        self,
        profile_id: str,
        cache_key: str,
        token: CachedToken,
        *,
        ctx: ExecutionContext | None = None,
    ) -> None:
        issuer, tenant_id, subject = self._scope_tuple(ctx)
        full_key = (issuer, tenant_id, subject, str(profile_id or ""), cache_key)
        now = float(self._clock())
        with self._lock:
            if full_key in self._entries:
                self._entries.pop(full_key, None)
            elif len(self._entries) >= self._max_entries:
                # Sweep expired entries first; if still full, evict oldest insertion.
                expired_keys = [
                    k for k, entry in self._entries.items()
                    if entry.is_expired(now=now, skew_seconds=0.0)
                ]
                for ek in expired_keys:
                    self._entries.pop(ek, None)
                while len(self._entries) >= self._max_entries:
                    self._entries.pop(next(iter(self._entries)), None)
            self._entries[full_key] = token

    def invalidate(
        self,
        profile_id: str,
        cache_key: str | None = None,
        *,
        ctx: ExecutionContext | None = None,
    ) -> int:
        issuer, tenant_id, subject = self._scope_tuple(ctx)
        removed = 0
        with self._lock:
            for k in list(self._entries.keys()):
                if k[:4] != (issuer, tenant_id, subject, str(profile_id or "")):
                    continue
                if cache_key is not None and k[4] != cache_key:
                    continue
                self._entries.pop(k, None)
                removed += 1
        return removed

    def inspect(
        self,
        profile_id: str,
        *,
        ctx: ExecutionContext | None = None,
    ) -> list[dict[str, Any]]:
        """Return non-secret cache metadata for active tokens under ``profile_id``."""
        issuer, tenant_id, subject = self._scope_tuple(ctx)
        now = float(self._clock())
        summaries: list[dict[str, Any]] = []
        with self._lock:
            for k in list(self._entries.keys()):
                if k[:4] != (issuer, tenant_id, subject, str(profile_id or "")):
                    continue
                entry = self._entries[k]
                if entry.is_expired(now=now, skew_seconds=0.0):
                    self._entries.pop(k, None)
                    continue
                summaries.append(
                    {
                        "token_type": str(entry.token_type or "Bearer"),
                        "expires_at": float(entry.expires_at),
                        "remaining_seconds": max(0, int(entry.expires_at - now)),
                    }
                )
        return summaries

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


default_token_cache = TokenCache()


class TokenProvider(ABC):
    """Contract for stateful credential-to-access-token exchange."""

    @abstractmethod
    def acquire(
        self,
        profile: ResolvedCredentialProfile,
        transport: HttpTransport,
        *,
        ctx: ExecutionContext | None = None,
        force_refresh: bool = False,
    ) -> CachedToken:
        """Acquire a valid access token from cache or upstream token endpoint."""

    def invalidate(
        self,
        profile: ResolvedCredentialProfile,
        *,
        ctx: ExecutionContext | None = None,
    ) -> int:
        """Evict cached tokens associated with ``profile`` in ``ctx``; return evicted count."""
        return 0


_OAUTH2_TOKEN_PRESETS: dict[str, dict[str, Any]] = {
    "wecom": {
        "token_method": "GET",
        "send_as": "query",
        "client_id_param": "corpid",
        "client_secret_param": "corpsecret",
        "include_grant_type": False,
        "token_source": "json",
        "token_response_path": "access_token",
        "expires_in_path": "expires_in",
        "token_in": "query",
        "token_param": "access_token",
    },
    "feishu": {
        "token_method": "POST",
        "send_as": "json",
        "client_id_param": "app_id",
        "client_secret_param": "app_secret",
        "include_grant_type": False,
        "token_source": "json",
        "token_response_path": "tenant_access_token",
        "expires_in_path": "expire",
        "token_in": "header",
    },
    "dingtalk": {
        "token_method": "POST",
        "send_as": "json",
        "client_id_param": "appKey",
        "client_secret_param": "appSecret",
        "include_grant_type": False,
        "token_source": "json",
        "token_response_path": "accessToken",
        "expires_in_path": "expireIn",
        "token_in": "header",
    },
    "endpoint_login": {
        "token_method": "POST",
        "send_as": "json",
        "client_id_param": "username",
        "client_secret_param": "password",
        "include_grant_type": False,
        "token_source": "json",
        "token_response_path": "data.token",
        "expires_in_path": "data.expires_in",
        "token_in": "header",
        "token_header": "Authorization",
    },
}


def _dig_json_path(data: Any, dot_path: str) -> Any:
    current = data
    for seg in str(dot_path or "").split("."):
        clean = seg.strip()
        if not clean:
            continue
        if isinstance(current, dict) and clean in current:
            current = current[clean]
        else:
            return None
    return current


def resolve_oauth2_token_settings(auth_config: dict[str, Any] | None) -> dict[str, Any]:
    """Merge built-in SaaS / endpoint-login preset defaults with explicit auth_config overrides."""
    cfg = dict(auth_config or {})
    preset_name = str(cfg.get("token_preset") or "").strip().lower()
    merged: dict[str, Any] = dict(_OAUTH2_TOKEN_PRESETS.get(preset_name) or {})
    for key, val in cfg.items():
        if val is None:
            continue
        if key == "token_prefix":
            merged[key] = str(val)
            continue
        if isinstance(val, str) and not val.strip() and key in merged:
            continue
        merged[key] = val
    method = str(merged.get("token_method") or "POST").strip().upper() or "POST"
    if method not in {"GET", "POST"}:
        raise ValueError("token_method 仅支持 'GET' 或 'POST'")
    send_as = str(merged.get("send_as") or ("query" if method == "GET" else "form")).strip().lower()
    if send_as not in {"form", "json", "query"}:
        raise ValueError("send_as 仅支持 'form'、'json' 或 'query'")
    if method == "GET":
        send_as = "query"
    token_source = str(merged.get("token_source") or "json").strip().lower()
    if token_source not in {"json", "header", "cookie"}:
        raise ValueError("token_source 仅支持 'json'、'header' 或 'cookie'")
    token_in = str(merged.get("token_in") or "header").strip().lower()
    if token_in not in {"header", "query", "cookie"}:
        raise ValueError("token_in 仅支持 'header'、'query' 或 'cookie'")
    token_header = (
        str(merged.get("token_header") or merged.get("token_header_name") or "Authorization").strip()
        or "Authorization"
    )
    if "token_prefix" in merged and merged["token_prefix"] is not None:
        token_prefix = str(merged["token_prefix"])
    else:
        token_prefix = "Bearer " if token_header.lower() == "authorization" else ""

    token_resp_cookie = str(merged.get("token_response_cookie") or "").strip()
    cookie_name = str(merged.get("cookie_name") or token_resp_cookie).strip()

    merged["token_preset"] = preset_name
    merged["token_method"] = method
    merged["send_as"] = send_as
    merged["client_id_param"] = str(merged.get("client_id_param") or "client_id").strip() or "client_id"
    merged["client_secret_param"] = str(merged.get("client_secret_param") or "client_secret").strip() or "client_secret"
    merged["token_source"] = token_source
    merged["token_response_path"] = str(merged.get("token_response_path") or "access_token").strip() or "access_token"
    merged["token_response_header"] = str(merged.get("token_response_header") or "Authorization").strip() or "Authorization"
    merged["token_response_cookie"] = token_resp_cookie
    merged["expires_in_path"] = str(merged.get("expires_in_path") or "expires_in").strip() or "expires_in"
    merged["token_in"] = token_in
    merged["token_param"] = str(merged.get("token_param") or "access_token").strip() or "access_token"
    merged["token_header"] = token_header
    merged["token_prefix"] = token_prefix
    merged["cookie_name"] = cookie_name
    if "include_grant_type" in merged:
        merged["include_grant_type"] = bool(merged["include_grant_type"])
    else:
        merged["include_grant_type"] = send_as == "form"
    return merged


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _parse_token_response(
    raw_status: int,
    raw_body: bytes,
    now: float,
    *,
    raw_headers: dict[str, str] | None = None,
    token_source: str = "json",
    token_path: str = "access_token",
    token_response_header: str = "Authorization",
    token_response_cookie: str = "",
    expires_in_path: str = "expires_in",
) -> CachedToken:
    text = (raw_body or b"").decode("utf-8", errors="replace").strip()
    parsed: dict[str, Any] = {}
    if text:
        try:
            loaded = json.loads(text)
        except Exception as exc:
            if token_source == "json":
                raise ValueError(f"令牌端点返回非 JSON 响应 (HTTP {raw_status}): {text[:200]}") from exc
        else:
            if isinstance(loaded, dict):
                parsed = loaded
            elif token_source == "json":
                raise ValueError(f"令牌端点返回格式不合法 (HTTP {raw_status})")

    if raw_status < 200 or raw_status >= 300:
        err_code = str(parsed.get("error") or parsed.get("errcode") or parsed.get("code") or f"HTTP_{raw_status}")
        err_desc = str(
            parsed.get("error_description")
            or parsed.get("errmsg")
            or parsed.get("msg")
            or parsed.get("message")
            or text[:200]
            or f"HTTP {raw_status}"
        )
        raise ValueError(f"令牌获取失败 ({err_code}): {err_desc}")

    access_token = ""
    if token_source == "header":
        hdr_target = str(token_response_header or token_path or "Authorization").strip().lower()
        for k, v in (raw_headers or {}).items():
            if str(k).strip().lower() == hdr_target:
                raw_val = str(v or "").strip()
                if raw_val.lower().startswith("bearer "):
                    raw_val = raw_val[7:].strip()
                access_token = raw_val
                break
        if not access_token:
            raise ValueError(f"登录响应头缺少 {token_response_header or hdr_target}")
    elif token_source == "cookie":
        cookies = parse_response_cookies(raw_headers or {})
        target_cookie = str(token_response_cookie or "").strip().lower()
        if target_cookie:
            matched = next(
                (str(c.get("value") or "") for c in cookies if str(c.get("name") or "").strip().lower() == target_cookie),
                "",
            )
            if not matched:
                raise ValueError(f"登录响应未返回 Cookie '{token_response_cookie}'")
            access_token = matched
        else:
            pairs = [
                f"{c['name']}={c['value']}"
                for c in cookies
                if c.get("name") and c.get("value") is not None
            ]
            if not pairs:
                raise ValueError("登录响应未返回任何 Set-Cookie")
            access_token = "; ".join(pairs)
    else:
        extracted = _dig_json_path(parsed, token_path)
        if (extracted is None or extracted == "") and token_path == "access_token":
            extracted = parsed.get("access_token")
        elif (extracted is None or extracted == "") and token_path == "data.token":
            extracted = parsed.get("token") or parsed.get("access_token")
        access_token = str(extracted or "").strip()
        if not access_token:
            biz_code = parsed.get("errcode") if parsed.get("errcode") not in (None, 0, "0") else parsed.get("code")
            if biz_code not in (None, 0, "0", ""):
                biz_msg = str(parsed.get("errmsg") or parsed.get("msg") or parsed.get("message") or text[:200])
                raise ValueError(f"令牌获取失败 ({biz_code}): {biz_msg}")
            raise ValueError(f"令牌响应缺少 {token_path}")

    token_type = str(parsed.get("token_type") or "Bearer").strip() or "Bearer"
    raw_expires = _dig_json_path(parsed, expires_in_path) if parsed else None
    if raw_expires is None and parsed and expires_in_path == "expires_in":
        raw_expires = parsed.get("expires_in", 3600)
    try:
        expires_in = max(1, int(float(raw_expires if raw_expires is not None else 3600)))
    except (TypeError, ValueError):
        expires_in = 3600

    return CachedToken(
        access_token=access_token,
        token_type=token_type,
        expires_at=now + float(expires_in),
        metadata={"expires_in": expires_in, "scope": str(parsed.get("scope") or "")},
    )


class OAuth2ClientCredentialsTokenProvider(TokenProvider):
    """RFC 6749, SaaS, & custom login endpoint token exchange provider."""

    def __init__(
        self,
        *,
        cache: TokenCache | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._cache = cache or default_token_cache
        self._clock = clock or time.time

    def invalidate(
        self,
        profile: ResolvedCredentialProfile,
        *,
        ctx: ExecutionContext | None = None,
    ) -> int:
        return self._cache.invalidate(token_cache_profile_key(profile), ctx=ctx)

    @staticmethod
    def _resolve_token_url(profile: ResolvedCredentialProfile) -> str:
        cfg = profile.auth_config or {}
        sec = profile.auth_secrets or {}
        explicit = str(cfg.get("token_url") or sec.get("token_url") or "").strip()
        if explicit:
            return explicit
        tenant_id = str(cfg.get("tenant_id") or sec.get("tenant_id") or "").strip()
        if tenant_id:
            return f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
        raise ValueError("OAuth2/登录换票缺少 token_url 或 tenant_id")

    def acquire(
        self,
        profile: ResolvedCredentialProfile,
        transport: HttpTransport,
        *,
        ctx: ExecutionContext | None = None,
        force_refresh: bool = False,
    ) -> CachedToken:
        cfg = resolve_oauth2_token_settings(profile.auth_config or {})
        sec = profile.auth_secrets or {}
        token_url = self._resolve_token_url(profile)
        client_id = str(
            sec.get("client_id")
            or sec.get("username")
            or cfg.get("client_id")
            or cfg.get("username")
            or ""
        ).strip()
        client_secret = str(sec.get("client_secret") or sec.get("password") or "").strip()
        scope = str(cfg.get("scope") or sec.get("scope") or "").strip()
        resource = str(cfg.get("resource") or sec.get("resource") or "").strip()
        auth_method = str(cfg.get("client_auth_method") or "body").strip().lower()
        token_method = str(cfg["token_method"])
        send_as = str(cfg["send_as"])
        id_param = str(cfg["client_id_param"])
        secret_param = str(cfg["client_secret_param"])
        include_grant = bool(cfg["include_grant_type"])
        grant_type = str(cfg.get("grant_type") or "client_credentials").strip() or "client_credentials"
        token_source = str(cfg["token_source"])
        token_path = str(cfg["token_response_path"])
        token_resp_hdr = str(cfg["token_response_header"])
        token_resp_cookie = str(cfg["token_response_cookie"])
        expires_path = str(cfg["expires_in_path"])
        extra_params = cfg.get("extra_token_params")
        extra_dict = extra_params if isinstance(extra_params, dict) else {}

        if not client_id or not client_secret:
            raise ValueError("登录/OAuth2 换票缺少账号或密钥 (client_id/username 或 client_secret/password)")

        key_material = "|".join(
            [
                "oauth2_client_credentials",
                str(cfg.get("token_preset") or ""),
                token_url,
                token_method,
                send_as,
                id_param,
                token_source,
                token_path,
                token_resp_hdr,
                token_resp_cookie,
                json.dumps(extra_dict, ensure_ascii=False, sort_keys=True),
                client_id,
                hashlib.sha256(client_secret.encode("utf-8")).hexdigest()[:16],
                scope,
                resource,
                auth_method,
            ]
        )
        cache_key = hashlib.sha256(key_material.encode("utf-8")).hexdigest()
        if not force_refresh:
            cached = self._cache.get(token_cache_profile_key(profile), cache_key, ctx=ctx)
            if cached is not None:
                return cached

        headers: dict[str, str] = {"Accept": "application/json"}
        secret_headers: set[str] = set()
        secret_queries: set[str] = set()
        query_params: list[tuple[str, str]] = []
        body_bytes: bytes | None = None
        curl_body_mode = "none"

        if send_as == "query":
            pairs: dict[str, Any] = dict(extra_dict)
            if include_grant:
                pairs["grant_type"] = grant_type
            pairs[id_param] = client_id
            pairs[secret_param] = client_secret
            if scope:
                pairs["scope"] = scope
            if resource:
                pairs["resource"] = resource
            query_params = [(str(k), str(v)) for k, v in pairs.items() if v is not None]
            secret_queries.add(secret_param)
        elif send_as == "json":
            payload_dict: dict[str, Any] = dict(extra_dict)
            if include_grant:
                payload_dict["grant_type"] = grant_type
            payload_dict[id_param] = client_id
            payload_dict[secret_param] = client_secret
            if scope:
                payload_dict["scope"] = scope
            if resource:
                payload_dict["resource"] = resource
            headers["Content-Type"] = "application/json"
            body_bytes = json.dumps(payload_dict, ensure_ascii=False).encode("utf-8")
            curl_body_mode = "json"
        else:
            form: list[tuple[str, str]] = []
            if include_grant:
                form.append(("grant_type", grant_type))
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            if auth_method == "basic":
                encoded = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode(
                    "ascii"
                )
                headers["Authorization"] = f"Basic {encoded}"
                secret_headers.add("Authorization")
            else:
                form.append((id_param, client_id))
                form.append((secret_param, client_secret))

            if scope:
                form.append(("scope", scope))
            if resource:
                form.append(("resource", resource))
            for k, v in extra_dict.items():
                if v is not None:
                    form.append((str(k), str(v)))
            body_bytes = urlencode(form).encode("utf-8")
            curl_body_mode = "urlencoded"

        compiled = CompiledHttpRequest(
            method=token_method,
            base_and_path=token_url,
            query_params=query_params,
            headers=headers,
            body_bytes=body_bytes,
            curl_body_mode=curl_body_mode,
            secret_header_names=secret_headers,
            secret_query_names=secret_queries,
        )
        active_transport = transport or GuardedHttpTransport()
        raw_resp = active_transport.send(compiled, timeout=15.0, ctx=ctx)
        token = _parse_token_response(
            raw_resp.status_code,
            raw_resp.body,
            float(self._clock()),
            raw_headers=raw_resp.headers,
            token_source=token_source,
            token_path=token_path,
            token_response_header=token_resp_hdr,
            token_response_cookie=token_resp_cookie,
            expires_in_path=expires_path,
        )
        self._cache.set(token_cache_profile_key(profile), cache_key, token, ctx=ctx)
        return token


class JwtAssertionTokenProvider(TokenProvider):
    """RS256 JWT assertion exchange (GCP Service Account / RFC 7523 jwt-bearer)."""

    def __init__(
        self,
        *,
        cache: TokenCache | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._cache = cache or default_token_cache
        self._clock = clock or time.time

    def invalidate(
        self,
        profile: ResolvedCredentialProfile,
        *,
        ctx: ExecutionContext | None = None,
    ) -> int:
        return self._cache.invalidate(token_cache_profile_key(profile), ctx=ctx)

    @staticmethod
    def _build_signed_jwt(
        *,
        client_email: str,
        private_key_pem: str,
        token_uri: str,
        scope: str,
        audience: str,
        private_key_id: str,
        issued_at: int,
    ) -> str:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        header: dict[str, Any] = {"alg": "RS256", "typ": "JWT"}
        if private_key_id:
            header["kid"] = private_key_id

        claims: dict[str, Any] = {
            "iss": client_email,
            "sub": client_email,
            "aud": audience or token_uri,
            "iat": issued_at,
            "exp": issued_at + 3600,
        }
        if scope:
            claims["scope"] = scope

        signing_input = (
            f"{_b64url(json.dumps(header, separators=(',', ':')).encode('utf-8'))}."
            f"{_b64url(json.dumps(claims, separators=(',', ':')).encode('utf-8'))}"
        )
        key = serialization.load_pem_private_key(
            private_key_pem.encode("utf-8"),
            password=None,
        )
        signature = key.sign(  # type: ignore[union-attr]
            signing_input.encode("ascii"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return f"{signing_input}.{_b64url(signature)}"

    def acquire(
        self,
        profile: ResolvedCredentialProfile,
        transport: HttpTransport,
        *,
        ctx: ExecutionContext | None = None,
        force_refresh: bool = False,
    ) -> CachedToken:
        cfg = profile.auth_config or {}
        sec = profile.auth_secrets or {}
        client_email = str(sec.get("client_email") or cfg.get("client_email") or "").strip()
        private_key = str(sec.get("private_key") or "").strip()
        # Allow JSON-escaped newlines ("\n") in UI/vault storage
        if "\\n" in private_key and "-----BEGIN" in private_key:
            private_key = private_key.replace("\\n", "\n")
        token_uri = str(
            cfg.get("token_uri")
            or sec.get("token_uri")
            or "https://oauth2.googleapis.com/token"
        ).strip()
        scope = str(
            cfg.get("scope")
            or sec.get("scope")
            or "https://www.googleapis.com/auth/cloud-platform"
        ).strip()
        audience = str(cfg.get("audience") or token_uri).strip()
        private_key_id = str(
            cfg.get("private_key_id") or sec.get("private_key_id") or ""
        ).strip()

        if not client_email or not private_key:
            raise ValueError("GCP Service Account 缺少 client_email 或 private_key")

        key_material = "|".join(
            [
                "gcp_service_account",
                token_uri,
                client_email,
                hashlib.sha256(private_key.encode("utf-8")).hexdigest()[:16],
                scope,
                audience,
            ]
        )
        cache_key = hashlib.sha256(key_material.encode("utf-8")).hexdigest()
        if not force_refresh:
            cached = self._cache.get(token_cache_profile_key(profile), cache_key, ctx=ctx)
            if cached is not None:
                return cached

        now = float(self._clock())
        assertion = self._build_signed_jwt(
            client_email=client_email,
            private_key_pem=private_key,
            token_uri=token_uri,
            scope=scope,
            audience=audience,
            private_key_id=private_key_id,
            issued_at=int(now),
        )
        body_bytes = urlencode(
            [
                ("grant_type", "urn:ietf:params:oauth:grant-type:jwt-bearer"),
                ("assertion", assertion),
            ]
        ).encode("utf-8")
        compiled = CompiledHttpRequest(
            method="POST",
            base_and_path=token_uri,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            body_bytes=body_bytes,
            curl_body_mode="urlencoded",
        )
        active_transport = transport or GuardedHttpTransport()
        raw_resp = active_transport.send(compiled, timeout=15.0, ctx=ctx)
        token = _parse_token_response(raw_resp.status_code, raw_resp.body, now)
        self._cache.set(token_cache_profile_key(profile), cache_key, token, ctx=ctx)
        return token
