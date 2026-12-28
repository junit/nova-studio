"""Deterministic tool-output clearing, safe cut-point selection, file-ops ledger,
identifier gap verification, and prompt-cache economics.
"""

from .cache_economics import (
    MIN_KEEP_ALIVE_CACHED_TOKENS,
    should_keep_cache_warm,
    summarize_run_cache_economics,
)
from .cutpoint import (
    CutPointDecision,
    is_safe_cut_point,
    select_cut_point,
)
from .fileops import (
    MAX_TRACKED_FILES,
    FileOpsLedger,
    extract_file_ops_from_rounds,
    render_file_ops_xml,
)
from .gap_check import (
    MAX_IDENTIFIERS,
    CompactionGapReport,
    build_degraded_archive,
    check_summary_gaps,
    extract_critical_identifiers,
    repair_summary_with_gaps,
)
from .memory_flush import (
    DEFAULT_MAX_FLUSH_CHARS,
    MemoryFlushResult,
    PreCompactionMemoryFlusher,
    build_pre_compaction_snapshot,
)
from .prepare import (
    compute_summarizer_input_budget,
    fit_summarizer_input,
    split_turn_prefix,
)
from .tool_clear import (
    CLEARED_PLACEHOLDER,
    KEEP_LAST_TOOL_RESULTS,
    MAX_PROTECTED_TOKENS,
    MIN_CLEARABLE_CHARS,
    MIN_SAVED_TOKENS,
    ToolClearResult,
    clear_old_tool_outputs,
)

__all__ = [
    "CLEARED_PLACEHOLDER",
    "CompactionGapReport",
    "CutPointDecision",
    "DEFAULT_MAX_FLUSH_CHARS",
    "FileOpsLedger",
    "KEEP_LAST_TOOL_RESULTS",
    "MAX_IDENTIFIERS",
    "MAX_PROTECTED_TOKENS",
    "MAX_TRACKED_FILES",
    "MIN_CLEARABLE_CHARS",
    "MIN_KEEP_ALIVE_CACHED_TOKENS",
    "MIN_SAVED_TOKENS",
    "MemoryFlushResult",
    "PreCompactionMemoryFlusher",
    "ToolClearResult",
    "build_degraded_archive",
    "build_pre_compaction_snapshot",
    "check_summary_gaps",
    "clear_old_tool_outputs",
    "compute_summarizer_input_budget",
    "extract_critical_identifiers",
    "extract_file_ops_from_rounds",
    "fit_summarizer_input",
    "is_safe_cut_point",
    "render_file_ops_xml",
    "repair_summary_with_gaps",
    "select_cut_point",
    "should_keep_cache_warm",
    "split_turn_prefix",
    "summarize_run_cache_economics",
]
