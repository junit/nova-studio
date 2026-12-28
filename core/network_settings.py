"""Deployment network configuration and versioned, non-secret SQLite settings."""

from __future__ import annotations

import ipaddress
import os
import re
from collections.abc import Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
import tomllib
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from core.network_rules import (
    CAPABILITY_POLICY_KEY,
    WebsiteRules,
    is_cloud_metadata_or_unusable,
)
from core.persistence import PROJECT_ROOT, SqliteAppSettingsStore
from core.runtime_context import AuthScope, runtime_auth_scope

DEPLOYMENT_KEY = "network.deployment.v1"
DEPLOYMENT_ISSUER = "nova-studio:deployment"
LEGACY_DEPLOYMENT_ISSUER = "tc-studio:deployment"
DEPLOYMENT_TENANT = "network"
ENV_FIELDS = {
    "extension_private_origins": "NOVA_STUDIO_EXTENSION_PRIVATE_ORIGINS",
    "extension_trusted_networks": "NOVA_STUDIO_EXTENSION_TRUSTED_NETWORKS",
    "web_private_origins": "NOVA_STUDIO_WEB_PRIVATE_ORIGINS",
    "allow_proxy_fake_ip": "NOVA_STUDIO_ALLOW_PROXY_FAKE_IP",
    "local_model_allowed_ports": "NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS",
    "private_model_hosts": "NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS",
    "extension_proxy_url": "NOVA_STUDIO_EXTENSION_PROXY_URL",
    "extension_ca_file": "NOVA_STUDIO_EXTENSION_CA_FILE",
    "extension_client_cert": "NOVA_STUDIO_EXTENSION_CLIENT_CERT",
    "extension_client_key": "NOVA_STUDIO_EXTENSION_CLIENT_KEY",
}


def normalize_local_model_allowed_ports(value: object) -> str:
    """规范化本地模型端口白名单：返回 ""、"*" 或升序去重的逗号分隔端口列表。"""
    err_msg = "本地模型端口白名单仅支持 1~65535 的逗号分隔端口，或填 * 放行全部非特权端口"
    if value is None:
        return ""
    if isinstance(value, str):
        raw_text = value.strip()
        if not raw_text:
            return ""
        tokens: list[object] = [item.strip() for item in raw_text.split(",") if item.strip()]
    elif isinstance(value, (list, tuple)):
        tokens = list(value)
    else:
        raise ValueError(err_msg)

    if not tokens:
        return ""

    if len(tokens) == 1 and isinstance(tokens[0], str) and tokens[0].strip().lower() in {"*", "all"}:
        return "*"

    ports: set[int] = set()
    for token in tokens:
        if isinstance(token, bool):
            raise ValueError(err_msg)
        if isinstance(token, int):
            port = token
        elif isinstance(token, str):
            text = token.strip()
            if not text:
                continue
            if text.lower() in {"*", "all"} or not text.isdigit():
                raise ValueError(err_msg)
            port = int(text, 10)
        else:
            raise ValueError(err_msg)
        if not (1 <= port <= 65535):
            raise ValueError(err_msg)
        ports.add(port)
        if len(ports) > 64:
            raise ValueError(err_msg)
    return ",".join(str(p) for p in sorted(ports))


