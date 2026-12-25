"""Multi-agent concurrent collaboration: prefix cache gate, structured output
validation with single bounded retry, isolated delegation sessions, and batch fan-out.
"""

from .background import (
    BackgroundSubagentManager,
    BackgroundSubagentStore,
    background_subagent_manager,
    reset_background_subagent_schema_cache,
)
from .output_schema import (
    SchemaValidationResult,
    extract_json_payload,
    run_with_schema_retry,
    validate_structured_output,
)
from .prefix_gate import PrefixCacheGate
from .runtime import (
    DEFAULT_BATCH_CONCURRENCY,
    MAX_GLOBAL_CONCURRENT_SUBAGENTS,
    CollaborationLimiter,
    DelegationSessionStore,
    reset_delegation_session_schema_cache,
    run_delegation_batch,
)

__all__ = [
    "BackgroundSubagentManager",
    "BackgroundSubagentStore",
    "CollaborationLimiter",
    "DEFAULT_BATCH_CONCURRENCY",
    "DelegationSessionStore",
    "MAX_GLOBAL_CONCURRENT_SUBAGENTS",
    "PrefixCacheGate",
    "SchemaValidationResult",
    "background_subagent_manager",
    "extract_json_payload",
    "reset_background_subagent_schema_cache",
    "reset_delegation_session_schema_cache",
    "run_delegation_batch",
    "run_with_schema_retry",
    "validate_structured_output",
]
