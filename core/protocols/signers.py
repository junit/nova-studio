"""Orthogonal authentication signers and signer registry for all HTTP protocols."""

from __future__ import annotations

from abc import ABC, abstractmethod
import base64
from datetime import datetime, timezone
import hashlib
import hmac
import random
import time
from typing import TYPE_CHECKING, Callable
from urllib.parse import quote, urlsplit
import uuid

from .models import (
    CompiledHttpRequest,
    ExecutionContext,
    OperationSpec,
    REDACTED_VALUE,
    ResolvedCredentialProfile,
)

if TYPE_CHECKING:
    from .tokens import TokenProvider
    from .transport import HttpTransport


def validate_header_text(label: str, value: str) -> str:
    """Reject control characters and non-ASCII bytes in HTTP header names/values."""
    text = str(value or "")
    if not text:
        raise ValueError(f"{label} 不能为空")
    if "\0" in text or "\r" in text or "\n" in text:
        raise ValueError(f"{label} 包含非法控制字符")
    if any(not 32 <= ord(ch) < 127 for ch in text):
        raise ValueError(f"{label} 必须仅包含可见 ASCII 字符")
    return text


def rfc3986_quote(value: object) -> str:
    """Encode string strictly per RFC 3986 (spaces as %20, unreserved -_.~ untouched)."""
    return quote(str(value), safe="-_.~")


def set_header_ci(headers: dict[str, str], name: str, value: str) -> None:
    """Set HTTP header case-insensitively while replacing any existing cased key."""
    target = name.lower()
    for existing in [k for k in headers if k.lower() == target]:
        del headers[existing]
    headers[name] = value


def get_header_ci(headers: dict[str, str], name: str) -> str | None:
    target = name.lower()
    for k, v in headers.items():
        if k.lower() == target:
            return v
    return None


class AuthSigner(ABC):
    """Protocol-independent credential applicator / request signer."""

    scheme: str

    @abstractmethod
    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        """Mutate ``compiled`` in-place with auth headers/query and exact secret markers."""

    def invalidate_cached_credentials(
        self,
        profile: ResolvedCredentialProfile,
        *,
        ctx: ExecutionContext | None = None,
    ) -> bool:
        """Clear any cached stateful credentials for ``profile`` so the next request re-authenticates."""
        return False


class NoAuthSigner(AuthSigner):
    scheme = "none"

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        return


class BearerAuthSigner(AuthSigner):
    scheme = "bearer"

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        token = str(profile.auth_secrets.get("token") or "").strip()
        if include_secrets:
            if not token:
                raise ValueError("Bearer Token 鉴权需要填写 token")
            validate_header_text("Bearer Token", token)
            set_header_ci(compiled.headers, "Authorization", f"Bearer {token}")
        else:
            set_header_ci(compiled.headers, "Authorization", f"Bearer {REDACTED_VALUE}")
        compiled.secret_header_names.add("Authorization")


class ApiKeyAuthSigner(AuthSigner):
    scheme = "api_key"

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        location = str(profile.auth_config.get("in") or "header").strip().lower()
        if location not in {"header", "query"}:
            raise ValueError("API Key 位置仅支持 'header' 或 'query'")
        default_name = "api_key" if location == "query" else "X-API-Key"
        param_name = validate_header_text(
            "API Key 参数名",
            str(profile.auth_config.get("name") or default_name).strip(),
        )
        raw_key = str(profile.auth_secrets.get("api_key") or "").strip()
        if include_secrets and not raw_key:
            raise ValueError("API Key 鉴权需要填写 api_key")
        val = raw_key if include_secrets else REDACTED_VALUE

        if location == "query":
            compiled.query_params = [
                (k, v)
                for k, v in compiled.query_params
                if k.lower() != param_name.lower()
            ]
            compiled.query_params.append((param_name, val))
            compiled.secret_query_names.add(param_name)
        else:
            if include_secrets:
                validate_header_text(f"API Key 请求头 {param_name}", val)
            set_header_ci(compiled.headers, param_name, val)
            compiled.secret_header_names.add(param_name)