_PRIVATE_MODEL_HOSTS_ENV_FALLBACKS: tuple[str, ...] = (
    "NOVA_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS",
    "TC_STUDIO_ALLOW_PRIVATE_MODEL_HOSTS",
    "ALLOW_PRIVATE_MODEL_HOSTS",
)
_PRIVATE_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def normalize_private_model_host(value: object) -> str:
    """Validate and canonicalize an exact private IP, CIDR, or DNS hostname."""
    if not isinstance(value, str):
        raise ValueError("内网模型与私有服务主机必须是字符串")
    host = value.strip().lower().rstrip(".")
    if (
        not host
        or len(host) > 253
        or any(ch.isspace() for ch in host)
        or "//" in host
        or any(ch in host for ch in ("*", "%", "@", "?", "#", "\\"))
    ):
        raise ValueError("内网私有主机请填写准确 IP、CIDR 或域名（不含协议、端口、路径或通配符）")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if "/" in host:
        try:
            net = ipaddress.ip_network(host, strict=False)
        except ValueError as exc:
            raise ValueError(f"无效的内网 CIDR 网段: {value}") from exc
        metadata_net = ipaddress.ip_network("169.254.0.0/16")
        if (
            net.is_loopback
            or net.is_link_local
            or net.is_multicast
            or net.is_unspecified
            or (isinstance(net, ipaddress.IPv4Network) and net.overlaps(metadata_net))
        ):
            raise ValueError("禁止将环回、链路本地、云元数据或保留网段加入内网私有主机列表")
        return str(net)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        unwrapped = getattr(ip, "ipv4_mapped", None) or ip
        if unwrapped.is_loopback:
            raise ValueError("环回地址请使用「本地模型端口白名单」")
        if unwrapped.is_link_local or is_cloud_metadata_or_unusable(unwrapped):
            raise ValueError("禁止将云元数据、链路本地或保留地址加入内网私有主机列表")
        return str(ip)
    if ":" in host:
        raise ValueError("内网私有主机不含端口，请仅填写 IP、CIDR 或域名")
    if host == "localhost" or host.endswith(".localhost"):
        raise ValueError("环回地址请使用「本地模型端口白名单」")
    labels = host.split(".")
    if any(not _PRIVATE_HOST_LABEL_RE.fullmatch(label) for label in labels):
        raise ValueError(f"无效的内网私有域名: {value}")
    return host


BLOCKED_TRUSTED_INFRA_PORTS: frozenset[int] = frozenset(
    {22, 25, 53, 2375, 2376, 3306, 5432, 5672, 6379, 9200, 11211, 27017}
)
_CLOUD_METADATA_SINGLE_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("168.63.129.16/32"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)


def normalize_trusted_network_entry(value: object) -> str:
    """Validate an intranet CIDR, private IP, ``*.domain`` suffix, or exact internal hostname."""
    if not isinstance(value, str):
        raise ValueError("可信内网网段或域名后缀必须是字符串")
    raw = value.strip().lower().rstrip(".")
    if (
        not raw
        or len(raw) > 253
        or any(ch.isspace() for ch in raw)
        or "//" in raw
        or any(ch in raw for ch in ("%", "@", "?", "#", "\\"))
    ):
        raise ValueError("可信内网规则仅支持私网 CIDR/IP、*.域名后缀 或准确内网域名（不含协议、端口或路径）")
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if "/" in raw:
        if "*" in raw:
            raise ValueError("CIDR 网段不能包含通配符")
        try:
            net = ipaddress.ip_network(raw, strict=False)
        except ValueError as exc:
            raise ValueError(f"无效的内网 CIDR 网段: {value}") from exc
        if (
            net.is_global
            or not net.is_private
            or net.is_loopback
            or net.is_link_local
            or net.is_multicast
            or net.is_unspecified
            or any(
                type(net) is type(meta) and net.overlaps(meta)
                for meta in _CLOUD_METADATA_SINGLE_NETS
            )
        ):
            raise ValueError("可信内网 CIDR 必须是私有网段，禁止公网、0.0.0.0/0、环回或云元数据网段")
        return str(net)
    if raw.startswith("*.") or raw.startswith("."):
        suffix = raw[2:] if raw.startswith("*.") else raw[1:]
        if not suffix or "*" in suffix or ":" in suffix or suffix == "localhost" or suffix.endswith(".localhost"):
            raise ValueError(f"无效的内网域名后缀: {value}")
        labels = suffix.split(".")
        if len(labels) < 2 or any(not _PRIVATE_HOST_LABEL_RE.fullmatch(label) for label in labels):
            raise ValueError("内网域名后缀至少包含两段有效域名，如 *.corp.internal 或 *.svc.cluster.local")
        return f"*.{suffix}"
    if "*" in raw:
        raise ValueError("通配符仅支持域名前缀 *.example.internal")
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        ip = None
    if ip is not None:
        unwrapped = getattr(ip, "ipv4_mapped", None) or ip
        if (
            unwrapped.is_global
            or not unwrapped.is_private
            or unwrapped.is_loopback
            or unwrapped.is_link_local
            or is_cloud_metadata_or_unusable(unwrapped)
        ):
            raise ValueError("可信内网 IP 必须是私有地址，禁止公网、环回或云元数据地址")
        return str(ip)
    if ":" in raw or raw == "localhost" or raw.endswith(".localhost"):
        raise ValueError("可信内网域名不含端口，且不允许 localhost（精确来源请用上方列表）")
    labels = raw.split(".")
    if len(labels) < 2 or any(not _PRIVATE_HOST_LABEL_RE.fullmatch(label) for label in labels):
        raise ValueError(f"无效的内网域名: {value}")
    return raw


