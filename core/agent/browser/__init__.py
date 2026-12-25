"""Isolated Chromium + Playwright browser sandbox package."""

from .egress_proxy import BrowserEgressProxy
from .policy import (
    BrowserAccessError,
    BrowserPolicy,
    classify_browser_action_risk,
    validate_browser_url,
    wrap_untrusted_browser_content,
)
from .quarantine import DANGEROUS_EXTENSIONS, QuarantineError, QuarantineStore
from .session import BrowserSessionManager
from .tools import (
    BrowserClickTool,
    BrowserCloseTool,
    BrowserConsoleTool,
    BrowserDownloadTool,
    BrowserNetworkTool,
    BrowserOpenTool,
    BrowserRequestHelpTool,
    BrowserScreenshotTool,
    BrowserSnapshotTool,
    BrowserTypeTool,
    build_browser_tools,
)

__all__ = [
    "BrowserAccessError",
    "BrowserClickTool",
    "BrowserCloseTool",
    "BrowserConsoleTool",
    "BrowserDownloadTool",
    "BrowserEgressProxy",
    "BrowserNetworkTool",
    "BrowserOpenTool",
    "BrowserPolicy",
    "BrowserRequestHelpTool",
    "BrowserScreenshotTool",
    "BrowserSessionManager",
    "BrowserSnapshotTool",
    "BrowserTypeTool",
    "DANGEROUS_EXTENSIONS",
    "QuarantineError",
    "QuarantineStore",
    "build_browser_tools",
    "classify_browser_action_risk",
    "validate_browser_url",
    "wrap_untrusted_browser_content",
]
