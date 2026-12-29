"""Fixed host RPC tools; extension packages cannot inject new Python objects."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import os
import re
import uuid
from typing import Any

import anyio
from core.agent.tool_base import BaseTool as Tool

from core.runtime_context import (
    is_untrusted_web_tainted,
    runtime_agent_invocation,
    runtime_auth_scope,
    runtime_capability_cancelled,
    runtime_handle_registry,
    runtime_is_operator,
    runtime_root_bot_id,
)
from core.agent.handle_registry import HandleResolutionError
from core.agent.permission_policy import is_approval_granted
from core.agent.tools import _get_tool_dep, _register_tool_deps
from .mcp_runtime import definition_digest
from .oauth import AuthorizationRequired
from .service import ExtensionService
from .store import ExtensionConflict, ExtensionNotFound, ExtensionPermissionError, encode


def _token_matches(token: str, text: str) -> bool:
    """Match short ASCII tokens on non-alphanumeric boundaries so 'ack' doesn't hit 'package'."""
    if not token or not text:
        return False
    if len(token) <= 4 and token.isascii() and token.isalnum():
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", text))
    return token in text


def summarize_mcp_tool_groups(
    tools: Sequence[Mapping[str, Any]],
    *,
    max_groups: int | None = 32,
) -> list[dict[str, Any]]:
    """Summarize MCP tools by prefix group ('group__tool' or 'group_tool'), sorted by count desc."""
    counts: Counter[str] = Counter()
    for item in tools or ():
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        if "__" in name:
            group = name.split("__", 1)[0]
        elif "_" in name:
            group = name.split("_", 1)[0]
        else:
            group = "other"
        counts[group or "other"] += 1
    ranked = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    if max_groups is not None and max_groups > 0:
        ranked = ranked[:max_groups]
    return [{"group": group, "count": count} for group, count in ranked]


@dataclass
class BoundAssetRun:
    context: Any
    asset_kind = ""

    def __post_init__(self):
        self.scope = runtime_auth_scope.get()
        self.service = ExtensionService.for_manager(self.context.manager)
        self.assets = {item["id"]: item for item in self.service.store.list_bindings(self.scope, self.context.bot_id) if item["kind"] == self.asset_kind}
        if self.asset_kind in {"mcp", "skill_package"}:
            for template in self.service.store.list_bot_templates(self.scope, self.context.bot_id):
                if template["kind"] != self.asset_kind:
                    continue
                if self.asset_kind == "mcp":
                    if not any(item["kind"] == "mcp" and item["config"].get("template_id") == template["id"] for item in self.assets.values()):
                        self.assets.setdefault(template["id"], template)
                else:
                    try:
                        install = self.service.store.get_install(self.scope, template["id"])
                    except ExtensionNotFound:
                        continue
                    if install.get("enabled"):
                        self.assets.setdefault(template["id"], template)
        self.skill_packages = {}
        for asset_id, asset in self.assets.items():
            if asset["kind"] == "skill_package":
                try:
                    self.skill_packages[asset_id] = self.service.store.get_install(self.scope, asset_id)
                except ExtensionNotFound:
                    continue
        self.activated: set[str] = set()
        self.pin = None
        if self.skill_packages:
            from .package_pins import PackageRunPin
            self.pin = PackageRunPin(self.service.store, self.scope, self.skill_packages)
        self.template_origins: dict[str, str] = {}
        invocation = runtime_agent_invocation.get()
        root_bot_id = runtime_root_bot_id.get()
        self.input_context = {"run_id": invocation[0], "bot_id": root_bot_id or invocation[1]} if invocation else None


    def check(self, asset_id: str | None = None, *, required_capability: str | None = None):
        from core.agent.capabilities import load_capability_snapshot
        if runtime_auth_scope.get() != self.scope:
            raise ExtensionPermissionError("扩展运行身份不匹配")
        snapshot = load_capability_snapshot(self.context.manager)
        if required_capability and not snapshot.enabled(required_capability, self.context.kind):
            raise ExtensionPermissionError(f"{required_capability} 能力已停用")
        if self.pin:
            self.pin.check()
        if asset_id:
            if asset_id in self.template_origins:
                self.check(self.template_origins[asset_id])
            if asset_id not in self.assets:
                raise ExtensionPermissionError("此扩展没有关联本次智能体任务")
            current_bindings = {item["id"] for item in self.service.store.list_bindings(self.scope, self.context.bot_id)}
            current_bindings.update(item["id"] for item in self.service.store.list_bot_templates(self.scope, self.context.bot_id))
            current = self.service.store.get_asset(self.scope, asset_id)
            if asset_id not in current_bindings or not current["enabled"]:
                raise ExtensionPermissionError("此扩展已经停用或取消关联")
            if current["kind"] == "mcp" and current["version"] != self.assets[asset_id]["version"]:
                raise ExtensionConflict("MCP 配置已变更，请启动新任务")
            capability = "skill_packages" if current["kind"] == "skill_package" else "mcp"
            if not snapshot.enabled(capability, self.context.kind):
                raise ExtensionPermissionError(f"{capability} 能力已停用")
            if current["kind"] == "mcp":
                self.service.mcp.asset(self.scope, asset_id)
            elif current["kind"] == "skill_package" and not self.service.store.get_install(self.scope, asset_id)["enabled"]:
                raise ExtensionPermissionError("此技能安装已停用")


    def directory(self, kind: str | None = None):
        from .script_runtime import runtime_catalog
        kind = kind or self.asset_kind
        if kind != self.asset_kind:
            raise ValueError("扩展目录类型无效")
        self.check(required_capability="skill_packages" if kind == "skill_package" else "mcp" if kind == "mcp" else None)
        runtime = runtime_catalog()
        supported = {suffix for profile in runtime["profiles"] for suffix in profile["suffixes"]}
        current_bindings = {
            item["id"]: item for item in self.service.store.list_bindings(self.scope, self.context.bot_id)
        }
        if kind in {"mcp", "skill_package"}:
            for item in self.service.store.list_bot_templates(self.scope, self.context.bot_id):
                if item["kind"] == kind:
                    current_bindings.setdefault(item["id"], item)
        values = []
        for asset_id, asset in self.assets.items():
            if asset_id in self.template_origins.values():
                continue
            if kind is not None and asset["kind"] != kind:
                continue
            current_asset = current_bindings.get(asset_id)
            if not current_asset or not current_asset["enabled"]:
                continue
            if asset["kind"] == "mcp":
                try:
                    self.check(asset_id)
                except (ExtensionNotFound, ExtensionPermissionError, ExtensionConflict):
                    continue
            item = {"id": asset_id, "kind": asset["kind"], "name": current_asset["name"], "enabled": current_asset["enabled"]}
            if asset["kind"] == "skill_package":
                install = self.skill_packages.get(asset_id)
                if not install or not install["enabled"]:
                    continue
                try:
                    current_install = self.service.store.get_install(self.scope, asset_id)
                except ExtensionNotFound:
                    continue
                if not current_install["enabled"]:
                    continue
                # Authorization follows the live install; metadata stays on
                # this run's leased version, even after a newer installation.
                requirements = install["manifest"]["runtime"]
                external = requirements.get("external_script_types", requirements.get("unsupported_script_types", []))
                item.update(description=install["manifest"]["description"], version_id=install["version_id"], runtime={
                    **requirements, "unsupported_script_types": [suffix for suffix in external if suffix not in supported],
                    "container_profiles": runtime["profiles"], "container_consent_required": True,
                }, files=sorted(install["manifest"].get("files", {})))
            else:
                item["description"] = asset["config"].get("description", "")
                item["visibility"] = asset["visibility"]
                if asset["visibility"] == "personal":
                    from .bot_tool_scopes import permitted_tools
                    snapshot = self.service.store.get_catalog(self.scope, asset_id)
                    item["catalog_stale"] = snapshot["stale"]
                    if not snapshot["stale"] and snapshot["catalog"]:
                        cat = snapshot["catalog"]
                        from .bot_tool_scopes import permitted_tools
                        permitted = permitted_tools(self.service.store, self.scope, self.context.bot_id, asset_id, snapshot)
                        item["tool_count"] = len(permitted)
                        if len(permitted) > 12:
                            item["tool_groups"] = summarize_mcp_tool_groups(permitted)
                        item["resource_count"] = len(cat.get("resources", [])) + len(cat.get("resource_templates", []))
                        item["prompt_count"] = len(cat.get("prompts", []))
                else:
                    item["catalog_stale"] = True
            values.append(item)
        key = "skill_packages" if kind == "skill_package" else "mcp_connections" if kind == "mcp" else "extensions"
        return {key: values, "instructions": "技能包需 activate 后按需读取文件；MCP 远端声明不授予本地工具权限。"}


    def close(self):
        if self.pin:
            self.pin.close()


