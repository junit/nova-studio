"""Deployment network configuration and versioned, non-secret SQLite settings."""

from __future__ import annotations

import os
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path
import tomllib
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from core.network_rules import CAPABILITY_POLICY_KEY, WebsiteRules
from core.persistence import PROJECT_ROOT, SqliteAppSettingsStore
from core.runtime_context import AuthScope, runtime_auth_scope

DEPLOYMENT_KEY = "network.deployment.v1"
DEPLOYMENT_ISSUER = "nova-studio:deployment"
LEGACY_DEPLOYMENT_ISSUER = "tc-studio:deployment"
DEPLOYMENT_TENANT = "network"
ENV_FIELDS = {
    "extension_private_origins": "NOVA_STUDIO_EXTENSION_PRIVATE_ORIGINS",
    "web_private_origins": "NOVA_STUDIO_WEB_PRIVATE_ORIGINS",
    "allow_proxy_fake_ip": "NOVA_STUDIO_ALLOW_PROXY_FAKE_IP",
    "local_model_allowed_ports": "NOVA_STUDIO_LOCAL_MODEL_ALLOWED_PORTS",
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
    web_private_origins: tuple[str, ...] = ()
    allow_proxy_fake_ip: bool = False
    local_model_allowed_ports: str = ""

    @field_validator("local_model_allowed_ports", mode="before")
    @classmethod
    def validate_local_model_allowed_ports(cls, value):
        return normalize_local_model_allowed_ports(value)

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
            if variable in os.environ:
                value = os.environ[variable]
                if field == "allow_proxy_fake_ip":
                    effective[field] = _parse_env_bool(value)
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
        "web_private_origins",
        "allow_proxy_fake_ip",
        "local_model_allowed_ports",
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