class BasicAuthSigner(AuthSigner):
    scheme = "basic"

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        username = str(profile.auth_config.get("username") or "").strip()
        password = str(profile.auth_secrets.get("password") or "")
        if include_secrets:
            if not username:
                raise ValueError("Basic 鉴权需要填写用户名 username")
            if "\0" in username or "\r" in username or "\n" in username or ":" in username:
                raise ValueError("Basic 鉴权用户名不能包含冒号或控制字符")
            if not password:
                raise ValueError("Basic 鉴权需要填写密码 password")
            if "\0" in password or "\r" in password or "\n" in password:
                raise ValueError("Basic 鉴权密码包含非法控制字符")
            encoded = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode(
                "ascii"
            )
            set_header_ci(compiled.headers, "Authorization", f"Basic {encoded}")
        else:
            set_header_ci(compiled.headers, "Authorization", f"Basic {REDACTED_VALUE}")
        compiled.secret_header_names.add("Authorization")


class CustomHeadersAuthSigner(AuthSigner):
    scheme = "headers"

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        raw_headers = profile.auth_secrets.get("headers")
        if isinstance(raw_headers, dict) and raw_headers:
            for raw_k, raw_v in raw_headers.items():
                hk = validate_header_text("自定义请求头名称", str(raw_k).strip())
                hv = (
                    validate_header_text(f"自定义请求头 {hk}", str(raw_v).strip())
                    if include_secrets
                    else REDACTED_VALUE
                )
                set_header_ci(compiled.headers, hk, hv)
                compiled.secret_header_names.add(hk)
            return

        if include_secrets:
            raise ValueError("自定义请求头鉴权至少需要配置一个请求头键值对")

        # Preview without decrypted secrets can advertise configured header names if provided
        hint_names = profile.auth_config.get("header_names")
        if isinstance(hint_names, list):
            for name in hint_names:
                clean = str(name or "").strip()
                if clean:
                    hk = validate_header_text("自定义请求头名称", clean)
                    set_header_ci(compiled.headers, hk, REDACTED_VALUE)
                    compiled.secret_header_names.add(hk)


class TencentImUserSigSigner(AuthSigner):
    """Tencent Cloud IM v4 REST UserSig query signer."""

    scheme = "tc_im_usersig"

    def __init__(
        self,
        rand_fn: Callable[[], int] | None = None,
    ) -> None:
        self._rand_fn = rand_fn or (lambda: random.randint(0, 4294967295))

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        sdkappid = profile.auth_config.get("sdkappid") or profile.extra.get("sdkappid")
        admin_user = str(
            profile.auth_config.get("admin_user")
            or profile.extra.get("admin_user")
            or "administrator"
        ).strip()
        secret_key = str(profile.auth_secrets.get("secret_key") or "")

        if include_secrets:
            if not sdkappid or not secret_key:
                raise ValueError("SDKAppID 或 SecretKey 未配置，请先完善配置信息")
            from core.sig_util import gen_user_sig

            usersig = gen_user_sig(int(sdkappid), secret_key, admin_user)
        else:
            usersig = REDACTED_VALUE

        rand_val = str(self._rand_fn())
        auth_pairs = [
            ("sdkappid", str(sdkappid or "")),
            ("identifier", admin_user),
            ("usersig", usersig),
            ("random", rand_val),
            ("contenttype", "json"),
        ]
        auth_keys = {k for k, _ in auth_pairs}
        existing = [
            (k, v)
            for k, v in compiled.query_params
            if k.lower() not in auth_keys
        ]
        compiled.query_params = [*auth_pairs, *existing]
        compiled.secret_query_names.add("usersig")