def matches_trusted_network_host(host: str, entries: Sequence[str]) -> bool:
    """Return True if ``host`` matches a domain suffix, exact hostname, or private IP/CIDR entry."""
    clean = str(host or "").strip().lower().rstrip(".")
    if not clean or not entries:
        return False
    if clean.startswith("[") and clean.endswith("]"):
        clean = clean[1:-1]
    try:
        host_ip = ipaddress.ip_address(clean)
        host_ip = getattr(host_ip, "ipv4_mapped", None) or host_ip
    except ValueError:
        host_ip = None

    for raw in entries:
        entry = str(raw or "").strip().lower().rstrip(".")
        if not entry:
            continue
        if "/" in entry:
            if host_ip is not None:
                with suppress(ValueError):
                    net = ipaddress.ip_network(entry, strict=False)
                    if type(host_ip) is type(net.network_address) and host_ip in net:
                        return True
        elif entry.startswith("*."):
            suffix = entry[2:]
            if host_ip is None and (clean == suffix or clean.endswith("." + suffix)):
                return True
        else:
            try:
                entry_ip = ipaddress.ip_address(entry)
                entry_ip = getattr(entry_ip, "ipv4_mapped", None) or entry_ip
            except ValueError:
                entry_ip = None
            if entry_ip is not None:
                if host_ip is not None and host_ip == entry_ip:
                    return True
            elif host_ip is None and clean == entry:
                return True
    return False


def matches_trusted_network_address(
    host: str,
    address: ipaddress._BaseAddress,
    entries: Sequence[str],
) -> bool:
    """Return True if a non-metadata, non-loopback resolved IP is allowed by ``entries``."""
    if not entries:
        return False
    unwrapped = getattr(address, "ipv4_mapped", None) or address
    if (
        is_cloud_metadata_or_unusable(unwrapped)
        or unwrapped.is_loopback
        or unwrapped.is_link_local
        or unwrapped.is_multicast
        or unwrapped.is_unspecified
    ):
        return False
    if matches_trusted_network_host(host, entries):
        return True
    for raw in entries:
        entry = str(raw or "").strip().lower().rstrip(".")
        if not entry:
            continue
        if "/" in entry:
            with suppress(ValueError):
                net = ipaddress.ip_network(entry, strict=False)
                if type(unwrapped) is type(net.network_address) and unwrapped in net:
                    return True
        elif not entry.startswith("*."):
            with suppress(ValueError):
                entry_ip = ipaddress.ip_address(entry)
                entry_ip = getattr(entry_ip, "ipv4_mapped", None) or entry_ip
                if unwrapped == entry_ip:
                    return True
    return False


def _parse_private_model_hosts_env() -> tuple[str, list[str]] | None:
    for var_name in _PRIVATE_MODEL_HOSTS_ENV_FALLBACKS:
        if var_name in os.environ:
            raw = os.environ[var_name]
            tokens = [
                item.strip()
                for item in re.split(r"[\s,]+", str(raw or ""))
                if item.strip()
            ]
            return var_name, tokens
    return None


def _parse_env_bool(value: str) -> bool:
    cleaned = value.strip().lower()
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError("invalid boolean")
_network_context: ContextVar[tuple[AuthScope, str | None] | None] = ContextVar("network_context", default=None)


@contextmanager
def network_context(scope: AuthScope, path: str | None):
    token = _network_context.set((scope, path))
    try:
        yield
    finally:
        _network_context.reset(token)


def network_scope() -> AuthScope:
    value = _network_context.get()
    return value[0] if value else runtime_auth_scope.get()


