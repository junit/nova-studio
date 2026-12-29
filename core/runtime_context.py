from contextvars import ContextVar
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
from typing import Any, Callable


@dataclass(frozen=True)
class AuthScope:
    """Verified identity scope carried through request and worker boundaries."""

    issuer: str = ""
    tenant_id: str = ""
    subject: str = "local"


runtime_auth_scope: ContextVar[AuthScope] = ContextVar(
    "runtime_auth_scope",
    default=AuthScope(),
)

runtime_user_id: ContextVar[str] = ContextVar("runtime_user_id", default="local")
runtime_is_admin: ContextVar[bool] = ContextVar("runtime_is_admin", default=True)
runtime_is_operator: ContextVar[bool] = ContextVar("runtime_is_operator", default=True)
runtime_capability_cancelled: ContextVar[Callable[[], bool] | None] = ContextVar(
    "runtime_capability_cancelled", default=None,
)
runtime_agent_invocation: ContextVar[tuple[str, str] | None] = ContextVar(
    "runtime_agent_invocation", default=None,
)
runtime_root_bot_id: ContextVar[str | None] = ContextVar(
    "runtime_root_bot_id", default=None,
)
runtime_delegation_id: ContextVar[str | None] = ContextVar(
    "runtime_delegation_id", default=None,
)
runtime_openapi_env_pins: ContextVar[dict[str, str] | None] = ContextVar(
    "runtime_openapi_env_pins", default=None,
)
runtime_tool_call_id: ContextVar[str] = ContextVar(
    "runtime_tool_call_id", default="",
)
runtime_preapproved_call_id: ContextVar[str] = ContextVar(
    "runtime_preapproved_call_id", default="",
)
runtime_handle_registry: ContextVar[Any | None] = ContextVar(
    "runtime_handle_registry", default=None,
)


@contextmanager
def handle_registry_scope(registry: Any | None):
    """Bind a session-scoped opaque handle registry for the duration of an agent run."""
    token = runtime_handle_registry.set(registry)
    try:
        yield registry
    finally:
        runtime_handle_registry.reset(token)
runtime_untrusted_web_tainted: ContextVar[list[bool] | None] = ContextVar(
    "runtime_untrusted_web_tainted", default=None,
)


@contextmanager
def untrusted_web_taint_scope(*, inherit: bool = False):
    """Track whether untrusted external web content was read in the current run."""
    existing = runtime_untrusted_web_tainted.get()
    if inherit and isinstance(existing, list):
        yield existing
        return
    box = [False]
    token = runtime_untrusted_web_tainted.set(box)
    try:
        yield box
    finally:
        runtime_untrusted_web_tainted.reset(token)


def mark_untrusted_web_tainted() -> None:
    """Mark the current run (and shared parent/subtask scope) as web-tainted."""
    box = runtime_untrusted_web_tainted.get()
    if isinstance(box, list):
        box[0] = True


def is_untrusted_web_tainted() -> bool:
    """Return True if untrusted external web content was read in this run."""
    box = runtime_untrusted_web_tainted.get()
    return bool(box and box[0])


runtime_citation_collector: ContextVar[list[dict] | None] = ContextVar(
    "runtime_citation_collector", default=None,
)

runtime_rag_trace_collector: ContextVar[list[dict] | None] = ContextVar(
    "runtime_rag_trace_collector", default=None,
)


@contextmanager
def rag_trace_collector_scope():
    """Collect bounded RAG retrieval trace spans during a single agent run."""
    collector: list[dict] = []
    token = runtime_rag_trace_collector.set(collector)
    try:
        yield collector
    finally:
        runtime_rag_trace_collector.reset(token)


def record_rag_trace(event: dict) -> None:
    """Append one RAG retrieval event to the active run's trace collector (no-op if inactive)."""
    collector = runtime_rag_trace_collector.get()
    if not isinstance(collector, list) or not isinstance(event, dict):
        return
    if len(collector) >= 32:
        return
    collector.append(dict(event))


@contextmanager
def citation_collector_scope():
    """Collect deduplicated RAG source citations during a single agent run."""
    collector: list[dict] = []
    token = runtime_citation_collector.set(collector)
    try:
        yield collector
    finally:
        runtime_citation_collector.reset(token)


