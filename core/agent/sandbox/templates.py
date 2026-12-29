"""Dual-template sandbox specifications (analytics vs coding) sharing one runtime engine."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from ...namespace import get_env
from .protocol import (
    DEFAULT_SANDBOX_IMAGE,
    SandboxConfig,
    _positive_int,
)

SANDBOX_TEMPLATE_ANALYTICS = "analytics"
SANDBOX_TEMPLATE_CODING = "coding"
VALID_SANDBOX_TEMPLATES = frozenset({SANDBOX_TEMPLATE_ANALYTICS, SANDBOX_TEMPLATE_CODING})

DEFAULT_CODING_SANDBOX_IMAGE = "nova-studio-sandbox-coding:latest"
DEFAULT_CODING_MEMORY = "2g"
DEFAULT_CODING_CPUS = "2"
DEFAULT_CODING_PIDS_LIMIT = 512
DEFAULT_CODING_NOFILE_LIMIT = 4096
DEFAULT_CODING_TMPFS_SIZE = "512m"
DEFAULT_CODING_WORK_SIZE = "2g"


@dataclass(frozen=True)
class SandboxTemplateSpec:
    id: str
    label: str
    description: str
    default_image: str
    dockerfile: str
    allow_exec_in_work: bool
    default_memory: str
    default_cpus: str
    default_pids_limit: int
    default_nofile_limit: int
    default_tmpfs_size: str
    default_work_size: str

    def to_public_dict(self, *, image: str | None = None) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "description": self.description,
            "image": image or self.default_image,
            "dockerfile": self.dockerfile,
            "allow_exec_in_work": self.allow_exec_in_work,
            "default_memory": self.default_memory,
            "default_cpus": self.default_cpus,
            "default_pids_limit": self.default_pids_limit,
            "default_nofile_limit": self.default_nofile_limit,
            "default_tmpfs_size": self.default_tmpfs_size,
            "default_work_size": self.default_work_size,
        }


SANDBOX_TEMPLATES: dict[str, SandboxTemplateSpec] = {
    SANDBOX_TEMPLATE_ANALYTICS: SandboxTemplateSpec(
        id=SANDBOX_TEMPLATE_ANALYTICS,
        label="数据分析（默认）",
        description="轻量只读隔离容器：断网、noexec 工作区、低内存与快速预热池，适合 Python 分析、Excel/PDF 与受控 Shell。",
        default_image=DEFAULT_SANDBOX_IMAGE,
        dockerfile="Dockerfile.sandbox",
        allow_exec_in_work=False,
        default_memory="512m",
        default_cpus="1",
        default_pids_limit=64,
        default_nofile_limit=256,
        default_tmpfs_size="64m",
        default_work_size="64m",
    ),
    SANDBOX_TEMPLATE_CODING: SandboxTemplateSpec(
        id=SANDBOX_TEMPLATE_CODING,
        label="代码开发（Coding）",
        description="内置 Git / Python(uv/pytest/ruff) / Node.js(pnpm) 工具链，允许工作区执行与更高并发文件句柄，保持非 root 与只读根文件系统。",
        default_image=DEFAULT_CODING_SANDBOX_IMAGE,
        dockerfile="Dockerfile.sandbox.coding",
        allow_exec_in_work=True,
        default_memory=DEFAULT_CODING_MEMORY,
        default_cpus=DEFAULT_CODING_CPUS,
        default_pids_limit=DEFAULT_CODING_PIDS_LIMIT,
        default_nofile_limit=DEFAULT_CODING_NOFILE_LIMIT,
        default_tmpfs_size=DEFAULT_CODING_TMPFS_SIZE,
        default_work_size=DEFAULT_CODING_WORK_SIZE,
    ),
}


def normalize_sandbox_template(raw: str | None) -> str:
    text = str(raw or "").strip().lower()
    if text == SANDBOX_TEMPLATE_CODING:
        return SANDBOX_TEMPLATE_CODING
    return SANDBOX_TEMPLATE_ANALYTICS


def get_sandbox_template(template_id: str | None) -> SandboxTemplateSpec:
    return SANDBOX_TEMPLATES[normalize_sandbox_template(template_id)]


def resolve_sandbox_config_for_template(
    base: SandboxConfig,
    template_id: str | None,
) -> SandboxConfig:
    """Derive a hardened SandboxConfig for the requested template without weakening analytics."""
    norm = normalize_sandbox_template(template_id)
    if norm == SANDBOX_TEMPLATE_ANALYTICS:
        return replace(
            base,
            template=SANDBOX_TEMPLATE_ANALYTICS,
            allow_exec_in_work=False,
        )

    spec = SANDBOX_TEMPLATES[SANDBOX_TEMPLATE_CODING]
    image = (
        get_env("SANDBOX_CODING_IMAGE", default=spec.default_image) or spec.default_image
    ).strip()
    memory = (
        get_env("SANDBOX_CODING_MEMORY", default=spec.default_memory) or spec.default_memory
    ).strip()
    cpus = (
        get_env("SANDBOX_CODING_CPUS", default=spec.default_cpus) or spec.default_cpus
    ).strip()
    pids_limit = _positive_int(
        get_env("SANDBOX_CODING_PIDS_LIMIT", default=str(spec.default_pids_limit)),
        spec.default_pids_limit,
    )
    nofile_limit = _positive_int(
        get_env("SANDBOX_CODING_NOFILE_LIMIT", default=str(spec.default_nofile_limit)),
        spec.default_nofile_limit,
    )
    tmpfs_size = (
        get_env("SANDBOX_CODING_TMPFS_SIZE", default=spec.default_tmpfs_size)
        or spec.default_tmpfs_size
    ).strip()
    work_tmpfs_size = (
        get_env("SANDBOX_CODING_WORK_SIZE", default=spec.default_work_size)
        or spec.default_work_size
    ).strip()
    return replace(
        base,
        template=SANDBOX_TEMPLATE_CODING,
        image=image,
        memory_limit=memory,
        cpus=cpus,
        pids_limit=pids_limit,
        nofile_limit=nofile_limit,
        allow_exec_in_work=True,
        tmpfs_size=tmpfs_size,
        work_tmpfs_size=work_tmpfs_size,
        preimport_modules=(),
    )


def resolve_bot_sandbox_template(
    bot: Any,
    snapshot: Any,
    *,
    kind: str = "agent",
    session_override: str | None = None,
) -> str:
    """Fail-closed template selection: coding requires tenant capability + bot allowance."""
    if snapshot is None:
        return SANDBOX_TEMPLATE_ANALYTICS
    try:
        cap_enabled = bool(snapshot.enabled("sandbox_coding", kind))
    except Exception:
        return SANDBOX_TEMPLATE_ANALYTICS
    if not cap_enabled:
        return SANDBOX_TEMPLATE_ANALYTICS

    bot_caps = getattr(bot, "capabilities", None)
    if bot_caps is not None and getattr(bot_caps, "sandbox_coding", None) is False:
        return SANDBOX_TEMPLATE_ANALYTICS

    requested = session_override if session_override is not None else getattr(bot_caps, "sandbox_template", None)
    return normalize_sandbox_template(requested)


def list_sandbox_templates_public(base: SandboxConfig | None = None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for tid in (SANDBOX_TEMPLATE_ANALYTICS, SANDBOX_TEMPLATE_CODING):
        spec = SANDBOX_TEMPLATES[tid]
        image = None
        if base is not None:
            image = resolve_sandbox_config_for_template(base, tid).image
        items.append(spec.to_public_dict(image=image))
    return items


__all__ = [
    "DEFAULT_CODING_CPUS",
    "DEFAULT_CODING_MEMORY",
    "DEFAULT_CODING_NOFILE_LIMIT",
    "DEFAULT_CODING_PIDS_LIMIT",
    "DEFAULT_CODING_SANDBOX_IMAGE",
    "DEFAULT_CODING_TMPFS_SIZE",
    "DEFAULT_CODING_WORK_SIZE",
    "SANDBOX_TEMPLATES",
    "SANDBOX_TEMPLATE_ANALYTICS",
    "SANDBOX_TEMPLATE_CODING",
    "SandboxTemplateSpec",
    "VALID_SANDBOX_TEMPLATES",
    "get_sandbox_template",
    "list_sandbox_templates_public",
    "normalize_sandbox_template",
    "resolve_bot_sandbox_template",
    "resolve_sandbox_config_for_template",
]