class TencentCloudTc3Signer(AuthSigner):
    """Tencent Cloud API 3.0 TC3-HMAC-SHA256 signer (byte-for-byte parity with legacy)."""

    scheme = "tc3_hmac_sha256"

    def __init__(self, clock: Callable[[], int] | None = None) -> None:
        self._clock = clock or (lambda: int(time.time()))

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        secret_id = str(
            profile.auth_secrets.get("secret_id")
            or profile.auth_config.get("secret_id")
            or ""
        ).strip()
        secret_key = str(profile.auth_secrets.get("secret_key") or "").strip()
        if include_secrets:
            if not secret_id or not secret_key:
                raise ValueError("腾讯云 API 密钥 (SecretId 或 SecretKey) 未配置，请先在环境配置中填写")
        else:
            secret_id = secret_id or "AKID_PREVIEW_SECRET_ID"
            secret_key = secret_key or "PREVIEW_SECRET_KEY"

        op_meta = op.protocol_meta if op else {}
        service = str(
            compiled.protocol_meta.get("service")
            or op_meta.get("service")
            or (op.ref.service_id if op else "")
        ).strip().lower()
        action = str(
            compiled.protocol_meta.get("action")
            or op_meta.get("action")
            or (op.ref.operation_id if op else "")
        ).strip()
        version = str(
            compiled.protocol_meta.get("version") or op_meta.get("version") or ""
        ).strip()
        region = str(
            profile.region or compiled.protocol_meta.get("region") or "ap-guangzhou"
        ).strip()
        if not service or not action:
            raise ValueError("腾讯云 API 3.0 签名缺少 service 或 action")

        parsed = urlsplit(compiled.base_and_path)
        host = parsed.netloc.lower()
        if not host:
            raise ValueError("腾讯云 API 3.0 签名缺少合法 Host")

        timestamp = int(self._clock())
        date_str = time.strftime("%Y-%m-%d", time.gmtime(timestamp))
        content_type = "application/json; charset=utf-8"
        payload_bytes = compiled.body_bytes if compiled.body_bytes is not None else b"{}"

        canonical_headers = (
            f"content-type:{content_type}\n"
            f"host:{host}\n"
            f"x-tc-action:{action.lower()}\n"
        )
        signed_headers = "content-type;host;x-tc-action"
        hashed_payload = hashlib.sha256(payload_bytes).hexdigest()
        canonical_request = (
            f"POST\n/\n\n{canonical_headers}\n{signed_headers}\n{hashed_payload}"
        )

        algorithm = "TC3-HMAC-SHA256"
        credential_scope = f"{date_str}/{service}/tc3_request"
        hashed_canonical = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
        string_to_sign = f"{algorithm}\n{timestamp}\n{credential_scope}\n{hashed_canonical}"

        def _hmac_digest(key: bytes, msg: str) -> bytes:
            return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

        secret_date = _hmac_digest(("TC3" + secret_key).encode("utf-8"), date_str)
        secret_service = _hmac_digest(secret_date, service)
        secret_signing = _hmac_digest(secret_service, "tc3_request")
        signature = hmac.new(
            secret_signing, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        authorization = (
            f"{algorithm} Credential={secret_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )

        set_header_ci(compiled.headers, "Content-Type", content_type)
        set_header_ci(compiled.headers, "Host", host)
        set_header_ci(compiled.headers, "Authorization", authorization)
        set_header_ci(compiled.headers, "X-TC-Action", action)
        set_header_ci(compiled.headers, "X-TC-Version", version)
        set_header_ci(compiled.headers, "X-TC-Timestamp", str(timestamp))
        set_header_ci(compiled.headers, "X-TC-Region", region)
        compiled.secret_header_names.add("Authorization")


class AliyunAcs3Signer(AuthSigner):
    """Alibaba Cloud V3 ACS3-HMAC-SHA256 signer supporting both RPC and ROA styles."""

    scheme = "aliyun_acs3"

    def __init__(
        self,
        clock: Callable[[], int] | None = None,
        nonce_fn: Callable[[], str] | None = None,
    ) -> None:
        self._clock = clock or (lambda: int(time.time()))
        self._nonce_fn = nonce_fn or (lambda: uuid.uuid4().hex)

    @staticmethod
    def _encode_canonical_uri(raw_path: str) -> str:
        path = raw_path or "/"
        if not path.startswith("/"):
            path = "/" + path
        if path == "/":
            return "/"
        from urllib.parse import unquote

        segments = path.split("/")
        encoded_segments = [rfc3986_quote(unquote(seg)) if seg else "" for seg in segments]
        return "/".join(encoded_segments) or "/"

    @staticmethod
    def _build_canonical_query(query_params: list[tuple[str, str]]) -> str:
        if not query_params:
            return ""
        encoded = sorted(
            (rfc3986_quote(k), rfc3986_quote(v)) for k, v in query_params
        )
        return "&".join(f"{ek}={ev}" if ev != "" else f"{ek}=" for ek, ev in encoded)

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        access_key_id = str(
            profile.auth_secrets.get("access_key_id")
            or profile.auth_config.get("access_key_id")
            or ""
        ).strip()
        access_key_secret = str(profile.auth_secrets.get("access_key_secret") or "").strip()
        security_token = str(profile.auth_secrets.get("security_token") or "").strip()

        if include_secrets:
            if not access_key_id or not access_key_secret:
                raise ValueError("阿里云 API 密钥 (AccessKeyId 或 AccessKeySecret) 未配置")
        else:
            access_key_id = access_key_id or "LTAI_PREVIEW_ACCESS_KEY_ID"
            access_key_secret = access_key_secret or "PREVIEW_ACCESS_KEY_SECRET"

        op_meta = op.protocol_meta if op else {}
        action = str(
            compiled.protocol_meta.get("action")
            or op_meta.get("action")
            or (op.ref.operation_id if op else "")
        ).strip()
        version = str(
            compiled.protocol_meta.get("version") or op_meta.get("version") or ""
        ).strip()
        if not action or not version:
            raise ValueError("阿里云 ACS3 签名缺少 action 或 version")

        parsed = urlsplit(compiled.base_and_path)
        host = parsed.netloc.lower()
        if not host:
            raise ValueError("阿里云 ACS3 签名缺少合法 Host")

        timestamp = int(self._clock())
        acs_date = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))
        nonce = str(self._nonce_fn())
        payload_bytes = compiled.body_bytes if compiled.body_bytes is not None else b""
        hashed_payload = hashlib.sha256(payload_bytes).hexdigest()

        set_header_ci(compiled.headers, "host", host)
        set_header_ci(compiled.headers, "x-acs-action", action)
        set_header_ci(compiled.headers, "x-acs-version", version)
        set_header_ci(compiled.headers, "x-acs-date", acs_date)
        set_header_ci(compiled.headers, "x-acs-signature-nonce", nonce)
        set_header_ci(compiled.headers, "x-acs-content-sha256", hashed_payload)
        if security_token:
            token_val = security_token if include_secrets else REDACTED_VALUE
            set_header_ci(compiled.headers, "x-acs-security-token", token_val)
            compiled.secret_header_names.add("x-acs-security-token")

        # ACS3 signs host, content-type (if present), and all x-acs-* headers.
        signable: dict[str, str] = {}
        for k, v in compiled.headers.items():
            kl = k.lower()
            if kl in {"host", "content-type"} or kl.startswith("x-acs-"):
                signable[kl] = str(v).strip()

        sorted_names = sorted(signable.keys())
        canonical_headers = "".join(f"{name}:{signable[name]}\n" for name in sorted_names)
        signed_headers = ";".join(sorted_names)
        canonical_uri = self._encode_canonical_uri(parsed.path or "/")
        canonical_query = self._build_canonical_query(compiled.query_params)
        compiled.rfc3986_query = True

        canonical_request = (
            f"{compiled.method.upper()}\n"
            f"{canonical_uri}\n"
            f"{canonical_query}\n"
            f"{canonical_headers}\n"
            f"{signed_headers}\n"
            f"{hashed_payload}"
        )
        hashed_canonical = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
        string_to_sign = f"ACS3-HMAC-SHA256\n{hashed_canonical}"
        signature = hmac.new(
            access_key_secret.encode("utf-8"),
            string_to_sign.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

        authorization = (
            f"ACS3-HMAC-SHA256 Credential={access_key_id},"
            f"SignedHeaders={signed_headers},Signature={signature}"
        )
        set_header_ci(compiled.headers, "Authorization", authorization)
        compiled.secret_header_names.add("Authorization")


class AwsSigV4Signer(AuthSigner):
    """AWS Signature Version 4 signer (``AWS4-HMAC-SHA256``)."""

    scheme = "aws_sigv4"

    def __init__(self, clock: Callable[[], int] | None = None) -> None:
        self._clock = clock or (lambda: int(time.time()))

    @staticmethod
    def _hmac_sha256(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    @staticmethod
    def _canonical_uri(raw_path: str, *, single_encode: bool) -> str:
        path = raw_path or "/"
        if not path.startswith("/"):
            path = "/" + path
        if path == "/":
            return "/"
        from urllib.parse import unquote

        segments = path.split("/")
        if single_encode:
            encoded = [rfc3986_quote(unquote(seg)) if seg else "" for seg in segments]
        else:
            encoded = [rfc3986_quote(rfc3986_quote(unquote(seg))) if seg else "" for seg in segments]
        return "/".join(encoded) or "/"

    @staticmethod
    def _canonical_query(query_params: list[tuple[str, str]]) -> str:
        if not query_params:
            return ""
        encoded = sorted((rfc3986_quote(k), rfc3986_quote(v)) for k, v in query_params)
        return "&".join(f"{ek}={ev}" for ek, ev in encoded)

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        access_key_id = str(
            profile.auth_secrets.get("access_key_id")
            or profile.auth_config.get("access_key_id")
            or ""
        ).strip()
        secret_access_key = str(profile.auth_secrets.get("secret_access_key") or "").strip()
        session_token = str(profile.auth_secrets.get("session_token") or "").strip()

        if include_secrets:
            if not access_key_id or not secret_access_key:
                raise ValueError("AWS API 密钥 (access_key_id 或 secret_access_key) 未配置")
        else:
            access_key_id = access_key_id or "AKIA_PREVIEW_ACCESS_KEY"
            secret_access_key = secret_access_key or "PREVIEW_AWS_SECRET_KEY"

        parsed = urlsplit(compiled.base_and_path)
        host = parsed.netloc.lower()
        if not host:
            raise ValueError("AWS SigV4 签名缺少合法 Host")

        op_meta = op.protocol_meta if op else {}
        host_parts = [p for p in host.split(".") if p]
        service = str(
            compiled.protocol_meta.get("aws_service")
            or op_meta.get("aws_service")
            or profile.auth_config.get("service")
            or (host_parts[0] if host_parts else "")
        ).strip().lower()
        region = str(
            profile.region
            or compiled.protocol_meta.get("region")
            or op_meta.get("region")
            or profile.auth_config.get("region")
            or (host_parts[1] if len(host_parts) >= 4 else "us-east-1")
        ).strip().lower()
        if not service or not region:
            raise ValueError("AWS SigV4 签名缺少 service 或 region")

        gm = time.gmtime(int(self._clock()))
        amz_date = time.strftime("%Y%m%dT%H%M%SZ", gm)
        date_stamp = amz_date[:8]

        use_unsigned = bool(profile.auth_config.get("unsigned_payload")) or service == "s3"
        if use_unsigned:
            payload_hash = "UNSIGNED-PAYLOAD"
        else:
            payload_bytes = compiled.body_bytes if compiled.body_bytes is not None else b""
            payload_hash = hashlib.sha256(payload_bytes).hexdigest()

        set_header_ci(compiled.headers, "Host", host)
        set_header_ci(compiled.headers, "x-amz-date", amz_date)
        set_header_ci(compiled.headers, "x-amz-content-sha256", payload_hash)
        if session_token:
            set_header_ci(
                compiled.headers,
                "x-amz-security-token",
                session_token if include_secrets else REDACTED_VALUE,
            )
            compiled.secret_header_names.add("x-amz-security-token")

        sign_map: dict[str, str] = {}
        for hk, hv in compiled.headers.items():
            lk = hk.lower()
            if lk == "host" or lk.startswith("x-amz-") or lk == "content-type":
                sign_map[lk] = " ".join(str(hv).strip().split())

        sorted_names = sorted(sign_map.keys())
        canonical_headers = "".join(f"{name}:{sign_map[name]}\n" for name in sorted_names)
        signed_headers = ";".join(sorted_names)
        canonical_uri = self._canonical_uri(parsed.path or "/", single_encode=(service == "s3"))
        canonical_query = self._canonical_query(compiled.query_params)
        compiled.rfc3986_query = True

        canonical_request = (
            f"{compiled.method.upper()}\n"
            f"{canonical_uri}\n"
            f"{canonical_query}\n"
            f"{canonical_headers}\n"
            f"{signed_headers}\n"
            f"{payload_hash}"
        )
        credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
        string_to_sign = (
            f"AWS4-HMAC-SHA256\n"
            f"{amz_date}\n"
            f"{credential_scope}\n"
            f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
        )

        k_date = self._hmac_sha256(f"AWS4{secret_access_key}".encode("utf-8"), date_stamp)
        k_region = hmac.new(k_date, region.encode("utf-8"), hashlib.sha256).digest()
        k_service = hmac.new(k_region, service.encode("utf-8"), hashlib.sha256).digest()
        k_signing = hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()
        signature = hmac.new(
            k_signing, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()

        authorization = (
            f"AWS4-HMAC-SHA256 Credential={access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        set_header_ci(compiled.headers, "Authorization", authorization)
        compiled.secret_header_names.add("Authorization")


class OAuth2ClientCredentialsSigner(AuthSigner):
    """Stateful OAuth2 ``client_credentials``, SaaS, & login-endpoint signer."""

    scheme = "oauth2_client_credentials"
    default_preset = ""

    def __init__(self, provider: TokenProvider | None = None) -> None:
        self._provider = provider

    def _get_provider(self) -> TokenProvider:
        if self._provider is None:
            from .tokens import OAuth2ClientCredentialsTokenProvider

            self._provider = OAuth2ClientCredentialsTokenProvider()
        return self._provider

    def _effective_profile(self, profile: ResolvedCredentialProfile) -> ResolvedCredentialProfile:
        if not self.default_preset or (profile.auth_config or {}).get("token_preset"):
            return profile
        from dataclasses import replace

        merged_cfg = {"token_preset": self.default_preset, **(profile.auth_config or {})}
        return replace(profile, auth_config=merged_cfg)

    def invalidate_cached_credentials(
        self,
        profile: ResolvedCredentialProfile,
        *,
        ctx: ExecutionContext | None = None,
    ) -> bool:
        return self._get_provider().invalidate(self._effective_profile(profile), ctx=ctx) > 0

    @staticmethod
    def _inject_cookie(compiled: CompiledHttpRequest, cookie_val: str) -> None:
        existing = get_header_ci(compiled.headers, "Cookie")
        combined = f"{existing}; {cookie_val}" if existing else cookie_val
        set_header_ci(compiled.headers, "Cookie", combined)
        compiled.secret_header_names.add("Cookie")

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        from .tokens import resolve_oauth2_token_settings

        eff_profile = self._effective_profile(profile)
        cfg = resolve_oauth2_token_settings(eff_profile.auth_config or {})
        token_in = str(cfg.get("token_in") or "header").strip().lower()
        token_param = str(cfg.get("token_param") or "access_token").strip() or "access_token"
        token_header = validate_header_text("token_header", str(cfg.get("token_header") or "Authorization"))
        has_explicit_prefix = "token_prefix" in (eff_profile.auth_config or {}) and (eff_profile.auth_config or {})["token_prefix"] is not None
        token_prefix = str(cfg.get("token_prefix") or "")
        cookie_name = str(cfg.get("cookie_name") or "").strip()

        if not include_secrets:
            if token_in == "query":
                compiled.query_params = [
                    (k, v)
                    for k, v in compiled.query_params
                    if k.lower() != token_param.lower()
                ]
                compiled.query_params.append((token_param, REDACTED_VALUE))
                compiled.secret_query_names.add(token_param)
            elif token_in == "cookie":
                c_preview = f"{cookie_name}={REDACTED_VALUE}" if cookie_name else REDACTED_VALUE
                self._inject_cookie(compiled, c_preview)
            else:
                set_header_ci(compiled.headers, token_header, f"{token_prefix}{REDACTED_VALUE}")
                compiled.secret_header_names.add(token_header)
            return
        from .transport import GuardedHttpTransport

        active_transport = transport or GuardedHttpTransport()
        token = self._get_provider().acquire(eff_profile, active_transport, ctx=ctx)
        if token_in == "query":
            compiled.query_params = [
                (k, v)
                for k, v in compiled.query_params
                if k.lower() != token_param.lower()
            ]
            compiled.query_params.append((token_param, token.access_token))
            compiled.secret_query_names.add(token_param)
        elif token_in == "cookie":
            if cookie_name and "=" not in token.access_token:
                cookie_pair = f"{cookie_name}={token.access_token}"
            else:
                cookie_pair = token.access_token
            validate_header_text("Cookie", cookie_pair)
            self._inject_cookie(compiled, cookie_pair)
        else:
            validate_header_text("Access Token", token.access_token)
            if has_explicit_prefix:
                eff_prefix = token_prefix
            elif token_header.lower() == "authorization":
                eff_prefix = f"{token.token_type or 'Bearer'} "
            else:
                eff_prefix = token_prefix
            header_val = validate_header_text(token_header, f"{eff_prefix}{token.access_token}")
            set_header_ci(compiled.headers, token_header, header_val)
            compiled.secret_header_names.add(token_header)


class EndpointLoginSigner(OAuth2ClientCredentialsSigner):
    """Stateful username/password login-endpoint -> JSON/Header/Cookie session signer."""

    scheme = "endpoint_login"
    default_preset = "endpoint_login"


class GcpServiceAccountSigner(AuthSigner):
    """Stateful GCP Service Account RS256 JWT assertion -> OAuth2 Bearer token signer."""

    scheme = "gcp_service_account"

    def __init__(self, provider: TokenProvider | None = None) -> None:
        self._provider = provider

    def _get_provider(self) -> TokenProvider:
        if self._provider is None:
            from .tokens import JwtAssertionTokenProvider

            self._provider = JwtAssertionTokenProvider()
        return self._provider

    def invalidate_cached_credentials(
        self,
        profile: ResolvedCredentialProfile,
        *,
        ctx: ExecutionContext | None = None,
    ) -> bool:
        return self._get_provider().invalidate(profile, ctx=ctx) > 0

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        if not include_secrets:
            set_header_ci(compiled.headers, "Authorization", f"Bearer {REDACTED_VALUE}")
            compiled.secret_header_names.add("Authorization")
            return
        from .transport import GuardedHttpTransport

        active_transport = transport or GuardedHttpTransport()
        token = self._get_provider().acquire(profile, active_transport, ctx=ctx)
        validate_header_text("Access Token", token.access_token)
        set_header_ci(compiled.headers, "Authorization", validate_header_text("Authorization", f"Bearer {token.access_token}"))
        compiled.secret_header_names.add("Authorization")


class HmacTemplateSigner(AuthSigner):
    """Declarative configurable HMAC request signer for enterprise & SaaS API gateways."""

    scheme = "hmac_template"

    _ALGORITHMS = {
        "sha256": hashlib.sha256,
        "sha512": hashlib.sha512,
        "sha1": hashlib.sha1,
    }

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        nonce_fn: Callable[[], str] | None = None,
    ) -> None:
        self._clock = clock or time.time
        self._nonce_fn = nonce_fn or (lambda: uuid.uuid4().hex)

    def _format_timestamp(self, fmt: str, now_ts: float) -> str:
        clean = str(fmt or "unix").strip().lower()
        if clean == "unix_ms":
            return str(int(now_ts * 1000))
        if clean == "iso8601":
            return datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return str(int(now_ts))

    def apply(
        self,
        compiled: CompiledHttpRequest,
        profile: ResolvedCredentialProfile,
        *,
        include_secrets: bool,
        op: OperationSpec | None = None,
        transport: HttpTransport | None = None,
        ctx: ExecutionContext | None = None,
    ) -> None:
        cfg = profile.auth_config or {}
        sec = profile.auth_secrets or {}

        algorithm = str(cfg.get("algorithm") or "sha256").strip().lower()
        digest_fn = self._ALGORITHMS.get(algorithm)
        if digest_fn is None:
            raise ValueError(f"不支持的 HMAC 算法: {algorithm}（可选 sha256 / sha512 / sha1）")
        encoding = str(cfg.get("encoding") or "hex").strip().lower()
        if encoding not in {"hex", "base64"}:
            raise ValueError("HMAC encoding 仅支持 'hex' 或 'base64'")

        sig_header = validate_header_text(
            "signature_header", str(cfg.get("signature_header") or "X-Signature").strip()
        )
        sig_prefix = str(cfg.get("signature_prefix") or "")
        key_id_header = str(cfg.get("key_id_header") or "").strip()
        key_id = str(sec.get("key_id") or cfg.get("key_id") or "").strip()
        ts_header = str(cfg.get("timestamp_header") if "timestamp_header" in cfg else "X-Timestamp").strip()
        ts_format = str(cfg.get("timestamp_format") or "unix").strip().lower()
        nonce_header = str(cfg.get("nonce_header") or "").strip()
        template = str(
            cfg.get("string_to_sign")
            or "{method}\n{path}\n{timestamp}\n{nonce}\n{body_sha256}"
        )

        timestamp = self._format_timestamp(ts_format, float(self._clock()))
        nonce = str(self._nonce_fn())

        if key_id_header and key_id:
            set_header_ci(
                compiled.headers,
                validate_header_text("key_id_header", key_id_header),
                validate_header_text(key_id_header, key_id),
            )
        if ts_header:
            set_header_ci(compiled.headers, validate_header_text("timestamp_header", ts_header), timestamp)
        if nonce_header:
            set_header_ci(compiled.headers, validate_header_text("nonce_header", nonce_header), nonce)

        if not include_secrets:
            set_header_ci(compiled.headers, sig_header, f"{sig_prefix}{REDACTED_VALUE}")
            compiled.secret_header_names.add(sig_header)
            return

        secret_key = str(sec.get("secret_key") or sec.get("secret") or "").strip()
        if not secret_key:
            raise ValueError("hmac_template 鉴权缺少 secret_key")

        parsed = urlsplit(compiled.base_and_path)
        path_part = parsed.path or "/"
        raw_query_pairs = sorted((str(k), str(v)) for k, v in (compiled.query_params or []))
        query_part = "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in raw_query_pairs)
        body_bytes = compiled.body_bytes or b""
        body_text = body_bytes.decode("utf-8", errors="replace")
        body_sha256 = hashlib.sha256(body_bytes).hexdigest()

        string_to_sign = (
            template.replace("{method}", compiled.method.upper())
            .replace("{path}", path_part)
            .replace("{query}", query_part)
            .replace("{timestamp}", timestamp)
            .replace("{nonce}", nonce)
            .replace("{body}", body_text)
            .replace("{body_sha256}", body_sha256)
            .replace("{key_id}", key_id)
        )
        mac = hmac.new(secret_key.encode("utf-8"), string_to_sign.encode("utf-8"), digest_fn)
        sig_value = base64.b64encode(mac.digest()).decode("ascii") if encoding == "base64" else mac.hexdigest()
        set_header_ci(compiled.headers, sig_header, validate_header_text(sig_header, f"{sig_prefix}{sig_value}"))
        compiled.secret_header_names.add(sig_header)


class SignerRegistry:
    """Lookup table of named AuthSigner instances."""

    def __init__(self) -> None:
        self._signers: dict[str, AuthSigner] = {}

    def register(self, signer: AuthSigner) -> None:
        key = str(signer.scheme or "").strip().lower()
        if not key:
            raise ValueError("Signer scheme 不能为空")
        self._signers[key] = signer

    def get(self, scheme: str) -> AuthSigner | None:
        return self._signers.get(str(scheme or "").strip().lower())

    def require(self, scheme: str) -> AuthSigner:
        signer = self.get(scheme)
        if signer is None:
            raise KeyError(f"未注册的认证签名器: {scheme}")
        return signer


def default_signer_registry() -> SignerRegistry:
    reg = SignerRegistry()
    for signer in (
        NoAuthSigner(),
        BearerAuthSigner(),
        ApiKeyAuthSigner(),
        BasicAuthSigner(),
        CustomHeadersAuthSigner(),
        TencentImUserSigSigner(),
        TencentCloudTc3Signer(),
        AliyunAcs3Signer(),
        AwsSigV4Signer(),
        OAuth2ClientCredentialsSigner(),
        EndpointLoginSigner(),
        GcpServiceAccountSigner(),
        HmacTemplateSigner(),
    ):
        reg.register(signer)
    return reg
