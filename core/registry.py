# -*- coding: utf-8 -*-
"""
API 注册中心与动态发现：整合官方 166 个 REST API 完整树型目录与自定义处理器
"""

from collections import OrderedDict
import importlib
import json
import os
import pkgutil
import threading
from typing import Dict, Iterable, List, Optional, Type

from apis.base import BaseApi, Field
from core.runtime_paths import runtime_catalog_dir
from core.service_registry import (
    SERVICE_DESCRIPTORS,
    default_version_for_service,
    get_service_descriptor,
    service_id_for_catalog_filename,
)


class DynamicApi(BaseApi):
    def __init__(self, data: dict):
        self.api_id = data.get("api_id", "")
        self.service_type = data.get("service_type", "im")
        self.protocol = data.get("protocol", "")
        self.style = data.get("style", "")
        self.http_method = data.get("http_method", "")
        self.path_template = data.get("path_template", "")
        self.param_locations = dict(data.get("param_locations") or {})
        self.request_content_type = data.get("request_content_type", "")
        self.request_body_mode = data.get("request_body_mode", "")
        self.request_body_schema_type = data.get("request_body_schema_type", "")
        self.request_body_sample = data.get("request_body_sample")
        self.request_body_item_schema = data.get("request_body_item_schema")
        self.request_body_additional_properties = data.get("request_body_additional_properties")
        self.request_body_variants = list(data.get("request_body_variants") or []) if isinstance(data.get("request_body_variants"), list) else None
        self.request_body_discriminator = dict(data.get("request_body_discriminator") or {}) if isinstance(data.get("request_body_discriminator"), dict) else None
        self.request_media_types = list(data.get("request_media_types") or [])
        self.response_media_types = list(data.get("response_media_types") or [])
        self.response_specs = list(data.get("response_specs") or [])
        self.security_requirements = list(data.get("security_requirements") or [])
        self.access_level = data.get("access_level")
        self.doc_id = data.get("doc_id", 0)
        self.name = data.get("name", "")
        self.category = data.get("category", "")
        self.subcategory = data.get("subcategory", "")
        self.path = data.get("path", [])
        self.service_name = data.get("service_name", "")
        self.command = data.get("command", "")
        self.full_command = data.get("full_command", "")
        self.action = data.get("action", data.get("command", ""))
        self.version = data.get("version") or default_version_for_service(self.service_type)
        self.endpoint = data.get("endpoint", "")
        self.doc_url = data.get("doc_url", "")
        self.description = data.get("description", "")
        self.risk_level = data.get("risk_level")
        self.is_destructive = data.get("is_destructive")
        self.rpc_profile = dict(data.get("rpc_profile") or {}) if isinstance(data.get("rpc_profile"), dict) else {}
        self.summary_fields = tuple(
            (str(pair[0]), str(pair[1]))
            for pair in (data.get("summary_fields") or [])
            if isinstance(pair, (list, tuple)) and len(pair) >= 2 and str(pair[0]).strip()
        )
        self.sample_payload = data.get("sample_payload", {})
        self.fields = [
            Field(
                name=f.get("name"),
                label=f.get("label", f.get("name")),
                type=f.get("type", "string"),
                required=f.get("required", True),
                default=f.get("default"),
                placeholder=f.get("placeholder", ""),
                help_text=f.get("help_text", ""),
                aliases=f.get("aliases", []),
                struct_name=f.get("struct_name"),
                sub_fields=f.get("sub_fields"),
                item_schema=f.get("item_schema"),
                enum=f.get("enum"),
                format=f.get("format", ""),
                location=f.get("location", ""),
                style=f.get("style", ""),
                explode=f.get("explode"),
                nullable=bool(f.get("nullable", False)),
                read_only=bool(f.get("read_only", False)),
                write_only=bool(f.get("write_only", False)),
                deprecated=bool(f.get("deprecated", False)),
                additional_properties=f.get("additional_properties"),
                constraints=f.get("constraints"),
                variants=f.get("variants"),
                discriminator=f.get("discriminator"),
            )
            for f in data.get("fields", [])
        ]