def network_store(path: str | None = None) -> SqliteAppSettingsStore:
    context = _network_context.get()
    return SqliteAppSettingsStore(path if path is not None else context[1] if context else None)


class NetworkConfigurationError(ValueError):
    pass


class NetworkSettingsConflict(ValueError):
    pass


def approved_origin(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise ValueError("私网例外必须是准确 HTTP(S) 来源")
    from core.extensions.network import origin
    key = origin(value)
    parsed = urlsplit(value)
    if parsed.path not in {"", "/"} or parsed.query or "*" in key[1] or "%" in key[1]:
        raise ValueError("私网例外必须是准确来源，不填写路径、查询或通配符")
    host = f"[{key[1]}]" if ":" in key[1] else key[1]
    port = "" if key[2] == (443 if key[0] == "https" else 80) else f":{key[2]}"
    return f"{key[0]}://{host}{port}"


class PrivateOrigins(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    extension_private_origins: tuple[str, ...] = ()
    extension_trusted_networks: tuple[str, ...] = ()
    web_private_origins: tuple[str, ...] = ()
    allow_proxy_fake_ip: bool = False
    local_model_allowed_ports: str = ""
    private_model_hosts: tuple[str, ...] = ()

    @field_validator("local_model_allowed_ports", mode="before")
    @classmethod
    def validate_local_model_allowed_ports(cls, value):
        return normalize_local_model_allowed_ports(value)

    @field_validator("extension_trusted_networks", mode="before")
    @classmethod
    def validate_extension_trusted_networks(cls, value):
        if value is None:
            return ()
        if isinstance(value, str):
            raw_items: list[object] = [
                item.strip()
                for item in re.split(r"[\s,]+", value)
                if item.strip()
            ]
        elif isinstance(value, (list, tuple)):
            raw_items = list(value)
        else:
            raise ValueError("可信内网网段列表必须是数组或逗号/换行分隔字符串")
        if len(raw_items) > 64:
            raise ValueError("可信内网网段与域名后缀最多配置 64 项")
        normalized = tuple(normalize_trusted_network_entry(item) for item in raw_items)
        if len(set(normalized)) != len(normalized):
            raise ValueError("可信内网网段与域名后缀不能重复")
        return normalized

    @field_validator("private_model_hosts", mode="before")
    @classmethod
    def validate_private_model_hosts(cls, value):
        if value is None:
            return ()
        if isinstance(value, str):
            raw_items: list[object] = [
                item.strip()
                for item in re.split(r"[\s,]+", value)
                if item.strip()
            ]
        elif isinstance(value, (list, tuple)):
            raw_items = list(value)
        else:
            raise ValueError("内网私有主机列表必须是数组或逗号/换行分隔字符串")
        if len(raw_items) > 64:
            raise ValueError("内网私有主机最多配置 64 项")
        normalized = tuple(normalize_private_model_host(item) for item in raw_items)
        if len(set(normalized)) != len(normalized):
            raise ValueError("内网私有主机不能重复")
        return normalized

    @field_validator("extension_private_origins", "web_private_origins", mode="before")
    @classmethod
    def origins(cls, value, info: ValidationInfo):
        if not isinstance(value, (list, tuple)) or len(value) > 64:
            raise ValueError("每类私网例外最多 64 个准确来源")
        result = tuple(approved_origin(item) for item in value)
        if info.field_name == "web_private_origins":
            from core.agent.web_policy import canonical_domain
            for item in result:
                parsed = urlsplit(item)
                if parsed.scheme != "https" or (parsed.port or 443) != 443:
                    raise ValueError("网页例外仅接受 HTTPS / 443 来源")
                canonical_domain(parsed.hostname or "")
        if len(set(result)) != len(result):
            raise ValueError("准确来源不能重复")
        return result


class DeploymentFile(PrivateOrigins):
    extension_proxy_url: str = Field(default="", max_length=4096)
    extension_ca_file: str = Field(default="", max_length=4096)
    extension_client_cert: str = Field(default="", max_length=4096)
    extension_client_key: str = Field(default="", max_length=4096)


def deployment_file() -> dict:
    explicit = bool(os.environ.get("NOVA_STUDIO_NETWORK_CONFIG"))
    path = Path(os.environ.get("NOVA_STUDIO_NETWORK_CONFIG") or str(PROJECT_ROOT / "network.toml")).expanduser()
    try:
        with path.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise ValueError("oversized")
        data = tomllib.loads(raw.decode("utf-8"))
        if set(data) != {"network"} or not isinstance(data["network"], dict):
            raise ValueError("invalid section")
        model = DeploymentFile.model_validate(data["network"])
        return model.model_dump(mode="json", exclude_unset=True)
    except FileNotFoundError:
        if not explicit:
            return {}
        raise NetworkConfigurationError("指定的网络配置文件不存在") from None
    except (OSError, ValueError, UnicodeError):
        raise NetworkConfigurationError("网络配置文件无法读取或格式无效，请由部署管理员检查") from None


def deployment_network(store: SqliteAppSettingsStore | None = None) -> dict:
    store = store or network_store()
    file_values = deployment_file()
    row = store.get(DEPLOYMENT_KEY, issuer=DEPLOYMENT_ISSUER, tenant_id=DEPLOYMENT_TENANT)
    if row is None:
        legacy_row = store.get(DEPLOYMENT_KEY, issuer=LEGACY_DEPLOYMENT_ISSUER, tenant_id=DEPLOYMENT_TENANT)
        if legacy_row is not None:
            with suppress(Exception):
                legacy_val = PrivateOrigins.model_validate(legacy_row["value"]).model_dump(mode="json")
                store.set(
                    DEPLOYMENT_KEY,
                    legacy_val,
                    issuer=DEPLOYMENT_ISSUER,
                    tenant_id=DEPLOYMENT_TENANT,
                    updated_by=str(legacy_row.get("updated_by") or "migration"),
                    expected_version=0,
                )
            row = store.get(DEPLOYMENT_KEY, issuer=DEPLOYMENT_ISSUER, tenant_id=DEPLOYMENT_TENANT) or legacy_row
    try:
        saved = PrivateOrigins.model_validate(row["value"] if row else {}).model_dump(mode="json")
        effective, sources = {}, {}
        for field, variable in ENV_FIELDS.items():
            if field == "private_model_hosts":
                env_hosts = _parse_private_model_hosts_env()
                if env_hosts is not None:
                    effective[field] = env_hosts[1]
                    sources[field] = "environment"
                elif field in file_values:
                    effective[field], sources[field] = file_values[field], "file"
                else:
                    effective[field] = saved.get(field, ())
                    sources[field] = "database" if row and field in saved else "default"
                continue
            if variable in os.environ:
                value = os.environ[variable]
                if field == "allow_proxy_fake_ip":
                    effective[field] = _parse_env_bool(value)
                elif field == "extension_trusted_networks":
                    effective[field] = [item.strip() for item in re.split(r"[\s,]+", value) if item.strip()]
                elif field.endswith("origins"):
                    effective[field] = [item.strip() for item in value.split(",") if item.strip()]
                else:
                    effective[field] = value
                sources[field] = "environment"
            elif field in file_values:
                effective[field], sources[field] = file_values[field], "file"
            else:
                default_val: object = False if field == "allow_proxy_fake_ip" else ""
                effective[field] = saved.get(field, default_val)
                sources[field] = "database" if row and field in saved else "default"
        validated = DeploymentFile.model_validate(effective).model_dump(mode="json")
        if bool(validated["extension_client_cert"]) != bool(validated["extension_client_key"]):
            raise ValueError("incomplete certificate")
        proxy = validated["extension_proxy_url"]
        if proxy:
            parsed = urlsplit(proxy)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.fragment or parsed.query:
                raise ValueError("invalid proxy")
            _ = parsed.port
    except (ValueError, TypeError):
        raise NetworkConfigurationError("网络部署配置无效，已拒绝网络请求") from None
    return {"version": row["version"] if row else 0, "values": validated, "sources": sources}


def deployment_view(store: SqliteAppSettingsStore) -> dict:
    result = deployment_network(store)
    exposed_keys = (
        "extension_private_origins",
        "extension_trusted_networks",
        "web_private_origins",
        "allow_proxy_fake_ip",
        "local_model_allowed_ports",
        "private_model_hosts",
    )
    values = {key: result["values"][key] for key in exposed_keys}
    proxy = result["values"]["extension_proxy_url"]
    if proxy:
        parsed = urlsplit(proxy)
        host = f"[{parsed.hostname}]" if ":" in (parsed.hostname or "") else parsed.hostname
        proxy = urlunsplit((parsed.scheme, f"{host}:{parsed.port}" if parsed.port else host, "", "", ""))
    return {"version": result["version"], "values": values,
            "sources": {key: result["sources"][key] for key in exposed_keys}, "proxy": proxy}


def save_deployment_network(store: SqliteAppSettingsStore, policy: PrivateOrigins, *, expected_version: int, updated_by: str) -> dict:
    current = deployment_network(store)
    values = policy.model_dump(mode="json")
    for key, value in values.items():
        if current["sources"][key] in {"environment", "file"} and value != current["values"][key]:
            raise NetworkSettingsConflict("此字段已由部署环境或配置文件锁定，不能在页面覆盖")
    try:
        store.set(DEPLOYMENT_KEY, values, issuer=DEPLOYMENT_ISSUER, tenant_id=DEPLOYMENT_TENANT,
                  updated_by=updated_by, expected_version=expected_version)
    except ValueError:
        raise NetworkSettingsConflict("网络配置已被其他管理员修改，请核对最新配置") from None
    return deployment_view(store)


def extension_rules(scope: AuthScope | None = None, store: SqliteAppSettingsStore | None = None) -> WebsiteRules:
    from core.agent.capabilities import parse_capability_policy

    scope = scope or network_scope()
    store = store or network_store()
    row = store.get(CAPABILITY_POLICY_KEY, issuer=scope.issuer, tenant_id=scope.tenant_id)
    try:
        return parse_capability_policy(row["value"] if row else None)[3]
    except (ValueError, TypeError):
        raise NetworkConfigurationError("扩展网站访问策略无效，已拒绝网络请求") from None


def web_request_policy(path: str, scope: AuthScope):
    from core.agent.capabilities import parse_capability_policy
    from core.agent.web_policy import WebAccessError
    row = SqliteAppSettingsStore(path).get(CAPABILITY_POLICY_KEY, issuer=scope.issuer, tenant_id=scope.tenant_id)
    try:
        disabled, enabled, policy, _, _ = parse_capability_policy(row["value"] if row else None)
        if "web_fetch" not in enabled or "web_fetch" in disabled:
            raise ValueError("disabled")
        return policy
    except (ValueError, KeyError, TypeError):
        raise WebAccessError("网页访问规则已变更或停用，请按最新权限重试") from None


def web_origin_approved(path: str, url: str) -> bool:
    return approved_origin(urlunsplit((*urlsplit(url)[:2], "", "", ""))) in deployment_network(
        SqliteAppSettingsStore(path)
    )["values"]["web_private_origins"]


def proxy_fake_ip_allowed(path: Any = None) -> bool:
    store = path if (path is not None and hasattr(path, "get")) else network_store(
        getattr(path, "path", path) if path is not None else None
    )
    return bool(deployment_network(store)["values"].get("allow_proxy_fake_ip", False))


def configured_local_model_allowed_ports(path: str | None = None) -> str:
    """读取生效的本地模型端口白名单配置（env > file > sqlite > ""）。"""
    if "NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS" in os.environ:
        return normalize_local_model_allowed_ports(os.environ["NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS"])
    return str(deployment_network(network_store(path))["values"].get("local_model_allowed_ports", "") or "").strip()


def configured_private_model_hosts(path: str | None = None) -> tuple[str, ...]:
    """读取生效的内网私有模型/搜索/追踪主机列表（env > file > sqlite > ()）。"""
    env_hosts = _parse_private_model_hosts_env()
    if env_hosts is not None:
        return tuple(normalize_private_model_host(item) for item in env_hosts[1])
    raw = deployment_network(network_store(path))["values"].get("private_model_hosts", ())
    return tuple(str(item) for item in (raw or ()) if str(item).strip())
