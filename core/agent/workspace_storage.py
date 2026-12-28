"""Pluggable storage backends for Agent Workspace (local / db / S3-compatible).

Supports AWS S3, Aliyun OSS, Tencent COS, MinIO, Cloudflare R2 and any other
S3 SigV4 compatible object storage using only ``httpx2`` and Python stdlib
(zero extra SDK dependencies).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import posixpath
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx2

from core.blob_store import SharedBlobStore, is_db_blob_store_enabled


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _s3_signing_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def _encode_uri_path(path: str) -> str:
    return "/".join(quote(seg, safe="-_.~") for seg in path.split("/"))


def _canonical_query(params: dict[str, str] | None) -> str:
    if not params:
        return ""
    pairs = sorted((quote(str(k), safe="-_.~"), quote(str(v), safe="-_.~")) for k, v in params.items())
    return "&".join(f"{k}={v}" for k, v in pairs)


def sign_s3_v4_headers(
    *,
    method: str,
    url: str,
    access_key: str,
    secret_key: str,
    region: str = "us-east-1",
    payload: bytes = b"",
    extra_headers: dict[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """Compute AWS Signature Version 4 headers for an S3-compatible HTTP request."""
    ts = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = ts.strftime("%Y%m%d")

    parsed = urlsplit(url)
    host = parsed.netloc
    canonical_uri = _encode_uri_path(parsed.path or "/")
    params: dict[str, str] = {}
    if parsed.query:
        for part in parsed.query.split("&"):
            if not part:
                continue
            if "=" in part:
                k, v = part.split("=", 1)
                params[k] = v
            else:
                params[part] = ""
    canonical_qs = _canonical_query(params)
    payload_hash = _sha256_hex(payload)

    headers_to_sign: dict[str, str] = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    if extra_headers:
        for k, v in extra_headers.items():
            clean_k = str(k).strip().lower()
            if clean_k and clean_k not in {"authorization"}:
                headers_to_sign[clean_k] = " ".join(str(v).strip().split())

    sorted_keys = sorted(headers_to_sign.keys())
    canonical_headers = "".join(f"{k}:{headers_to_sign[k]}\n" for k in sorted_keys)
    signed_headers = ";".join(sorted_keys)
    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_qs,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            _sha256_hex(canonical_request.encode("utf-8")),
        ]
    )
    signing_key = _s3_signing_key(secret_key, date_stamp, region, "s3")
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out = {
        "Host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    if extra_headers:
        for k, v in extra_headers.items():
            clean_k = str(k).strip()
            if clean_k and clean_k.lower() not in {"host", "x-amz-content-sha256", "x-amz-date", "authorization"}:
                out[clean_k] = str(v).strip()
    return out


def build_s3_presigned_get_url(
    *,
    url: str,
    access_key: str,
    secret_key: str,
    region: str = "us-east-1",
    expires_seconds: int = 3600,
    now: datetime | None = None,
) -> str:
    """Build a SigV4 presigned GET URL for an S3-compatible object."""
    ts = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    amz_date = ts.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = ts.strftime("%Y%m%d")
    ttl = max(1, min(604800, int(expires_seconds or 3600)))

    parsed = urlsplit(url)
    host = parsed.netloc
    canonical_uri = _encode_uri_path(parsed.path or "/")
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    params = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{access_key}/{credential_scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(ttl),
        "X-Amz-SignedHeaders": "host",
    }
    canonical_qs = _canonical_query(params)
    canonical_request = "\n".join(
        [
            "GET",
            canonical_uri,
            canonical_qs,
            f"host:{host}\n",
            "host",
            "UNSIGNED-PAYLOAD",
        ]
    )
    string_to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            credential_scope,
            _sha256_hex(canonical_request.encode("utf-8")),
        ]
    )
    signing_key = _s3_signing_key(secret_key, date_stamp, region, "s3")
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    final_qs = f"{canonical_qs}&X-Amz-Signature={signature}"
    return f"{parsed.scheme}://{host}{canonical_uri}?{final_qs}"


def _parse_list_objects_v2_xml(xml_text: str) -> list[str]:
    keys: list[str] = []
    if not xml_text.strip():
        return keys
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return keys
    for elem in root.iter():
        tag = elem.tag.split("}", 1)[-1] if "}" in elem.tag else elem.tag
        if tag == "Key" and elem.text:
            keys.append(elem.text.strip())
    return keys


@dataclass(frozen=True)
class WorkspaceStorageConfig:
    backend: str = "local"  # local | db | s3
    s3_endpoint: str = ""
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_prefix: str = "nova-workspace"
    s3_path_style: bool = True

    def public_summary(self) -> dict[str, Any]:
        if self.backend == "s3":
            return {
                "backend": "s3",
                "is_cloud": True,
                "endpoint": self.s3_endpoint,
                "bucket": self.s3_bucket,
                "region": self.s3_region,
                "prefix": self.s3_prefix,
                "path_style": self.s3_path_style,
                "configured": bool(self.s3_bucket and self.s3_access_key and self.s3_secret_key),
            }
        if self.backend == "db":
            return {
                "backend": "db",
                "is_cloud": True,
                "configured": True,
            }
        return {
            "backend": "local",
            "is_cloud": False,
            "configured": True,
        }


def resolve_workspace_storage_config(db_path: str | None = None) -> WorkspaceStorageConfig:
    """Resolve effective workspace storage configuration from environment."""
    raw_backend = str(os.getenv("NOVA_STUDIO_WORKSPACE_STORAGE") or "").strip().lower()
    if raw_backend in {"s3", "oss", "cos", "minio", "r2"}:
        endpoint = str(os.getenv("NOVA_STUDIO_WORKSPACE_S3_ENDPOINT") or "").strip().rstrip("/")
        if endpoint:
            parsed = urlsplit(endpoint)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("NOVA_STUDIO_WORKSPACE_S3_ENDPOINT 必须是合法的 http/https 地址")
        bucket = str(os.getenv("NOVA_STUDIO_WORKSPACE_S3_BUCKET") or "").strip()
        region = str(os.getenv("NOVA_STUDIO_WORKSPACE_S3_REGION") or "us-east-1").strip() or "us-east-1"
        access_key = str(os.getenv("NOVA_STUDIO_WORKSPACE_S3_ACCESS_KEY") or "").strip()
        secret_key = str(os.getenv("NOVA_STUDIO_WORKSPACE_S3_SECRET_KEY") or "").strip()
        prefix = str(os.getenv("NOVA_STUDIO_WORKSPACE_S3_PREFIX") or "nova-workspace").strip().strip("/")
        raw_path_style = str(os.getenv("NOVA_STUDIO_WORKSPACE_S3_PATH_STYLE") or "").strip().lower()
        if raw_path_style in {"true", "1", "yes", "on"}:
            path_style = True
        elif raw_path_style in {"false", "0", "no", "off"}:
            path_style = False
        else:
            path_style = bool(endpoint)
        return WorkspaceStorageConfig(
            backend="s3",
            s3_endpoint=endpoint,
            s3_bucket=bucket,
            s3_region=region,
            s3_access_key=access_key,
            s3_secret_key=secret_key,
            s3_prefix=prefix or "nova-workspace",
            s3_path_style=path_style,
        )
    if raw_backend in {"db", "database", "shared"}:
        return WorkspaceStorageConfig(backend="db")
    if raw_backend in {"local", "disk"}:
        return WorkspaceStorageConfig(backend="local")
    if db_path and is_db_blob_store_enabled(db_path):
        return WorkspaceStorageConfig(backend="db")
    return WorkspaceStorageConfig(backend="local")


class WorkspaceStorageBackend:
    """Abstract interface for optional remote workspace object synchronization."""

    backend_name: str = "local"
    is_cloud: bool = False

    def object_key(self, scope_key: str, rel_path: str) -> str:
        clean_scope = scope_key.strip("/")
        clean_rel = posixpath.normpath(rel_path.replace("\\", "/")).lstrip("/")
        return f"{clean_scope}/{clean_rel}"

    def put_bytes(self, key: str, data: bytes, *, content_type: str = "", sha256: str = "") -> None:
        raise NotImplementedError

    def get_bytes(self, key: str) -> bytes | None:
        raise NotImplementedError

    def delete_object(self, key: str) -> None:
        raise NotImplementedError

    def list_keys(self, prefix: str) -> list[str]:
        return []

    def presign_get_url(self, key: str, *, expires_seconds: int = 3600) -> str | None:
        return None

    def public_summary(self) -> dict[str, Any]:
        return {"backend": self.backend_name, "is_cloud": self.is_cloud, "configured": True}


class LocalWorkspaceStorage(WorkspaceStorageBackend):
    backend_name = "local"
    is_cloud = False

    def put_bytes(self, key: str, data: bytes, *, content_type: str = "", sha256: str = "") -> None:
        return None

    def get_bytes(self, key: str) -> bytes | None:
        return None

    def delete_object(self, key: str) -> None:
        return None


class DbWorkspaceStorage(WorkspaceStorageBackend):
    """Cloud-shared workspace backend reusing PostgreSQL/SQLite ``SharedBlobStore``."""

    backend_name = "db"
    is_cloud = True

    def __init__(self, db_path: str | None = None) -> None:
        self._store = SharedBlobStore(db_path)

    def object_key(self, scope_key: str, rel_path: str) -> str:
        base = super().object_key(scope_key, rel_path)
        return f"workspace://{base}"

    def put_bytes(self, key: str, data: bytes, *, content_type: str = "", sha256: str = "") -> None:
        self._store.put_bytes(key, data, content_type=content_type, sha256=sha256)

    def get_bytes(self, key: str) -> bytes | None:
        row = self._store.get_bytes(key)
        if row is None:
            return None
        return row[0] if isinstance(row, tuple) else row

    def delete_object(self, key: str) -> None:
        self._store.delete_blob(key)


class S3WorkspaceStorage(WorkspaceStorageBackend):
    """S3 SigV4 compatible cloud backend (AWS S3 / Aliyun OSS / Tencent COS / MinIO / R2)."""

    backend_name = "s3"
    is_cloud = True

    def __init__(
        self,
        config: WorkspaceStorageConfig,
        *,
        http_client: httpx2.Client | None = None,
        timeout_seconds: float = 20.0,
    ) -> None:
        if not config.s3_bucket or not config.s3_access_key or not config.s3_secret_key:
            raise ValueError(
                "启用 S3 云工作区必须配置 NOVA_STUDIO_WORKSPACE_S3_BUCKET / ACCESS_KEY / SECRET_KEY"
            )
        self._cfg = config
        self._http_client = http_client
        self._timeout = float(timeout_seconds)

    def object_key(self, scope_key: str, rel_path: str) -> str:
        base = super().object_key(scope_key, rel_path)
        prefix = self._cfg.s3_prefix.strip("/")
        return f"{prefix}/{base}" if prefix else base

    def _build_base_url(self, key: str = "") -> str:
        clean_key = key.lstrip("/")
        endpoint = self._cfg.s3_endpoint.rstrip("/")
        bucket = self._cfg.s3_bucket
        if not endpoint:
            endpoint = f"https://s3.{self._cfg.s3_region}.amazonaws.com"
        parsed = urlsplit(endpoint)
        if self._cfg.s3_path_style:
            path = f"/{bucket}/{clean_key}" if clean_key else f"/{bucket}"
            return f"{parsed.scheme}://{parsed.netloc}{path}"
        vhost = f"{bucket}.{parsed.netloc}"
        path = f"/{clean_key}" if clean_key else "/"
        return f"{parsed.scheme}://{vhost}{path}"

    def _request(
        self,
        method: str,
        url: str,
        *,
        payload: bytes = b"",
        extra_headers: dict[str, str] | None = None,
    ) -> httpx2.Response:
        headers = sign_s3_v4_headers(
            method=method,
            url=url,
            access_key=self._cfg.s3_access_key,
            secret_key=self._cfg.s3_secret_key,
            region=self._cfg.s3_region,
            payload=payload,
            extra_headers=extra_headers,
        )
        if self._http_client is not None:
            return self._http_client.request(method, url, content=payload if payload else None, headers=headers)
        with httpx2.Client(timeout=self._timeout) as client:
            return client.request(method, url, content=payload if payload else None, headers=headers)

    def put_bytes(self, key: str, data: bytes, *, content_type: str = "", sha256: str = "") -> None:
        url = self._build_base_url(key)
        extra: dict[str, str] = {}
        if content_type:
            extra["Content-Type"] = content_type
        if sha256:
            extra["x-amz-meta-sha256"] = sha256.lower()
        resp = self._request("PUT", url, payload=data, extra_headers=extra)
        if resp.status_code not in {200, 201, 204}:
            raise RuntimeError(f"S3 上传失败 ({resp.status_code}): {resp.text[:300]}")

    def get_bytes(self, key: str) -> bytes | None:
        url = self._build_base_url(key)
        resp = self._request("GET", url)
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise RuntimeError(f"S3 读取失败 ({resp.status_code}): {resp.text[:300]}")
        return bytes(resp.content)

    def delete_object(self, key: str) -> None:
        url = self._build_base_url(key)
        resp = self._request("DELETE", url)
        if resp.status_code not in {200, 204, 404}:
            raise RuntimeError(f"S3 删除失败 ({resp.status_code}): {resp.text[:300]}")

    def list_keys(self, prefix: str) -> list[str]:
        qs = urlencode({"list-type": "2", "prefix": prefix.lstrip("/")})
        url = f"{self._build_base_url('')}?{qs}"
        resp = self._request("GET", url)
        if resp.status_code != 200:
            raise RuntimeError(f"S3 列举失败 ({resp.status_code}): {resp.text[:300]}")
        return _parse_list_objects_v2_xml(resp.text)

    def presign_get_url(self, key: str, *, expires_seconds: int = 3600) -> str | None:
        return build_s3_presigned_get_url(
            url=self._build_base_url(key),
            access_key=self._cfg.s3_access_key,
            secret_key=self._cfg.s3_secret_key,
            region=self._cfg.s3_region,
            expires_seconds=expires_seconds,
        )

    def public_summary(self) -> dict[str, Any]:
        return self._cfg.public_summary()


def build_workspace_storage(
    db_path: str | None = None,
    *,
    config: WorkspaceStorageConfig | None = None,
    http_client: httpx2.Client | None = None,
) -> WorkspaceStorageBackend:
    """Instantiate the configured workspace storage backend."""
    cfg = config or resolve_workspace_storage_config(db_path)
    if cfg.backend == "s3":
        return S3WorkspaceStorage(cfg, http_client=http_client)
    if cfg.backend == "db":
        return DbWorkspaceStorage(db_path)
    return LocalWorkspaceStorage()


__all__ = [
    "DbWorkspaceStorage",
    "LocalWorkspaceStorage",
    "S3WorkspaceStorage",
    "WorkspaceStorageBackend",
    "WorkspaceStorageConfig",
    "build_s3_presigned_get_url",
    "build_workspace_storage",
    "resolve_workspace_storage_config",
    "sign_s3_v4_headers",
]
