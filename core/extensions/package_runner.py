"""Resolve package scripts independently of standalone script-skill tools."""

from __future__ import annotations

import base64
import json

from core.agent.tools import CloudCallTool, PythonScriptRunner, _register_tool_deps, _validate_skill_ast
from core.runtime_context import runtime_capability_cancelled, runtime_is_operator
from .bundles import safe_path, validate_skill_env_name
from .secrets import SecretVault
from .store import ExtensionPermissionError, encode


def resolve_skill_env(service, scope, package_id: str, install: dict) -> dict[str, str]:
    """Decrypt current user's personal env vars for a skill package and enforce required entries."""
    declared = (install.get("manifest") or {}).get("envs") or []
    declared_names: dict[str, dict] = {}
    for item in declared:
        if isinstance(item, dict) and item.get("name"):
            try:
                vname = validate_skill_env_name(str(item["name"]))
                declared_names[vname] = item
            except ValueError:
                continue

    meta = SecretVault.metadata(service.store, scope, package_id)
    candidate_names = set(declared_names.keys())
    for field in meta.keys():
        if field.startswith("env."):
            raw_name = field[4:]
            try:
                candidate_names.add(validate_skill_env_name(raw_name))
            except ValueError:
                continue

    resolved: dict[str, str] = {}
    if service.vault is not None:
        for name in sorted(candidate_names):
            val = service.vault.get(scope, package_id, f"env.{name}")
            if val is not None and val != "":
                resolved[name] = val

    missing = [
        name for name, item in declared_names.items()
        if item.get("required") and name not in resolved
    ]
    if missing:
        raise ValueError(
            f"技能包缺少必需的环境变量：{', '.join(missing)}，请在扩展技能的「环境变量」中配置后重试"
        )
    return resolved


class SkillPackageRunner:
    def __init__(self, run):
        self.run = run

    def execute(self, package_id: str, install: dict, script: str, arguments: dict | None):
        run = self.run
        script = safe_path(script)
        if not script.startswith("scripts/") or script not in install["manifest"]["files"]:
            raise ValueError("只能执行固定版本 scripts/ 内的脚本")

        def guard():
            from core.agent.capabilities import load_capability_snapshot
            run.check(package_id)
            snapshot = load_capability_snapshot(run.context.manager)
            if (not runtime_is_operator.get() or not snapshot.enabled("skill_package_scripts", run.context.kind)
                    or not run.context.snapshot.enabled("skill_package_scripts", run.context.kind)):
                raise ExtensionPermissionError("技能包脚本执行能力已停用")
            cancelled = runtime_capability_cancelled.get()
            if cancelled and cancelled():
                raise ExtensionPermissionError("任务已取消")

        guard()
        if not script.endswith(".py"):
            return run.run_container(package_id, install, script, arguments)
        skill_env = resolve_skill_env(run.service, run.scope, package_id, install)
        content = run.service.blobs.read(install["digest"], install["manifest"], script, limit=64 * 1024)
        code = content.decode("utf-8-sig")
        _validate_skill_ast(code)
        kwargs = json.loads(encode({} if arguments is None else arguments, limit=128 * 1024))
        if not isinstance(kwargs, dict):
            raise ValueError("技能包脚本参数必须是 JSON 对象")

        def read_package_file(path: str, encoding: str = "utf-8"):
            guard()
            path = safe_path(path)
            if path not in install["manifest"]["files"]:
                raise ValueError("文件不在本次任务固定的技能包版本中")
            data = run.service.blobs.read(install["digest"], install["manifest"], path, limit=256 * 1024)
            if encoding == "base64":
                return base64.b64encode(data).decode("ascii")
            if encoding != "utf-8":
                raise ValueError("encoding 只能是 utf-8 或 base64")
            return data.decode("utf-8-sig")

        def get_skill_env(name: str, default: str | None = None):
            guard()
            return skill_env.get(str(name or "").strip(), default)

        runner = PythonScriptRunner(run.context.bot_id, run.context.manager, run.context.tim_client,
                                    cloud_client=run.context.cloud_client,
                                    approval_requester=run.context.approval_requester,
                                    capability_snapshot=run.context.snapshot)
        _register_tool_deps(runner, generated_files=run.context.files,
                            execution_context="skill_package_script", execution_guard=guard,
                            extra_scope={
                                "read_package_file": read_package_file,
                                "get_skill_env": get_skill_env,
                                "SKILL_ENV": dict(skill_env),
                            })
        caller = CloudCallTool(bot_manager=run.context.manager, tim_client=run.context.tim_client,
                               cloud_client=run.context.cloud_client, approval_requester=run.context.approval_requester)

        def approved_cloud_guard():
            from core.agent.capabilities import load_capability_snapshot
            guard()
            if not load_capability_snapshot(run.context.manager).enabled("cloud", "skill_package_script"):
                raise ExtensionPermissionError("云 API 能力已停用")

        _register_tool_deps(caller, execution_guard=approved_cloud_guard)
        result = runner._run_isolated(code, kwargs, caller, run.context.snapshot)
        guard()
        return result