class SkillPackageRun(BoundAssetRun):
    asset_kind = "skill_package"

    def select_version(self, asset_id: str, version_id: str):
        """Keep explicit/replayed skill selection pinned for every later tool call."""
        self.check(asset_id)
        install = self.skill_packages.get(asset_id)
        if not install:
            raise ExtensionPermissionError("本次任务没有可用的技能安装")
        if install["version_id"] == version_id:
            return
        version = next((item for item in self.service.store.list_versions(self.scope, asset_id)
                        if item["id"] == version_id), None)
        if version is None:
            raise ExtensionConflict("任务固定的技能版本已归档")
        from .package_pins import PackageRunPin

        installs = {**self.skill_packages, asset_id: {**version, "version_id": version_id, "enabled": True}}
        pin = PackageRunPin(self.service.store, self.scope, installs)
        previous = self.pin
        self.skill_packages, self.pin = installs, pin
        self.activated.discard(asset_id)
        if previous:
            previous.close()

    def _resolve_skill_asset_id(self, identifier: str) -> str | None:
        raw = str(identifier or "").strip()
        if not raw:
            return None
        if raw in self.assets and self.assets[raw]["kind"] == "skill_package":
            return raw
        lowered = raw.lower()
        matches = [
            asset_id
            for asset_id, asset in self.assets.items()
            if asset["kind"] == "skill_package" and str(asset.get("name") or "").strip().lower() == lowered
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def read_uri(self, uri: str) -> dict:
        """Read a pinned bound skill package file via ``skill://<name_or_id>[/<rel_path>]``."""
        raw = str(uri or "").strip()
        if not raw.startswith("skill://"):
            raise ValueError("技能 URI 必须以 skill:// 开头")
        rest = raw[len("skill://"):].lstrip("/")
        if not rest:
            raise ValueError("技能 URI 缺少技能包标识")
        parts = rest.split("/", 1)
        pkg_ref = parts[0]
        rel_path = parts[1].strip() if len(parts) > 1 and parts[1].strip() else "SKILL.md"
        if rel_path.startswith("/") or ".." in rel_path.split("/") or "\\" in rel_path or "\x00" in rel_path:
            raise ExtensionPermissionError("技能文件路径非法")
        asset_id = self._resolve_skill_asset_id(pkg_ref)
        if not asset_id:
            raise ExtensionPermissionError(f"未绑定或无法唯一匹配技能包: {pkg_ref}")
        if asset_id not in self.activated:
            self.use("activate", asset_id, None, None)
        return self.use("read", asset_id, rel_path, None)

    def _stage_to_workspace(self, extension_id: str, install: dict) -> dict:
        """Copy pinned skill package files into session scratch ``.skills/<slug>/<digest12>/``."""
        files_session = getattr(self.context, "files", None)
        work_dir = getattr(files_session, "work_dir", None) if files_session is not None else None
        if not isinstance(work_dir, str) or not work_dir or not os.path.isdir(work_dir):
            return {"staged": False, "reason": "no_workspace"}
        manifest_files = install["manifest"].get("files") or {}
        if not manifest_files:
            return {"staged": False, "reason": "empty_package"}
        max_files = 200
        max_bytes = 16 * 1024 * 1024
        skip_parts = {".venv", "node_modules", ".git", "__pycache__"}
        rel_paths = sorted(str(p) for p in manifest_files.keys())
        filtered: list[str] = []
        for rel in rel_paths:
            norm = rel.replace("\\", "/")
            if not norm or norm.startswith("/") or ".." in norm.split("/") or "\x00" in norm:
                raise ExtensionPermissionError(f"技能包内含非法路径: {rel}")
            if any(part in skip_parts for part in norm.split("/")):
                continue
            filtered.append(norm)
        if len(filtered) > max_files:
            raise ValueError(f"技能包文件数超过沙箱暂存上限 ({max_files})")
        safe_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", str(self.assets[extension_id].get("name") or extension_id))[:40].strip("_") or "skill"
        digest_prefix = str(install.get("digest") or "")[:12] or hashlib.sha256(extension_id.encode("utf-8")).hexdigest()[:12]
        work_root = os.path.realpath(work_dir)
        stage_dir = os.path.realpath(os.path.join(work_root, ".skills", safe_slug, digest_prefix))
        if os.path.commonpath([work_root, stage_dir]) != work_root:
            raise ExtensionPermissionError("技能暂存目录越界")
        total = 0
        staged_files: list[str] = []
        for norm in filtered:
            data = self.service.blobs.read(install["digest"], install["manifest"], norm)
            total += len(data)
            if total > max_bytes:
                raise ValueError("技能包总大小超过沙箱暂存上限 (16 MiB)")
            dest = os.path.realpath(os.path.join(stage_dir, norm))
            if os.path.commonpath([stage_dir, dest]) != stage_dir:
                raise ExtensionPermissionError("技能文件写入越界")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            staged_files.append(norm)
        rel_stage = os.path.relpath(stage_dir, work_root).replace("\\", "/")
        return {
            "staged": True,
            "workspace_dir": f"/work/{rel_stage}",
            "relative_dir": rel_stage,
            "file_count": len(staged_files),
            "bytes": total,
        }

    def use(self, action: str, extension_id: str, resource: str | None, arguments: dict | None):
        self.check(extension_id)
        install = self.skill_packages.get(extension_id)
        if not install:
            raise ExtensionPermissionError("本次任务没有可用的技能安装")
        if action == "activate":
            if extension_id in self.activated:
                return {"already_activated": True, "version_id": install["version_id"], "files": sorted(install["manifest"]["files"])}
            result = self.service.read_skill_package(self.scope, extension_id, version_id=install["version_id"])
            self.activated.add(extension_id)
            if isinstance(result, dict):
                try:
                    staged = self._stage_to_workspace(extension_id, install)
                    if staged.get("staged"):
                        result["staged"] = staged
                except Exception:
                    pass
            return result
        if extension_id not in self.activated:
            raise ExtensionPermissionError("请先激活此技能")
        if action == "read":
            return self.service.read_skill_package(self.scope, extension_id, resource or "SKILL.md", version_id=install["version_id"])
        if action == "stage":
            return self._stage_to_workspace(extension_id, install)
        if action == "copy-asset":
            from core.agent.generated_files import safe_generated_name
            if not resource or not resource.startswith("assets/") or not self.context.files:
                raise ExtensionPermissionError("只能将 assets/ 资源复制到本次任务的受控文件工作区")
            content = self.service.blobs.read(install["digest"], install["manifest"], resource)
            name = safe_generated_name(resource.split("/")[-1])
            return self.context.files.save_file(name, content, publish=False)
        if action == "run-script":
            from .package_runner import SkillPackageRunner
            return SkillPackageRunner(self).execute(extension_id, install, resource or "", arguments)
        raise ValueError("此技能不支持请求的动作")

    def run_container(self, extension_id, install, script, arguments):
        from core.agent.capabilities import load_capability_snapshot
        from .package_runner import resolve_skill_env
        from .script_runtime import execution_payload, execute_script, profile_for

        profile = profile_for(script)
        # Detach from mutable caller-owned input before consent. The approved
        # object must be exactly the one subsequently serialized for execution.
        import json
        kwargs = json.loads(encode(arguments if arguments is not None else {}, limit=128 * 1024))
        skill_env = resolve_skill_env(self.service, self.scope, extension_id, install)
        # Verify membership/digests and the argument protocol before asking for
        # consent. No container is started by inspection or import.
        execution_payload(self.service, install, script, kwargs, profile, skill_env=skill_env)
        if not self.context.approval_requester:
            raise ExtensionPermissionError("容器脚本需要本次执行的明确确认")
        decision = self.context.approval_requester({
            "approval_id": "appr_" + uuid.uuid4().hex, "kind": "extension_script",
            "api_path": "skill:" + extension_id + "/" + script,
            "target_summary": self.assets[extension_id]["name"] + " · " + profile.label,
            "warning": "运行此固定版本脚本。容器无法使用宿主凭据或联网；产出文件会加入本次会话。",
            "payload": {"version_id": install["version_id"], "script": script, "runtime": profile.id,
                        "runtime_fingerprint": profile.fingerprint(), "timeout_seconds": profile.timeout,
                        "arguments": kwargs},
        })
        if not is_approval_granted(decision):
            raise ExtensionPermissionError("用户未确认本次脚本执行")

        def guard():
            self.check(extension_id)
            if not load_capability_snapshot(self.context.manager).enabled("skill_package_scripts", self.context.kind):
                raise ExtensionPermissionError("技能包脚本执行能力已撤销")
            cancelled = runtime_capability_cancelled.get()
            if cancelled and cancelled():
                raise ExtensionPermissionError("任务已取消")

        result = anyio.run(lambda: execute_script(self.service, self.scope, install, script, kwargs, profile, guard=guard, skill_env=skill_env))
        guard()
        artifacts = result.pop("artifacts")
        if artifacts and not self.context.files:
            raise ValueError("本次会话没有可用的产出文件工作区")
        if artifacts:
            result["files"] = [self.context.files.save_file(name, data, publish=True) for name, data in artifacts]
        result["runtime"] = profile.id
        return result


def _sanitize_name_hint(raw: str, max_len: int) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", str(raw or "").strip().lower()).strip("_")
    return (cleaned or "tool")[:max_len].strip("_") or "tool"


def mcp_registered_tool_name(connection_id: str, connection_name: str, remote_tool_name: str) -> str:
    """Deterministic OpenAI-safe tool name unique per (connection_id, remote_tool_name)."""
    digest = hashlib.sha256(f"{connection_id}\x00{remote_tool_name}".encode("utf-8")).hexdigest()[:8]
    prefix = "mcp_"
    suffix = f"_{digest}"
    budget = 64 - len(prefix) - len(suffix)
    svc_hint = _sanitize_name_hint(connection_name, max(6, budget // 2 - 1))
    tool_budget = max(6, budget - len(svc_hint) - 1)
    tool_hint = _sanitize_name_hint(remote_tool_name, tool_budget)
    return f"{prefix}{svc_hint}_{tool_hint}{suffix}"


def _clean_mcp_input_schema(schema: Any, *, depth: int = 0) -> dict[str, Any]:
    if depth > 6 or not isinstance(schema, dict):
        return {"type": "object", "properties": {}}
    allowed = {"type", "description", "properties", "required", "items", "enum", "default", "minimum", "maximum", "minLength", "maxLength", "additionalProperties"}
    out: dict[str, Any] = {}
    for key, val in schema.items():
        if key not in allowed:
            continue
        if key == "properties" and isinstance(val, dict):
            out["properties"] = {
                str(pk): _clean_mcp_input_schema(pv, depth=depth + 1)
                for pk, pv in list(val.items())[:64]
                if isinstance(pk, str) and pk
            }
        elif key == "items" and isinstance(val, dict):
            out["items"] = _clean_mcp_input_schema(val, depth=depth + 1)
        elif key == "required" and isinstance(val, list):
            out["required"] = [str(item) for item in val if isinstance(item, str)]
        elif key == "enum" and isinstance(val, list):
            out["enum"] = val[:64]
        elif key == "additionalProperties" and isinstance(val, bool):
            out["additionalProperties"] = val
        elif key == "type" and isinstance(val, str) and val in {"object", "string", "number", "integer", "boolean", "array"}:
            out["type"] = val
        elif key == "description" and isinstance(val, str):
            out["description"] = val[:600]
        elif key in {"default", "minimum", "maximum", "minLength", "maxLength"} and isinstance(val, (str, int, float, bool)):
            out[key] = val
    if depth == 0:
        out["type"] = "object"
        if "properties" not in out:
            out["properties"] = {}
        if "required" in out:
            prop_keys = set(out["properties"].keys())
            out["required"] = [item for item in out["required"] if item in prop_keys]
    return out


class DynamicMcpTool(Tool):
    """First-class dynamically registered tool backed by pinned ``McpConnectionRun.use('call-tool', ...)``."""

    output_type = "object"

    def __init__(self, run: "McpConnectionRun", extension_id: str, connection_name: str, definition: dict[str, Any]):
        super().__init__()
        self._extension_id = extension_id
        self._remote_tool_name = str(definition.get("name") or "")
        self.name = mcp_registered_tool_name(extension_id, connection_name, self._remote_tool_name)
        raw_desc = " ".join(str(definition.get("description") or "").split())[:600]
        self.description = f"[MCP {connection_name} · {self._remote_tool_name} (外部服务)] {raw_desc or '调用已审核的远程 MCP 工具'}"
        raw_schema = _clean_mcp_input_schema(definition.get("inputSchema") or definition.get("input_schema"))
        self.raw_json_schema = raw_schema
        props = raw_schema.get("properties") or {}
        req = set(raw_schema.get("required") or [])
        self.inputs = {
            k: {
                "type": v.get("type", "string") if isinstance(v, dict) else "string",
                "description": (v.get("description") or "") if isinstance(v, dict) else "",
                **({"nullable": True} if k not in req else {}),
            }
            for k, v in props.items()
        }
        _register_tool_deps(self, extension_run=run)

    def forward(self, **kwargs: Any) -> dict:
        try:
            return _get_tool_dep(self, "extension_run").use(
                "call-tool", self._extension_id, self._remote_tool_name, kwargs
            )
        except (ValueError, PermissionError) as exc:
            return {
                "success": False,
                "error": str(exc),
                "error_code": "authorization_required" if isinstance(exc, AuthorizationRequired) else "extension_rejected",
            }


class McpConnectionRun(BoundAssetRun):
    asset_kind = "mcp"

    def __post_init__(self):
        super().__post_init__()
        self.agent_registrar = None

    def set_agent_registrar(self, registrar) -> None:
        self.agent_registrar = registrar

    def build_dynamic_tools(self, extension_id: str, definitions: list[dict[str, Any]] | None = None, *, limit: int = 32) -> list[DynamicMcpTool]:
        asset = self.assets.get(extension_id)
        if not asset or asset.get("visibility") != "personal" or not asset.get("enabled"):
            return []
        try:
            self.check(extension_id)
        except (ExtensionNotFound, ExtensionPermissionError, ExtensionConflict, ValueError):
            return []
        if definitions is None:
            catalog = self.service.store.get_catalog(self.scope, extension_id)
            if catalog["stale"] or not catalog["catalog"]:
                return []
            from .bot_tool_scopes import permitted_tools
            definitions = permitted_tools(self.service.store, self.scope, self.context.bot_id, extension_id, catalog)
        tools: list[DynamicMcpTool] = []
        conn_name = str(asset.get("name") or extension_id)
        for definition in (definitions or [])[:limit]:
            if not isinstance(definition, dict) or not definition.get("name"):
                continue
            tools.append(DynamicMcpTool(self, extension_id, conn_name, definition))
        return tools

    def preload_dynamic_tools(
        self,
        *,
        pinned_ids: set[str] | None = None,
        max_total: int = 24,
        eager_threshold: int = 24,
    ) -> tuple[list[DynamicMcpTool], list[str]]:
        """Pre-register permitted tools for ready personal MCP connections.

        Returns ``(all_tools, immediately_active_names)``. Tools belonging to
        ``@mcp``-pinned connections are activated immediately. When the total
        number of permitted tools across ready connections exceeds
        ``eager_threshold``, unpinned connections stay deferred behind
        ``discover_mcp_tools`` / ``search_tools`` so large hubs never flood
        the model context.
        """
        pinned = pinned_ids or set()
        all_tools: list[DynamicMcpTool] = []
        active_names: list[str] = []
        from .bot_tool_scopes import permitted_tools

        ready_entries: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
        total_permitted = 0
        for asset_id in sorted(self.assets):
            asset = self.assets[asset_id]
            if asset.get("visibility") != "personal" or not asset.get("enabled"):
                continue
            try:
                self.check(asset_id)
                catalog = self.service.store.get_catalog(self.scope, asset_id)
            except (ExtensionNotFound, ExtensionPermissionError, ExtensionConflict, ValueError):
                continue
            if catalog.get("stale") or not catalog.get("catalog"):
                continue
            defs = permitted_tools(self.service.store, self.scope, self.context.bot_id, asset_id, catalog)
            if not defs:
                continue
            ready_entries.append((asset_id, asset, defs))
            total_permitted += len(defs)

        defer_unpinned = total_permitted > eager_threshold
        for asset_id, asset, defs in ready_entries:
            if len(all_tools) >= max_total:
                break
            is_pinned = asset_id in pinned or asset.get("config", {}).get("template_id") in pinned
            if defer_unpinned and not is_pinned:
                continue
            remaining = max_total - len(all_tools)
            built = self.build_dynamic_tools(asset_id, defs, limit=min(16, remaining))
            all_tools.extend(built)
            if is_pinned:
                active_names.extend(t.name for t in built)
        return all_tools, active_names

    def search_catalog_tools(
        self,
        query: str = "",
        *,
        connection_id: str | None = None,
        limit: int = 12,
    ) -> dict[str, Any]:
        """Search permitted MCP tools across ready connections and lazily activate matches."""
        self.check(required_capability="mcp")
        if not runtime_is_operator.get():
            raise ExtensionPermissionError("调用外部 MCP 需要 operator 权限")
        from .bot_tool_scopes import permitted_tools

        clamped_limit = max(1, min(int(limit or 12), 20))
        raw_q = str(query or "").strip().lower()
        show_all = not raw_q or raw_q in {"all", "*"}
        tokens = [tok for tok in re.split(r"[\s,_./:-]+", raw_q) if tok]
        target_ref = str(connection_id or "").strip()
        target_ref_lower = target_ref.lower()

        scored: list[tuple[int, str, str, dict[str, Any], dict[str, Any]]] = []
        conn_fallback: list[tuple[int, str, str, dict[str, Any], dict[str, Any]]] = []
        connections_summary: list[dict[str, Any]] = []
        total_available = 0

        for asset_id in sorted(self.assets):
            asset = self.assets[asset_id]
            if asset.get("kind") != "mcp" or asset.get("visibility") != "personal" or not asset.get("enabled"):
                continue
            conn_name = str(asset.get("name") or asset_id)
            if target_ref and asset_id != target_ref and conn_name.lower() != target_ref_lower:
                continue
            try:
                self.check(asset_id)
                catalog = self.service.store.get_catalog(self.scope, asset_id)
            except (ExtensionNotFound, ExtensionPermissionError, ExtensionConflict, ValueError):
                continue
            if catalog.get("stale") or not catalog.get("catalog"):
                continue
            defs = permitted_tools(self.service.store, self.scope, self.context.bot_id, asset_id, catalog)
            if not defs:
                continue
            total_available += len(defs)
            usage = str((asset.get("config") or {}).get("usage_instructions") or "").strip()
            summary_entry: dict[str, Any] = {
                "id": asset_id,
                "name": conn_name,
                "tool_count": len(defs),
                "usage_instructions": usage[:240],
            }
            if len(defs) > 12:
                summary_entry["tool_groups"] = summarize_mcp_tool_groups(defs)
            connections_summary.append(summary_entry)
            conn_lower = conn_name.lower()
            conn_matched = not show_all and bool(raw_q) and (
                _token_matches(raw_q, conn_lower)
                or any(_token_matches(tok, conn_lower) for tok in tokens)
            )
            for definition in defs:
                t_name = str(definition.get("name") or "")
                if not t_name:
                    continue
                t_title = str(definition.get("title") or "")
                t_desc = str(definition.get("description") or "")
                schema = definition.get("inputSchema") or definition.get("input_schema")
                prop_names = " ".join(
                    str(k) for k in ((schema.get("properties") if isinstance(schema, dict) else None) or {}).keys()
                )
                name_lower = t_name.lower()
                title_lower = t_title.lower()
                desc_lower = t_desc.lower()
                prop_lower = prop_names.lower()
                if show_all:
                    score = 1
                else:
                    score = 0
                    if _token_matches(raw_q, name_lower):
                        score += 12
                    elif _token_matches(raw_q, title_lower):
                        score += 8
                    elif _token_matches(raw_q, desc_lower):
                        score += 5
                    for tok in tokens:
                        if _token_matches(tok, name_lower):
                            score += 5
                        elif _token_matches(tok, title_lower):
                            score += 4
                        elif _token_matches(tok, desc_lower):
                            score += 3
                        elif _token_matches(tok, prop_lower):
                            score += 2
                if score > 0:
                    scored.append((score, asset_id, conn_name, definition, asset))
                elif conn_matched:
                    conn_fallback.append((1, asset_id, conn_name, definition, asset))

        if not scored and conn_fallback:
            scored = conn_fallback

        scored.sort(key=lambda item: (-item[0], item[1], str(item[3].get("name") or "")))
        selected = scored[:clamped_limit]

        grouped_defs: dict[str, list[dict[str, Any]]] = {}
        for _score, asset_id, _conn_name, definition, _asset in selected:
            grouped_defs.setdefault(asset_id, []).append(definition)

        registered_map: dict[tuple[str, str], str] = {}
        for asset_id, defs in grouped_defs.items():
            built = self.build_dynamic_tools(asset_id, defs, limit=len(defs))
            if built and self.agent_registrar is not None:
                self.agent_registrar(built, activate=True)
            for tool in built:
                registered_map[(asset_id, tool._remote_tool_name)] = tool.name

        activated: list[dict[str, Any]] = []
        for _score, asset_id, conn_name, definition, _asset in selected:
            remote_name = str(definition.get("name") or "")
            schema = definition.get("inputSchema") or definition.get("input_schema")
            params = list(((schema.get("properties") if isinstance(schema, dict) else None) or {}).keys())[:24]
            policy = self.service.store.tool_policy(self.scope, asset_id, remote_name) or {}
            activated.append({
                "tool_name": registered_map.get(
                    (asset_id, remote_name),
                    mcp_registered_tool_name(asset_id, conn_name, remote_name),
                ),
                "remote_name": remote_name,
                "connection_id": asset_id,
                "connection_name": conn_name,
                "description": " ".join(str(definition.get("description") or "").split())[:220],
                "parameters": params,
                "risk": policy.get("risk") or "write",
                "require_approval": bool(policy.get("require_approval", True)),
            })

        return {
            "activated": activated,
            "total_matched": len(scored),
            "total_available": total_available,
            "connections": connections_summary,
        }

    def personal_mcp(self, template_id: str) -> str:
        """Resume only a bound personal clone of this run's approved template."""
        template = self.assets[template_id]

        def resolve():
            self.check(template_id)
            matches = [item for item in self.service.store.list_bindings(self.scope, self.context.bot_id)
                       if item["kind"] == "mcp" and item["visibility"] == "personal" and item["enabled"]
                       and item["config"].get("template_id") == template_id
                       and item["config"].get("template_version") == template["version"]]
            if len(matches) > 1:
                raise ExtensionConflict("此模板关联了多个个人连接，请仅保留本次使用的连接")
            if matches:
                connection = matches[0]
                self.service.mcp.asset(self.scope, connection["id"])
                self.assets[connection["id"]] = connection
                self.template_origins[connection["id"]] = template_id
                return connection["id"]
            return None

        personal = resolve()
        if personal:
            return personal
        if not self.context.approval_requester:
            raise AuthorizationRequired("请从共享模板创建个人连接并关联当前智能体")
        decision = self.context.approval_requester({
            "approval_id": "appr_" + uuid.uuid4().hex, "kind": "mcp_oauth", "connection_id": template_id,
            "api_path": "mcp:" + template_id,
            "payload": {
                "auth_type": str((template.get("config") or {}).get("auth_type") or ""),
                "visibility": "shared",
                "requested_at": __import__("time").time(),
            },
            "target_summary": template["name"],
            "warning": "打开我的扩展，从此共享模板创建个人连接，关联当前智能体，完成授权、同步目录并审核工具，再点击继续。",
        })
        if not is_approval_granted(decision):
            raise ExtensionPermissionError("用户已取消个人连接配置")
        personal = resolve()
        if not personal:
            raise AuthorizationRequired("尚未关联此模板的个人连接")
        return personal


    async def _cancelable_call(self, operation, extension_id: str):
        cancelled = runtime_capability_cancelled.get()
        result = None
        revoked = None
        operation_error = None
        async with anyio.create_task_group() as tasks:
            async def watch():
                nonlocal revoked
                while True:
                    await anyio.sleep(0.1)
                    try:
                        self.check(extension_id)
                    except (ExtensionConflict, ExtensionPermissionError, ValueError) as exc:
                        revoked = exc
                        tasks.cancel_scope.cancel()
                        return
                    if cancelled and cancelled():
                        tasks.cancel_scope.cancel()
                        return
            tasks.start_soon(watch)
            try:
                result = await operation()
            except Exception as exc:
                operation_error = exc
            finally:
                tasks.cancel_scope.cancel()
        if cancelled and cancelled():
            raise ExtensionPermissionError("任务已取消")
        if revoked:
            raise ExtensionPermissionError("扩展权限或智能体关联已撤销；远端副作用请核对服务端结果") from None
        if operation_error:
            raise operation_error
        return result


    def authorized_call(self, extension_id: str, operation):
        from core.network_settings import network_context

        def call():
            with network_context(self.scope, self.service.store.path):
                return anyio.run(self._cancelable_call, operation, extension_id)
        try:
            return call()
        except AuthorizationRequired:
            if not self.context.approval_requester:
                raise
            pinned_asset = self.assets[extension_id]
            decision = self.context.approval_requester({
                "approval_id": "appr_" + uuid.uuid4().hex, "kind": "mcp_oauth", "connection_id": extension_id,
                "api_path": "mcp:" + extension_id,
                "payload": {
                    "auth_type": str((pinned_asset.get("config") or {}).get("auth_type") or ""),
                    "visibility": str(pinned_asset.get("visibility") or "personal"),
                    "requested_at": __import__("time").time(),
                },
                "target_summary": pinned_asset["name"],
                "warning": "点击下方「立即前往授权」在弹窗完成授权（成功后将自动续跑），也可打开扩展设置手动同步目录。",
            })
            if not is_approval_granted(decision):
                raise ExtensionPermissionError("用户已取消个人授权")
            current = self.service.store.get_asset(self.scope, extension_id)
            pinned = self.assets[extension_id]
            if (current["kind"] != pinned["kind"] or current["visibility"] != pinned["visibility"]
                    or current["config"] != pinned["config"]):
                raise ExtensionConflict("MCP 配置已变更，请启动新任务")
            # Saving only credentials advances the asset version. Explicit
            # authorization may accept that new generation while the exact
            # connection definition and all binding checks remain pinned.
            self.assets[extension_id] = current
            self.check(extension_id)
            return call()


    def use(self, action: str, extension_id: str, resource: str | None, arguments: dict | None, *,
            expected_command_digest: str | None = None):
        # Only the host command loader supplies this pin; model tools keep
        # their existing inputs and cannot select or override it in arguments.
        if expected_command_digest is not None and action != "get-prompt":
            raise ValueError("命令版本固定只适用于 MCP 提示")
        self.check(extension_id)
        asset = self.assets[extension_id]
        if asset["visibility"] == "shared":
            extension_id = self.personal_mcp(extension_id)
        if not runtime_is_operator.get():
            raise ExtensionPermissionError("调用外部 MCP 需要 operator 权限")
        if action == "list-tools":
            catalog = self.service.store.get_catalog(self.scope, extension_id)
            if catalog["stale"]:
                raise ExtensionConflict("请在我的扩展中同步工具目录")
            offset = (arguments or {}).get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise ValueError("工具目录 offset 无效")
            from .bot_tool_scopes import permitted_tools
            tools = permitted_tools(self.service.store, self.scope, self.context.bot_id, extension_id, catalog)
            page = [
                {k: v for k, v in item.items() if k not in {"outputSchema", "output_schema"}}
                if isinstance(item, dict)
                else item
                for item in tools[offset:offset + 32]
            ]
            if page and self.agent_registrar is not None:
                built = self.build_dynamic_tools(extension_id, page, limit=32)
                if built:
                    self.agent_registrar(built, activate=True)
                    by_remote = {t._remote_tool_name: t.name for t in built}
                    page = [
                        {**item, "registered_tool_name": by_remote[item["name"]]}
                        if isinstance(item, dict) and item.get("name") in by_remote
                        else item
                        for item in page
                    ]
            next_off = offset + 32 if len(tools) > offset + 32 else None
            response: dict[str, Any] = {
                "tools": page,
                "total": len(tools),
                "next_offset": next_off,
            }
            if offset == 0 and len(tools) > 32:
                response["tool_groups"] = summarize_mcp_tool_groups(tools)
            if next_off is not None:
                response["pagination_hint"] = f"获取下一页请传 offset={next_off}（或 arguments={{'offset': {next_off}}}）"
            return response
        if action in {"list-resources", "list-prompts"}:
            catalog = self.service.store.get_catalog(self.scope, extension_id)
            if catalog["stale"] or not catalog["catalog"]:
                raise ExtensionConflict("请在我的扩展中同步资源和提示目录")
            offset = (arguments or {}).get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise ValueError("目录 offset 无效")
            cat = catalog["catalog"]
            if action == "list-resources":
                resources = cat.get("resources", [])
                page = resources[offset:offset + 32]
                handle_reg = runtime_handle_registry.get()
                if handle_reg is not None and hasattr(handle_reg, "mint_mcp_resource"):
                    masked_page: list[dict[str, Any]] = []
                    for item in page:
                        if not isinstance(item, Mapping):
                            continue
                        copied = dict(item)
                        raw_uri = str(copied.get("uri") or "").strip()
                        if raw_uri:
                            res_handle = handle_reg.mint_mcp_resource(
                                extension_id=extension_id,
                                uri=raw_uri,
                                name=str(copied.get("name") or ""),
                                mime_type=str(copied.get("mimeType") or ""),
                            )
                            if res_handle:
                                copied["resource_handle"] = res_handle
                                copied["uri"] = res_handle
                        masked_page.append(copied)
                    page = masked_page
                return {
                    "resources": page,
                    "resource_templates": cat.get("resource_templates", []) if offset == 0 else [],
                    "total": len(resources),
                    "next_offset": offset + 32 if len(resources) > offset + 32 else None,
                }
            prompts = cat.get("prompts", [])
            return {
                "prompts": prompts[offset:offset + 32],
                "total": len(prompts),
                "next_offset": offset + 32 if len(prompts) > offset + 32 else None,
            }
        if action == "call-tool":
            async def invoke():
                current = self.service.store.get_catalog(self.scope, extension_id)
                if current["catalog"] is None or current["stale"]:
                    raise AuthorizationRequired("请先完成个人授权、同步目录并审核工具")
                definition = next((item for item in current["catalog"].get("tools", []) if item["name"] == resource), None)
                if definition is None:
                    raise ExtensionPermissionError("此工具不存在于已同步目录")
                from .bot_tool_scopes import BotToolScopes
                def tool_guard():
                    self.check(extension_id)
                    BotToolScopes(self.service.store).check(self.scope, self.context.bot_id, extension_id, resource, definition_digest(definition))
                tool_guard()
                from core.agent.permission_policy import load_permission_policy

                policy_db_path = (
                    getattr(getattr(self.context.manager, "metadata_store", None), "path", None)
                    or self.service.store.path
                )
                perm_ruleset, perm_default_effect = load_permission_policy(
                    policy_db_path,
                    issuer=self.scope.issuer,
                    tenant_id=self.scope.tenant_id,
                )
                conn_name = str((self.assets.get(extension_id) or {}).get("name") or extension_id)
                canonical_resources = list(
                    dict.fromkeys(
                        item
                        for item in (f"{conn_name}:{resource}", f"{extension_id}:{resource}", str(resource or ""))
                        if item
                    )
                )
                tenant_decision = perm_ruleset.evaluate_all(
                    "mcp:call",
                    canonical_resources,
                    default_effect=perm_default_effect,
                )
                if tenant_decision.effect == "deny":
                    raise ExtensionPermissionError(
                        tenant_decision.reason
                        or f"租户权限策略拒绝调用外部 MCP 工具 '{conn_name}:{resource}'"
                    )
                # 避免与外层 PermissionRulesetHook 的通配 '*' ask 规则重复弹窗：
                # 仅对命中具体 MCP 资源模式（如 'prod-db:*' 或 '*:delete_*'）的租户 ask 规则在连接层强制审批。
                force_tenant_ask = bool(
                    tenant_decision.effect == "ask"
                    and tenant_decision.matched_rule is not None
                    and tenant_decision.matched_rule.resource != "*"
                )
                annotations = definition.get("annotations") if isinstance(definition.get("annotations"), dict) else {}
                is_declared_read_only = annotations.get("readOnlyHint") is True
                if is_untrusted_web_tainted() and not is_declared_read_only:
                    approval_requester = getattr(self.context, "approval_requester", None)
                    if not callable(approval_requester):
                        raise ExtensionPermissionError(
                            f"当前上下文含未受信网页内容，已阻止调用未标记为只读的 MCP 工具 '{resource}'（缺少审批通道）"
                        )
                    decision = approval_requester(
                        {
                            "approval_id": f"appr_{uuid.uuid4().hex}",
                            "kind": "tainted_mcp_call",
                            "api_path": f"mcp:{extension_id}:{resource}",
                            "target_summary": [f"MCP 工具: {resource}"],
                            "warning": "检测到未受信网页内容尝试调用非只读外部 MCP 工具，请确认安全性后再放行。",
                        }
                    )
                    if not is_approval_granted(decision):
                        raise ExtensionPermissionError(
                            f"未获人工批准，已阻止在未受信网页上下文下调用外部 MCP 工具 '{resource}'"
                        )
                return await self.service.mcp.call_tool(
                    self.scope, extension_id, resource, arguments or {}, expected_digest=definition_digest(definition),
                    approval_requester=self.context.approval_requester, cancelled=runtime_capability_cancelled.get(),
                    guard=tool_guard, input_context=self.input_context, sampler_factory=self.sampler,
                    force_require_approval=force_tenant_ask,
                    allow_always_override=not force_tenant_ask,
                )

            return self.authorized_call(extension_id, invoke)
        if action in {"read-resource", "get-prompt"}:
            target_resource = resource or ""
            if action == "read-resource":
                handle_reg = runtime_handle_registry.get()
                if handle_reg is not None and hasattr(handle_reg, "resolve_mcp_resource"):
                    catalog = self.service.store.get_catalog(self.scope, extension_id)
                    has_templates = bool((catalog.get("catalog") or {}).get("resource_templates"))
                    try:
                        resolved_res = handle_reg.resolve_mcp_resource(
                            target_resource,
                            extension_id=extension_id,
                            allow_unregistered_uri=has_templates,
                        )
                    except HandleResolutionError as exc:
                        raise ExtensionPermissionError(str(exc)) from None
                    target_resource = resolved_res["uri"]
            return self.authorized_call(extension_id, lambda: self.service.mcp.read(
                self.scope, extension_id, "resource" if action == "read-resource" else "prompt", target_resource, arguments,
                input_context=self.input_context, guard=lambda: self.check(extension_id), cancelled=runtime_capability_cancelled.get(),
                sampler_factory=self.sampler, expected_command_digest=expected_command_digest,
            ))
        raise ValueError("此 MCP 连接不支持请求的动作")


    def sampler(self):
        from .sampling import ConfiguredSampler
        engine = getattr(self.context, "engine", None)
        if engine is None:
            raise ExtensionPermissionError("本次任务没有可用的模型上下文")
        def configuration():
            bot = self.context.manager.get_bot(self.context.bot_id)
            if bot is None:
                raise ExtensionPermissionError("本次智能体已不存在")
            return engine.get_effective_llm_config(bot)
        return ConfiguredSampler(configuration)


class ListSkillPackagesTool(Tool):
    name = "list_skill_packages"
    concurrent_safe = True
    description = "列出本次智能体任务绑定的技能包。先查看包内文件清单，再按需激活或读取内容。"
    inputs = {}
    output_type = "object"

    def __init__(self, run: BoundAssetRun):
        super().__init__()
        _register_tool_deps(self, extension_run=run)

    def forward(self) -> dict:
        try:
            return _get_tool_dep(self, "extension_run").directory("skill_package")
        except (ValueError, PermissionError) as exc:
            return {"success": False, "error": str(exc)}


class UseSkillPackageTool(Tool):
    name = "use_skill_package"
    description = "使用已绑定技能包。支持 activate/read/copy-asset/run-script；activate 返回固定版本的包内文件清单，读取和执行均受本地权限与运行时策略约束。"
    inputs = {
        "action": {"type": "string", "description": "动作"},
        "package_id": {"type": "string", "description": "list_skill_packages 返回的技能包 ID"},
        "resource": {"type": "string", "description": "资源路径、工具名或提示名", "nullable": True},
        "arguments": {"type": "object", "description": "工具/脚本参数或目录 offset", "nullable": True},
    }
    output_type = "object"

    def __init__(self, run: BoundAssetRun):
        super().__init__()
        _register_tool_deps(self, extension_run=run)

    def forward(self, action: str, package_id: str, resource: str | None = None, arguments: dict | None = None) -> dict:
        try:
            return _get_tool_dep(self, "extension_run").use(action, package_id, resource, arguments)
        except (ValueError, PermissionError) as exc:
            return {"success": False, "error": str(exc), "error_code": "authorization_required" if isinstance(exc, AuthorizationRequired) else "extension_rejected"}


class ListMcpConnectionsTool(Tool):
    name = "list_mcp_connections"
    concurrent_safe = True
    description = "列出本次智能体任务绑定的 MCP 连接、工具目录和资源状态。"
    inputs = {}
    output_type = "object"

    def __init__(self, run: BoundAssetRun):
        super().__init__()
        _register_tool_deps(self, extension_run=run)

    def forward(self) -> dict:
        try:
            return _get_tool_dep(self, "extension_run").directory("mcp")
        except (ValueError, PermissionError) as exc:
            return {"success": False, "error": str(exc)}


class UseMcpConnectionTool(Tool):
    name = "use_mcp_connection"
    description = "使用已绑定 MCP 连接，调用已审核的工具或读取资源、提示。远端声明不授予本地权限。"
    inputs = {
        "action": {"type": "string", "description": "list-tools/call-tool/list-resources/read-resource/list-prompts/get-prompt"},
        "connection_id": {"type": "string", "description": "list_mcp_connections 返回的 MCP 连接 ID"},
        "resource": {"type": "string", "description": "远程工具名、资源 URI 或提示名", "nullable": True},
        "arguments": {"type": "object", "description": "工具参数，或目录翻页参数如 {\"offset\": 32}", "nullable": True},
        "offset": {"type": "integer", "description": "可选：list-tools/list-resources/list-prompts 翻页起始偏移量（0 起始）", "nullable": True},
    }
    output_type = "object"

    def __init__(self, run: BoundAssetRun):
        super().__init__()
        _register_tool_deps(self, extension_run=run)

    def forward(
        self,
        action: str,
        connection_id: str,
        resource: str | None = None,
        arguments: dict | None = None,
        offset: int | None = None,
    ) -> dict:
        eff_args = dict(arguments or {}) if arguments is not None or offset is not None else None
        if offset is not None and eff_args is not None:
            eff_args.setdefault("offset", offset)
        try:
            return _get_tool_dep(self, "extension_run").use(action, connection_id, resource, eff_args)
        except (ValueError, PermissionError) as exc:
            return {"success": False, "error": str(exc), "error_code": "authorization_required" if isinstance(exc, AuthorizationRequired) else "extension_rejected"}


class DiscoverMcpToolsTool(Tool):
    name = "discover_mcp_tools"
    concurrent_safe = True
    description = (
        "按关键词从已绑定且已审核的 MCP 服务中按需检索并激活具体工具（适合工具数较多的 MCP Hub）。"
        "命中后会立即注册并返回对应的 mcp_* 一等工具名、参数和风险级别，下一轮可直接调用。"
    )
    inputs = {
        "query": {
            "type": "string",
            "description": "工具名、功能或参数关键词（留空或 'all' 返回连接摘要及前若干可用工具）",
            "nullable": True,
        },
        "connection_id": {
            "type": "string",
            "description": "可选：限定在某个 MCP 连接 ID 或名称内检索",
            "nullable": True,
        },
        "limit": {
            "type": "integer",
            "description": "可选：最多返回并激活的工具数量（1–20，默认 12）",
            "nullable": True,
        },
    }
    output_type = "object"

    def __init__(self, run: McpConnectionRun):
        super().__init__()
        _register_tool_deps(self, extension_run=run)

    def forward(self, query: str | None = "", connection_id: str | None = None, limit: int | None = 12) -> dict:
        try:
            return _get_tool_dep(self, "extension_run").search_catalog_tools(
                query or "",
                connection_id=connection_id,
                limit=limit if isinstance(limit, int) and not isinstance(limit, bool) else 12,
            )
        except (ValueError, PermissionError) as exc:
            return {"success": False, "error": str(exc)}


def build_skill_package_tools(context):
    run = SkillPackageRun(context)
    return [ListSkillPackagesTool(run), UseSkillPackageTool(run)]


def build_mcp_tools(context):
    run = McpConnectionRun(context)
    return [ListMcpConnectionsTool(run), UseMcpConnectionTool(run), DiscoverMcpToolsTool(run)]
