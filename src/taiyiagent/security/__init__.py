"""Static command security analysis and fine-grained permission gating."""

from .command_guard import MAX_DYNAMIC_NESTING, OVERFLOW_ANALYSIS_LIMITS, guard
from .gate import PermissionGate, analyze_command_arguments, extract_command
from .permission import (
    BrowserPermissionMode,
    PermissionRule,
    PermissionRuleAction,
    PermissionSettings,
    ToolCategory,
    WriteConfirmation,
)
from .shell_analysis import (
    MAX_CANDIDATES,
    MAX_DEPTH,
    MAX_INPUT_LENGTH,
    AnalysisLimits,
    AnalysisResult,
    Candidate,
    analyze,
    executable_base,
    matches_command_prefix,
)

__all__ = [
    "MAX_CANDIDATES",
    "MAX_DEPTH",
    "MAX_DYNAMIC_NESTING",
    "MAX_INPUT_LENGTH",
    "OVERFLOW_ANALYSIS_LIMITS",
    "AnalysisLimits",
    "AnalysisResult",
    "BrowserPermissionMode",
    "Candidate",
    "PermissionGate",
    "PermissionRule",
    "PermissionRuleAction",
    "PermissionSettings",
    "ToolCategory",
    "WriteConfirmation",
    "analyze",
    "executable_base",
    "analyze_command_arguments",
    "extract_command",
    "guard",
    "matches_command_prefix",
]