def record_citations(chunks: list[dict]) -> None:
    """Record retrieved knowledge chunks into the active run's citation list."""
    collector = runtime_citation_collector.get()
    if not isinstance(collector, list) or not chunks:
        return
    seen = {str(item.get("citation") or "") for item in collector}
    for raw in chunks:
        if not isinstance(raw, dict):
            continue
        if len(collector) >= 24:
            break
        doc_name = str(raw.get("doc_name") or "知识文档")
        chunk_index = int(raw.get("chunk_index", raw.get("index", 0)) or 0)
        citation = str(raw.get("citation") or f"[{doc_name}#{chunk_index}]")
        if citation in seen:
            continue
        seen.add(citation)
        collector.append(
            {
                "citation": citation,
                "doc_name": doc_name,
                "chunk_index": chunk_index,
                "title": str(raw.get("title") or ""),
                "content": str(raw.get("content") or "")[:1200],
                "score": raw.get("score"),
                "retrieval_mode": str(raw.get("retrieval_mode") or "bm25"),
                "doc_id": str(raw.get("doc_id") or ""),
                "kb_scope": str(raw.get("kb_scope") or "private"),
                "kb_id": str(raw.get("kb_id") or ""),
                "kb_name": str(raw.get("kb_name") or ""),
            }
        )


runtime_read_only_mode: ContextVar[bool] = ContextVar(
    "runtime_read_only_mode", default=False,
)


@contextmanager
def read_only_mode_scope(enabled: bool):
    """Enforce session read-only safety mode for the duration of a run."""
    token = runtime_read_only_mode.set(bool(enabled))
    try:
        yield
    finally:
        runtime_read_only_mode.reset(token)


def is_read_only_mode() -> bool:
    """Return True when the current run is locked in read-only safety mode."""
    return bool(runtime_read_only_mode.get())


VALID_BROWSER_BACKENDS = frozenset({"auto", "sandbox", "local"})

runtime_browser_backend: ContextVar[str] = ContextVar(
    "runtime_browser_backend", default="auto",
)


def _normalize_browser_backend(backend: str | None) -> str:
    clean = str(backend or "").strip().lower()
    return clean if clean in VALID_BROWSER_BACKENDS else "auto"


@contextmanager
def browser_backend_scope(backend: str | None):
    """Select effective browser backend ('auto' | 'sandbox' | 'local') for a run."""
    token = runtime_browser_backend.set(_normalize_browser_backend(backend))
    try:
        yield
    finally:
        runtime_browser_backend.reset(token)


def get_browser_backend() -> str:
    """Return normalized browser backend preference for the active run."""
    return _normalize_browser_backend(runtime_browser_backend.get())


@contextmanager
def openapi_env_pins(pins: dict[str, str] | None):
    """Pin specific OpenAPI service_id -> env_id mappings for the duration of a block."""
    if not pins:
        yield
        return
    current = dict(runtime_openapi_env_pins.get() or {})
    for k, v in pins.items():
        clean_k = str(k or "").strip().lower()
        clean_v = str(v or "").strip()
        if clean_k and clean_v:
            current[clean_k] = clean_v
    token = runtime_openapi_env_pins.set(current)
    try:
        yield
    finally:
        runtime_openapi_env_pins.reset(token)


@contextmanager
def capability_cancellation(cancelled: Callable[[], bool]):
    """Compose nested executor cancellation without exposing handles to code."""
    inherited = runtime_capability_cancelled.get()
    token = runtime_capability_cancelled.set(lambda: cancelled() or bool(inherited and inherited()))
    try:
        yield
    finally:
        runtime_capability_cancelled.reset(token)


def runtime_user_partition(user_id: str | None = None) -> str | None:
    """Return the shared filesystem partition rule for public BOT resources."""
    user_id = runtime_user_id.get() if user_id is None else str(user_id)
    scope = runtime_auth_scope.get()
    if user_id == "local" and not scope.issuer and not scope.tenant_id:
        return None
    identity = "\0".join((scope.issuer, scope.tenant_id, user_id))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