class ApiRegistry:
    def __init__(self):
        self._apis: Dict[str, BaseApi] = {}
        self._ordered_apis: List[BaseApi] = []
        self._discovered = False
        self._lock = threading.RLock()
        self._catalog_signature: tuple[tuple[str, int, int], ...] = ()
        self._openapi_cache: OrderedDict[
            tuple[str, str, str, str],
            tuple[tuple, dict[str, BaseApi], list[BaseApi], list[dict]],
        ] = OrderedDict()
        self._protocol_catalog_cache: OrderedDict[
            tuple[str, str, str, str],
            tuple[tuple, dict[str, BaseApi], list[BaseApi], list[dict]],
        ] = OrderedDict()
        self._cache_max_size = 256

    @staticmethod
    def _catalog_sources() -> dict[str, str]:
        """Return static catalogs plus runtime overrides by filename."""

        core_dir = os.path.dirname(__file__)
        sources: dict[str, str] = {}
        for filename in os.listdir(core_dir):
            if filename.endswith("_full_catalog.json"):
                sources[filename] = os.path.join(core_dir, filename)

        runtime_dir = runtime_catalog_dir()
        if runtime_dir.is_dir():
            for path in runtime_dir.glob("*_full_catalog.json"):
                sources[path.name] = str(path)
        return sources

    @classmethod
    def _read_catalog_signature(cls) -> tuple[tuple[str, int, int], ...]:
        signature: list[tuple[str, int, int]] = []
        for path in cls._catalog_sources().values():
            try:
                stat = os.stat(path)
            except OSError:
                continue
            signature.append((path, stat.st_mtime_ns, stat.st_size))
        return tuple(sorted(signature))

    @staticmethod
    def _load_catalog_data(filename: str, catalog_path: str) -> list[dict] | None:
        """Load one catalog and fall back to the package copy if needed."""

        def validate(data: object, source: str) -> list[dict]:
            if not isinstance(data, list):
                raise ValueError(f"{source} root must be a JSON array")
            if not data:
                raise ValueError(f"{source} must not be empty")
            if not all(isinstance(item, dict) for item in data):
                raise ValueError(f"{source} contains a non-object entry")
            return data

        try:
            with open(catalog_path, "r", encoding="utf-8") as stream:
                return validate(json.load(stream), catalog_path)
        except (OSError, ValueError) as exc:
            package_path = os.path.join(os.path.dirname(__file__), filename)
            if (
                os.path.abspath(catalog_path) != os.path.abspath(package_path)
                and os.path.exists(package_path)
            ):
                print(
                    f"[WARN] Failed to load runtime catalog {catalog_path}: {exc}; "
                    f"falling back to {package_path}"
                )
                with open(package_path, "r", encoding="utf-8") as stream:
                    return validate(json.load(stream), package_path)

            if os.path.abspath(catalog_path) != os.path.abspath(package_path):
                print(f"[WARN] Ignoring invalid runtime catalog {catalog_path}: {exc}")
                return None
            raise

    def _discover_if_changed(self) -> None:
        with self._lock:
            if not self._discovered:
                self._discover_unlocked()
                return
            current_signature = self._read_catalog_signature()
            if current_signature == self._catalog_signature:
                return

            shadow = ApiRegistry()
            shadow._discover_unlocked()
            self._apis = shadow._apis
            self._ordered_apis = shadow._ordered_apis
            self._catalog_signature = shadow._catalog_signature

    def discover(self):
        self._discover_if_changed()

    def _discover_unlocked(self):
        # 1. 发现已有的自定义 python 类
        apis_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "apis"))
        custom_apis_by_id: Dict[str, BaseApi] = {}
        custom_apis_by_name: Dict[str, BaseApi] = {}
        custom_apis_by_full_cmd: Dict[str, BaseApi] = {}

        for _, module_name, is_pkg in pkgutil.iter_modules([apis_dir]):
            if module_name == "base" or is_pkg:
                continue
            full_module_name = f"apis.{module_name}"
            try:
                mod = importlib.import_module(full_module_name)
                for attr_name in dir(mod):
                    attr = getattr(mod, attr_name)
                    if isinstance(attr, type) and issubclass(attr, BaseApi) and attr is not BaseApi:
                        instance = attr()
                        if instance.api_id:
                            custom_apis_by_id[instance.api_id] = instance
                            custom_apis_by_name[instance.name] = instance
                            if instance.service_name and instance.command:
                                custom_apis_by_full_cmd[f"v4/{instance.service_name}/{instance.command}"] = instance
            except Exception as e:
                print(f"[WARN] Failed to load module {full_module_name}: {e}")

        # 2. 动态扫描并读取所有云产品 API 目录 (任意 *_full_catalog.json 插件)
        sources = self._catalog_sources()
        preferred = [d.catalog_filename for d in SERVICE_DESCRIPTORS if d.catalog_filename]
        catalog_files = [
            (service_id_for_catalog_filename(filename), sources[filename])
            for filename in preferred
            if filename in sources
        ]
        catalog_files.extend(
            (service_id_for_catalog_filename(filename), sources[filename])
            for filename in sorted(sources)
            if filename not in preferred
        )

        ordered_list: List[BaseApi] = []
        used_custom_api_ids = set()

        for default_service_type, catalog_path in catalog_files:
            if not os.path.exists(catalog_path):
                continue
            filename = os.path.basename(catalog_path)
            catalog_data = self._load_catalog_data(filename, catalog_path)
            if catalog_data is None:
                continue

            for item in catalog_data:
                api_id = item.get("api_id")
                name = item.get("name")
                full_cmd = item.get("full_command") or item.get("command")
                doc_id = item.get("doc_id")

                # 确保标注 service_type
                if "service_type" not in item:
                    item["service_type"] = default_service_type

                # 兼容清洗：若 name 包含冗余的 (Action) 后缀，清洗为纯净名称
                raw_name = str(item.get("name") or "").strip()
                action_str = str(item.get("action") or item.get("command") or "").strip()
                if action_str and (raw_name.endswith(f"({action_str})") or raw_name.endswith(f"（{action_str}）")):
                    clean_name = raw_name[:-len(f"({action_str})")].strip()
                    item["name"] = clean_name

                # 严格匹配已有自定义实现（避免跨服务重名 command 碰撞）
                matched_candidate = (
                    custom_apis_by_id.get(api_id) or
                    custom_apis_by_full_cmd.get(full_cmd) or
                    custom_apis_by_name.get(name)
                )

                if matched_candidate and matched_candidate.api_id not in used_custom_api_ids:
                    matched_custom = matched_candidate
                    used_custom_api_ids.add(matched_custom.api_id)
                    # 同步官方标准目录层级、名称与文档链接
                    matched_custom.name = item.get("name", matched_custom.name)
                    matched_custom.category = item.get("category", matched_custom.category)
                    matched_custom.subcategory = item.get("subcategory", matched_custom.subcategory)
                    matched_custom.path = item.get("path", [])
                    matched_custom.doc_id = doc_id
                    matched_custom.doc_url = item.get("doc_url", matched_custom.doc_url)
                    matched_custom.service_type = item.get("service_type", default_service_type)
                    api_instance = matched_custom
                else:
                    api_instance = DynamicApi(item)

                # 全维度多键索引 (支持 Action、command、api_id、全路径及大小写不敏感检索)
                def _bind(key: Optional[str]):
                    if not key:
                        return
                    s = str(key).strip()
                    if not s:
                        return
                    self._apis[s] = api_instance
                    self._apis[s.lower()] = api_instance

                _bind(api_instance.api_id)
                _bind(api_id)
                _bind(api_instance.name)
                if raw_name:
                    _bind(raw_name)
                _bind(getattr(api_instance, "action", None))
                _bind(getattr(api_instance, "command", None))
                _bind(getattr(api_instance, "full_command", None))

                service_name = getattr(api_instance, "service_name", None)
                cmd = getattr(api_instance, "command", None)
                if service_name and cmd:
                    _bind(f"{service_name}/{cmd}")
                    _bind(f"v4/{service_name}/{cmd}")

                act = getattr(api_instance, "action", None) or cmd
                if act:
                    _bind(f"{default_service_type}_{act}")
                    _bind(f"{default_service_type.lower()}_{act.lower()}")

                if doc_id:
                    _bind(f"{default_service_type}_{doc_id}")
                    if default_service_type == "im":
                        _bind(f"tim_{doc_id}")

                ordered_list.append(api_instance)

        # 3. 注册其他未在 catalog 中的遗留类到 lookup map，但不污染官方目录树
        for inst in custom_apis_by_id.values():
            if inst.api_id not in self._apis:
                self._apis[inst.api_id] = inst
                self._apis[inst.api_id.lower()] = inst

        self._ordered_apis = ordered_list
        self._discovered = True
        self._catalog_signature = self._read_catalog_signature()

    def _openapi_overlay(self) -> tuple[dict[str, BaseApi], list[BaseApi], list[dict]]:
        """Load tenant-scoped OpenAPI endpoints & service definitions without cross-tenant leakage."""
        try:
            from core.openapi_store import OpenApiServiceStore
            from core.runtime_context import runtime_auth_scope

            scope = runtime_auth_scope.get()
            store = OpenApiServiceStore()
            stamp = store.scope_version_stamp(scope)
        except Exception:
            return {}, [], []

        try:
            from core.protocols.vault import UnifiedCredentialVault

            vault = UnifiedCredentialVault()
            vault_stamp: tuple = vault.service_env_version_stamp(scope)
        except Exception:
            vault = None
            vault_stamp = ()

        combined_stamp = (stamp, vault_stamp)
        cache_key = (stamp[0], stamp[1], stamp[2], getattr(scope, "subject", ""))
        with self._lock:
            cached = self._openapi_cache.get(cache_key)
            if cached is not None and cached[0] == combined_stamp:
                self._openapi_cache.move_to_end(cache_key)
                return cached[1], cached[2], cached[3]

        rows = store.list_services(scope, include_catalog=True)
        envs_by_service: dict[str, list[dict]] = {}
        if vault is not None:
            try:
                all_vault_envs = vault.list_service_environments(scope=scope, include_secrets=False)
                for env in all_vault_envs:
                    env_sid = str(env.get("service_id") or "").strip().lower()
                    if env_sid:
                        envs_by_service.setdefault(env_sid, []).append(env)
            except Exception:
                envs_by_service = {}
        lookup: dict[str, BaseApi] = {}
        ordered: list[BaseApi] = []
        service_defs: list[dict] = []

        def _bind_local(key: Optional[str], inst: BaseApi) -> None:
            if not key:
                return
            s = str(key).strip()
            if not s:
                return
            lookup[s] = inst
            lookup[s.lower()] = inst

        for svc in rows:
            sid = str(svc.get("service_id") or "").strip().lower()
            catalog = svc.get("catalog") or []
            if not sid:
                continue
            raw_vault_envs = envs_by_service.get(sid, [])
            if raw_vault_envs:
                env_summaries = [
                    {
                        "id": str(e.get("env_id") or "default"),
                        "name": str(e.get("name") or "默认环境"),
                        "tag": str(e.get("tag") or "PROD"),
                        "base_url": str(e.get("endpoint") or ""),
                        "auth_type": str(e.get("auth_scheme") or "none"),
                        "auth_config": e.get("auth_config") if isinstance(e.get("auth_config"), dict) else {},
                        "has_credentials": bool(e.get("has_credentials")),
                        "is_active": bool(e.get("is_active")),
                        "region": str(e.get("region") or ""),
                        "provider_profile_id": str(e.get("provider_profile_id") or ""),
                    }
                    for e in raw_vault_envs
                ]
                active_env = next((e for e in env_summaries if e["is_active"]), env_summaries[0])
                active_base_url = str(active_env["base_url"] or svc.get("base_url") or "").strip()
                active_env_id = active_env["id"]
                active_env_name = active_env["name"]
                active_env_tag = active_env["tag"]
            else:
                env_summaries = svc.get("environments") or []
                active_base_url = str(svc.get("base_url") or "").strip()
                active_env_id = svc.get("active_env_id") or "default"
                active_env_name = svc.get("active_env_name") or "默认环境"
                active_env_tag = svc.get("active_env_tag") or "PROD"
            service_defs.append(
                {
                    "id": sid,
                    "name": svc.get("name") or sid.upper(),
                    "short_name": svc.get("short_name") or sid.upper(),
                    "tag": sid.upper()[:10],
                    "description": svc.get("description") or f"OpenAPI 3.0 内部服务: {svc.get('name')}",
                    "protocol": "openapi",
                    "default_version": "",
                    "doc_url": svc.get("spec_url") or "",
                    "icon_name": "cloud",
                    "badge_color": "purple",
                    "api_count": len(catalog),
                    "base_url": active_base_url,
                    "business_group": svc.get("business_group") or "",
                    "tags": svc.get("tags") or [],
                    "active_env_id": active_env_id,
                    "active_env_name": active_env_name,
                    "active_env_tag": active_env_tag,
                    "environments": env_summaries,
                }
            )
            for item in catalog:
                if not isinstance(item, dict):
                    continue
                enriched = {
                    **item,
                    "service_type": sid,
                    "service_name": sid,
                    "protocol": "openapi",
                    "endpoint": active_base_url or item.get("endpoint", ""),
                }
                inst = DynamicApi(enriched)
                ordered.append(inst)
                _bind_local(inst.api_id, inst)
                _bind_local(inst.command, inst)
                _bind_local(inst.action, inst)
                _bind_local(inst.name, inst)
                if inst.command:
                    _bind_local(f"{sid}/{inst.command}", inst)
                    _bind_local(f"{sid}_{inst.command}", inst)

        with self._lock:
            self._openapi_cache[cache_key] = (combined_stamp, lookup, ordered, service_defs)
            self._openapi_cache.move_to_end(cache_key)
            while len(self._openapi_cache) > self._cache_max_size:
                self._openapi_cache.popitem(last=False)
        return lookup, ordered, service_defs

    def _protocol_catalog_overlay(self) -> tuple[dict[str, BaseApi], list[BaseApi], list[dict]]:
        """Load tenant-scoped imported protocol catalog services (e.g. Alibaba Cloud) without leakage."""
        try:
            from core.protocols.catalogs import ProtocolCatalogStore
            from core.runtime_context import runtime_auth_scope

            scope = runtime_auth_scope.get()
            store = ProtocolCatalogStore()
            stamp = store.scope_version_stamp(scope)
        except Exception:
            return {}, [], []

        try:
            from core.protocols.vault import UnifiedCredentialVault

            vault = UnifiedCredentialVault()
            vault_stamp: tuple = vault.service_env_version_stamp(scope)
        except Exception:
            vault = None
            vault_stamp = ()

        combined_stamp = (stamp, vault_stamp)
        cache_key = (stamp[0], stamp[1], stamp[2], getattr(scope, "subject", ""))
        with self._lock:
            cached = self._protocol_catalog_cache.get(cache_key)
            if cached is not None and cached[0] == combined_stamp:
                self._protocol_catalog_cache.move_to_end(cache_key)
                return cached[1], cached[2], cached[3]

        rows = store.list_services(scope, include_catalog=True)
        envs_by_service: dict[str, list[dict]] = {}
        if vault is not None:
            try:
                all_vault_envs = vault.list_service_environments(scope=scope, include_secrets=False)
                for env in all_vault_envs:
                    env_sid = str(env.get("service_id") or "").strip().lower()
                    if env_sid:
                        envs_by_service.setdefault(env_sid, []).append(env)
            except Exception:
                envs_by_service = {}
        lookup: dict[str, BaseApi] = {}
        ordered: list[BaseApi] = []
        service_defs: list[dict] = []

        def _bind_local(key: Optional[str], inst: BaseApi) -> None:
            if not key:
                return
            s = str(key).strip()
            if not s:
                return
            lookup[s] = inst
            lookup[s.lower()] = inst

        for svc in rows:
            sid = str(svc.get("service_id") or "").strip().lower()
            proto_id = str(svc.get("protocol_id") or "aliyun_acs3").strip().lower()
            provider = str(svc.get("provider") or "").strip().lower()
            catalog = svc.get("catalog") or []
            if not sid:
                continue
            env_summaries = [
                {
                    "id": str(e.get("env_id") or "default"),
                    "name": str(e.get("name") or "默认环境"),
                    "tag": str(e.get("tag") or "PROD"),
                    "base_url": str(e.get("endpoint") or ""),
                    "auth_type": str(e.get("auth_scheme") or "none"),
                    "auth_config": e.get("auth_config") if isinstance(e.get("auth_config"), dict) else {},
                    "has_credentials": bool(e.get("has_credentials")),
                    "is_active": bool(e.get("is_active")),
                }
                for e in envs_by_service.get(sid, [])
            ]
            active_env = next(
                (e for e in env_summaries if e["is_active"]),
                env_summaries[0] if env_summaries else None,
            )
            active_base_url = (
                str(active_env["base_url"]).strip()
                if active_env and active_env.get("base_url")
                else str(svc.get("endpoint") or "").strip()
            )
            badge_color = (
                "purple"
                if proto_id == "custom_http_rpc"
                else ("amber" if provider == "alibaba_cloud" else "blue")
            )
            icon_name = "globe" if proto_id == "custom_http_rpc" else "cloud"
            service_defs.append(
                {
                    "id": sid,
                    "name": svc.get("name") or sid.upper(),
                    "short_name": svc.get("short_name") or sid.upper(),
                    "tag": sid.upper()[:10],
                    "description": svc.get("description") or f"{svc.get('name')} ({proto_id})",
                    "protocol": proto_id,
                    "protocol_id": proto_id,
                    "provider": provider,
                    "default_version": svc.get("default_version") or "",
                    "doc_url": svc.get("doc_url") or "",
                    "icon_name": icon_name,
                    "badge_color": badge_color,
                    "api_count": len(catalog),
                    "business_group": str(svc.get("business_group") or ""),
                    "tags": svc.get("tags") if isinstance(svc.get("tags"), list) else [],
                    "summary_fields": svc.get("summary_fields") if isinstance(svc.get("summary_fields"), list) else [],
                    "base_url": active_base_url,
                    "active_env_id": active_env["id"] if active_env else "default",
                    "active_env_name": active_env["name"] if active_env else "默认环境",
                    "active_env_tag": active_env["tag"] if active_env else "PROD",
                    "environments": env_summaries,
                }
            )
            svc_summary_fields = (
                svc.get("summary_fields") if isinstance(svc.get("summary_fields"), list) else []
            )
            for item in catalog:
                if not isinstance(item, dict):
                    continue
                enriched = {
                    **item,
                    "service_type": sid,
                    "protocol": proto_id,
                    "endpoint": active_base_url or item.get("endpoint", ""),
                }
                if not enriched.get("summary_fields") and svc_summary_fields:
                    enriched["summary_fields"] = svc_summary_fields
                inst = DynamicApi(enriched)
                ordered.append(inst)
                _bind_local(inst.api_id, inst)
                _bind_local(inst.command, inst)
                _bind_local(inst.action, inst)
                _bind_local(inst.name, inst)
                if inst.command:
                    _bind_local(f"{sid}/{inst.command}", inst)
                    _bind_local(f"{sid}_{inst.command}", inst)

        with self._lock:
            self._protocol_catalog_cache[cache_key] = (combined_stamp, lookup, ordered, service_defs)
            self._protocol_catalog_cache.move_to_end(cache_key)
            while len(self._protocol_catalog_cache) > self._cache_max_size:
                self._protocol_catalog_cache.popitem(last=False)
        return lookup, ordered, service_defs

    def get_api(
        self,
        api_id: str,
        service_type: Optional[str] = None,
    ) -> Optional[BaseApi]:
        self.discover()
        if not api_id:
            return None
        clean = str(api_id).strip()
        with self._lock:
            apis = self._apis
        oa_lookup, oa_ordered, oa_services = self._openapi_overlay()
        oa_service_ids = {str(s["id"]).lower() for s in oa_services}
        cat_lookup, cat_ordered, cat_services = self._protocol_catalog_overlay()
        cat_service_ids = {str(s["id"]).lower() for s in cat_services}
        lower_clean = clean.lower()

        if service_type is not None:
            svc_norm = str(service_type).strip().lower()
            if not svc_norm:
                return None

            def _matches_svc(candidate: Optional[BaseApi]) -> bool:
                return (
                    candidate is not None
                    and str(getattr(candidate, "service_type", "") or "").strip().lower() == svc_norm
                )

            candidate_keys = [
                f"{svc_norm}_{clean}",
                f"{svc_norm}_{lower_clean}",
                f"{svc_norm}/{clean}",
                f"{svc_norm}/{lower_clean}",
                clean,
                lower_clean,
            ]
            if svc_norm in oa_service_ids:
                for ck in candidate_keys:
                    found = oa_lookup.get(ck)
                    if _matches_svc(found):
                        return found
                for api in oa_ordered:
                    if not _matches_svc(api):
                        continue
                    for attr in ("api_id", "command", "action", "full_command"):
                        val = str(getattr(api, attr, "") or "").strip().lower()
                        if val and val == lower_clean:
                            return api
                return None

            if svc_norm in cat_service_ids:
                for ck in candidate_keys:
                    found = cat_lookup.get(ck)
                    if _matches_svc(found):
                        return found
                for api in cat_ordered:
                    if not _matches_svc(api):
                        continue
                    for attr in ("api_id", "command", "action", "full_command"):
                        val = str(getattr(api, attr, "") or "").strip().lower()
                        if val and val == lower_clean:
                            return api
                return None

            for ck in candidate_keys:
                found = apis.get(ck)
                if _matches_svc(found):
                    return found
            for api in self.iter_apis(service_type=svc_norm):
                for attr in ("api_id", "command", "action", "full_command"):
                    val = str(getattr(api, attr, "") or "").strip().lower()
                    if val and val == lower_clean:
                        return api
            return None

        # Prefer explicit service-qualified OpenAPI or dynamic protocol catalog matches
        if any(
            lower_clean.startswith(f"{sid}_") or lower_clean.startswith(f"{sid}/")
            for sid in oa_service_ids
        ):
            found = oa_lookup.get(clean) or oa_lookup.get(lower_clean)
            if found:
                return found

        if any(
            lower_clean.startswith(f"{sid}_") or lower_clean.startswith(f"{sid}/")
            for sid in cat_service_ids
        ):
            found = cat_lookup.get(clean) or cat_lookup.get(lower_clean)
            if found:
                return found

        found = apis.get(clean) or apis.get(lower_clean)
        if found:
            return found
        if clean.startswith("v4/"):
            found = apis.get(clean[3:]) or apis.get(clean[3:].lower())
            if found:
                return found
        else:
            found = apis.get(f"v4/{clean}") or apis.get(f"v4/{clean}".lower())
            if found:
                return found
        return (
            oa_lookup.get(clean)
            or oa_lookup.get(lower_clean)
            or cat_lookup.get(clean)
            or cat_lookup.get(lower_clean)
        )

    def iter_apis(self, service_type: Optional[str] = None) -> List[BaseApi]:
        """Return ordered API instances for built-in services plus caller tenant's dynamic services."""
        self.discover()
        with self._lock:
            ordered = list(self._ordered_apis)
        _, oa_ordered, _ = self._openapi_overlay()
        _, cat_ordered, _ = self._protocol_catalog_overlay()
        combined = ordered + oa_ordered + cat_ordered
        if service_type:
            target = str(service_type).strip().lower()
            return [
                api
                for api in combined
                if (getattr(api, "service_type", "im") or "im").lower() == target
            ]
        return combined

    def list_apis(self, service_type: Optional[str] = None) -> List[dict]:
        return [api.to_metadata() for api in self.iter_apis(service_type=service_type)]

    def list_services(self) -> List[dict]:
        """统计并返回已注册的腾讯云产品服务列表（含 IM、云直播、OpenAPI、阿里云及任意未来扩展服务）"""
        self.discover()
        with self._lock:
            ordered = list(self._ordered_apis)
        service_counts = {}
        for api in ordered:
            st = getattr(api, "service_type", "im") or "im"
            service_counts[st] = service_counts.get(st, 0) + 1

        service_defs = []
        seen_services: set[str] = set()
        for desc in SERVICE_DESCRIPTORS:
            if desc.id in service_counts:
                seen_services.add(desc.id)
                service_defs.append(desc.to_service_dict(api_count=service_counts[desc.id]))

        for st, count in service_counts.items():
            if st not in seen_services:
                service_defs.append(get_service_descriptor(st).to_service_dict(api_count=count))

        _, _, oa_services = self._openapi_overlay()
        service_defs.extend(dict(s) for s in oa_services)
        _, _, cat_services = self._protocol_catalog_overlay()
        service_defs.extend(dict(s) for s in cat_services)

        from core.protocols.registry import protocol_registry

        _legacy_to_proto_id = {
            "rest": "tc_im_v4",
            "api3": "tc_api3",
            "openapi": "openapi_http",
        }
        vault_envs_by_sid: dict[str, list[dict]] = {}
        vault_ui_meta: dict[str, dict] = {}
        try:
            from core.protocols.vault import UnifiedCredentialVault
            from core.runtime_context import runtime_auth_scope

            _scope = runtime_auth_scope.get()
            _vault = UnifiedCredentialVault()
            _vault.ensure_legacy_migrated(_scope)
            for _ev in _vault.list_service_environments(scope=_scope, include_secrets=False):
                _esid = str(_ev.get("service_id") or "").strip().lower()
                if _esid:
                    vault_envs_by_sid.setdefault(_esid, []).append(_ev)
            vault_ui_meta = _vault.list_service_ui_metadata(scope=_scope)
        except Exception:
            pass

        for svc in service_defs:
            sid = str(svc.get("id") or "").strip().lower()
            raw_proto = str(svc.get("protocol") or "api3").strip().lower()
            proto_id = _legacy_to_proto_id.get(raw_proto, raw_proto)
            driver = protocol_registry.get(proto_id)
            is_builtin = raw_proto in {"rest", "api3"}
            svc["protocol_id"] = proto_id
            svc["is_builtin"] = is_builtin
            svc["capabilities"] = driver.capabilities.to_dict() if driver is not None else {}
            svc["supports_sync"] = proto_id == "openapi_http" and bool(svc.get("doc_url"))
            svc["supports_custom_endpoints"] = proto_id == "custom_http_rpc"
            svc["supports_risk_override"] = proto_id in {"openapi_http", "custom_http_rpc", "aliyun_acs3"}

            meta_override = vault_ui_meta.get(sid)
            if meta_override:
                if not svc.get("business_group"):
                    svc["business_group"] = meta_override.get("business_group") or ""
                if not svc.get("tags"):
                    svc["tags"] = meta_override.get("tags") or []
                if not svc.get("summary_fields"):
                    svc["summary_fields"] = meta_override.get("summary_fields") or []
            else:
                svc.setdefault("business_group", "")
                svc.setdefault("tags", [])
                svc.setdefault("summary_fields", [])

            if is_builtin:
                raw_vault_envs = vault_envs_by_sid.get(sid, [])
                if raw_vault_envs:
                    env_summaries = [
                        {
                            "id": str(e.get("env_id") or "default"),
                            "name": str(e.get("name") or "默认环境"),
                            "tag": str(e.get("tag") or "PROD"),
                            "base_url": str(e.get("endpoint") or ""),
                            "auth_type": str(e.get("auth_scheme") or "none"),
                            "auth_config": e.get("auth_config") if isinstance(e.get("auth_config"), dict) else {},
                            "has_credentials": bool(e.get("has_credentials")),
                            "is_active": bool(e.get("is_active")),
                            "region": str(e.get("region") or ""),
                            "provider_profile_id": str(e.get("provider_profile_id") or ""),
                        }
                        for e in raw_vault_envs
                    ]
                    active_env = next((e for e in env_summaries if e["is_active"]), env_summaries[0])
                    svc["environments"] = env_summaries
                    svc["active_env_id"] = active_env["id"]
                    svc["active_env_name"] = active_env["name"]
                    svc["active_env_tag"] = active_env["tag"]
                    svc["base_url"] = active_env["base_url"] or svc.get("base_url") or ""
                else:
                    try:
                        from core.config import load_config

                        _cfg = load_config()
                        svc["active_env_id"] = str(_cfg.get("active_env_id") or _cfg.get("id") or "default")
                        svc["active_env_name"] = str(_cfg.get("name") or "默认环境")
                        svc["active_env_tag"] = str(_cfg.get("tag") or "DEV")
                        svc["base_url"] = (
                            str(_cfg.get("domain") or "console.tim.qq.com")
                            if sid == "im"
                            else str(_cfg.get(f"tc_{sid}_endpoint") or _cfg.get("tc_endpoint") or "")
                        )
                    except Exception:
                        pass

        return service_defs

    def get_services_summary(self, allowed_services: Optional[Iterable[str]] = None) -> dict:
        """获取当前注册表中所有业务与接口的动态统计摘要 (SSoT 单点真实源，防止提示词与UI硬编码)"""
        self.discover()
        all_services = self.list_services()
        if allowed_services is not None:
            allowed_set = {
                str(svc).strip().lower()
                for svc in allowed_services
                if str(svc).strip()
            }
            services = [
                s for s in all_services if str(s.get("id") or "").strip().lower() in allowed_set
            ]
            total_apis = sum(int(s.get("api_count", 0) or 0) for s in services)
        else:
            services = all_services
            _, oa_ordered, _ = self._openapi_overlay()
            _, cat_ordered, _ = self._protocol_catalog_overlay()
            total_apis = len(self._ordered_apis) + len(oa_ordered) + len(cat_ordered)

        parts = [f"{s.get('name', s.get('id'))} ({s.get('api_count', 0)} 项)" for s in services]
        service_names = [s.get("name", s.get("id")) for s in services]

        breakdown_text = "、".join(parts) if parts else f"共 {total_apis} 项"
        if allowed_services is not None and len(services) == 1:
            svc = services[0]
            svc_id = str(svc.get("id") or "")
            svc_name = str(svc.get("name") or svc_id)
            prompt_text = f"{svc_name}（service_id=`{svc_id}`，共 {total_apis} 项接口）"
        else:
            prompt_text = (
                f"腾讯云与内部多业务全量接口（动态聚合 {len(services)} 大服务体系、共计 {total_apis} 项接口，"
                f"当前已加载 {breakdown_text}，支持即插即用任意扩展更多业务）"
            )

        return {
            "services": services,
            "total_apis": total_apis,
            "services_count": len(services),
            "service_names": service_names,
            "breakdown_text": breakdown_text,
            "prompt_text": prompt_text,
        }

    def reload(self):
        shadow = ApiRegistry()
        shadow._discover_unlocked()
        with self._lock:
            self._apis = shadow._apis
            self._ordered_apis = shadow._ordered_apis
            self._discovered = True
            self._catalog_signature = shadow._catalog_signature
            self._openapi_cache.clear()
            self._protocol_catalog_cache.clear()


registry = ApiRegistry()
