"""Fine-grained permission decision engine aligned with the Java SDK PermissionGate.

READONLY is fail-closed (cross-SDK proposal H1, decision D1-A): tools outside
PermissionPolicy.READONLY_TOOLS are denied unless an explicit allow rule matches
(decision D3-A: the whitelist DENY sits after rule matching so allow rules exempt).
CONFIRM and ask/plan filtering keep the is_mutating blacklist semantics.

Documented deviations from taiyiflow-electron security.js:
- no "unclassified → confirm" bucket outside READONLY; CONFIRM classification reuses
  PermissionPolicy.is_mutating (non-mutating → allow);
- READONLY also denies mutating browser/computer tools (stricter than Electron);
- the dangerous-command guard always applies (no sandbox-off networkDownload exemption);
- skill_fetch review policy is not ported; skill supply has its own risk gating.
"""

from __future__ import annotations

from typing import Any

from ..hooks import PermissionDecision, PermissionHook, PermissionPolicy, PermissionResult
from ..models import ToolCall
from .command_guard import OVERFLOW_ANALYSIS_LIMITS, guard, guard_loader_env, guard_sensitive_paths
from .permission import (
    BrowserPermissionMode,
    PermissionRule,
    PermissionRuleAction,
    PermissionSettings,
    ToolCategory,
    WriteConfirmation,
)
from .shell_analysis import AnalysisLimits, AnalysisResult, analyze, matches_command_prefix

_BROWSER_PREFIX = "taiyiflow-in-chrome__"
_COMPUTER_PREFIX = "taiyiflow-computer__"


class PermissionGate(PermissionHook):
    def __init__(self, settings: PermissionSettings | None = None) -> None:
        self._settings = settings if settings is not None else PermissionSettings()

    @property
    def settings(self) -> PermissionSettings:
        return self._settings

    async def on_permission(self, session_id: str, tool_call: ToolCall) -> PermissionDecision:
        return self.decide(tool_call).decision

    async def evaluate(self, session_id: str, tool_call: ToolCall) -> PermissionResult:
        return self.decide(tool_call)

    def decide(self, tool_call: ToolCall) -> PermissionResult:
        name = tool_call.name or ""
        lower_name = name.lower()
        mutating = PermissionPolicy.is_mutating(name)
        command = extract_command(tool_call.arguments)
        analysis = analyze_command_arguments(tool_call.arguments)

        def overflow() -> AnalysisResult | None:
            # Guard-only re-analysis with the raised budget, for commands whose default-budget
            # analysis was cut short; the gate decision keeps the default-budget opaque flag.
            return analyze_command_arguments(tool_call.arguments, limits=OVERFLOW_ANALYSIS_LIMITS)

        matched = self._match_rules(lower_name, analysis)

        if name.startswith(_BROWSER_PREFIX) or name.startswith(_COMPUTER_PREFIX):
            return self._decide_browser(name, mutating, matched)

        effective = self._effective_policy(name)
        readonly_blocked = effective is PermissionPolicy.READONLY and not (
            PermissionPolicy.is_read_only(name)
        )
        if readonly_blocked and mutating:
            return PermissionResult(PermissionDecision.DENY, f"只读模式禁止执行该工具 ({name})")

        if lower_name in {"file_edit", "write_file"}:
            if matched is PermissionRuleAction.DENY:
                return PermissionResult(PermissionDecision.DENY, f"工具 {name} 命中权限规则 (deny)")
            if self._settings.write_confirmation is WriteConfirmation.DIRECT:
                return PermissionResult(PermissionDecision.ALLOW)
            return PermissionResult(PermissionDecision.ASK, f"写入操作需要用户确认 ({name})")

        if matched is PermissionRuleAction.DENY:
            return PermissionResult(
                PermissionDecision.DENY, _rule_deny_reason(name, command, analysis)
            )
        if matched is PermissionRuleAction.ASK:
            return PermissionResult(PermissionDecision.ASK, "命中权限规则 (ask)")

        if analysis is not None and analysis.opaque:
            if effective is PermissionPolicy.AUTO:
                message = guard(command, analysis, reanalyze=overflow) or guard_loader_env(
                    _explicit_env(tool_call.arguments)
                )
                return (
                    PermissionResult(PermissionDecision.DENY, message)
                    if message is not None
                    else PermissionResult(PermissionDecision.ALLOW)
                )
            # 凭据类敏感路径在确认前硬拒绝：用户确认也不能放行（对齐 Electron security.js）
            sensitive = guard_sensitive_paths(command, analysis)
            if sensitive is not None:
                return PermissionResult(PermissionDecision.DENY, sensitive)
            reasons = ", ".join(analysis.reasons)
            return PermissionResult(
                PermissionDecision.ASK, f"命令无法完全解析 ({reasons})，需确认未覆盖的命令规则"
            )

        if matched is PermissionRuleAction.ALLOW:
            return PermissionResult(PermissionDecision.ALLOW)

        if readonly_blocked:
            # H1/D3-A: unclassified tools are denied under READONLY after rule matching,
            # so an explicit allow rule remains the escape hatch.
            return PermissionResult(
                PermissionDecision.DENY,
                f"只读模式仅允许白名单内的只读工具 ({name})，可通过显式 allow 规则豁免",
            )

        if effective is PermissionPolicy.AUTO:
            message = guard(command, analysis, reanalyze=overflow) if analysis is not None else None
            if message is None:
                message = guard_loader_env(_explicit_env(tool_call.arguments))
            if message is not None:
                return PermissionResult(PermissionDecision.DENY, message)
            return PermissionResult(PermissionDecision.ALLOW)
        # CONFIRM 档：凭据类敏感路径在确认前硬拒绝（显式 allow 规则已在上方豁免）
        sensitive = guard_sensitive_paths(command, analysis)
        if sensitive is not None:
            return PermissionResult(PermissionDecision.DENY, sensitive)
        if not mutating:
            return PermissionResult(PermissionDecision.ALLOW)
        return PermissionResult(PermissionDecision.ASK)

    def _decide_browser(
        self,
        name: str,
        mutating: bool,
        matched: PermissionRuleAction | None,
    ) -> PermissionResult:
        if matched is PermissionRuleAction.DENY:
            return PermissionResult(PermissionDecision.DENY, f"工具 {name} 命中权限规则 (deny)")
        if matched is PermissionRuleAction.ASK:
            return PermissionResult(PermissionDecision.ASK, "命中权限规则 (ask)")
        if not mutating:
            return PermissionResult(PermissionDecision.ALLOW)
        effective = self._settings.category_policies.get(
            ToolCategory.BROWSER, self._settings.policy
        )
        if effective is PermissionPolicy.READONLY:
            return PermissionResult(PermissionDecision.DENY, f"只读模式禁止执行该工具 ({name})")
        if matched is PermissionRuleAction.ALLOW:
            return PermissionResult(PermissionDecision.ALLOW)
        mode = self._settings.browser_permission_mode
        if mode is BrowserPermissionMode.SKIP_ALL_PERMISSION_CHECKS:
            return PermissionResult(PermissionDecision.ALLOW)
        if mode is BrowserPermissionMode.FOLLOW_A_PLAN:
            return (
                PermissionResult(PermissionDecision.ASK)
                if effective is PermissionPolicy.CONFIRM
                else PermissionResult(PermissionDecision.ALLOW)
            )
        return PermissionResult(PermissionDecision.ASK)

    def _effective_policy(self, tool_name: str) -> PermissionPolicy:
        category = ToolCategory.of(tool_name)
        if category is None:
            return self._settings.policy
        return self._settings.category_policies.get(category, self._settings.policy)

    def _match_rules(
        self, lower_name: str, analysis: AnalysisResult | None
    ) -> PermissionRuleAction | None:
        best: PermissionRuleAction | None = None
        for rule in self._settings.rules:
            if not _rule_matches(rule, lower_name, analysis):
                continue
            if rule.action is PermissionRuleAction.DENY:
                return PermissionRuleAction.DENY
            if rule.action is PermissionRuleAction.ASK or best is None:
                best = rule.action
        return best


def _rule_matches(rule: PermissionRule, lower_name: str, analysis: AnalysisResult | None) -> bool:
    if rule.tool_name and rule.tool_name != lower_name:
        return False
    if rule.command_prefix:
        if analysis is None:
            return False
        if not any(
            matches_command_prefix(candidate, rule.command_prefix)
            for candidate in analysis.candidates
        ):
            return False
    return True


def _rule_deny_reason(name: str, command: str, analysis: AnalysisResult | None) -> str:
    if analysis is not None and command.strip():
        display = command[:60] + "…" if len(command) > 60 else command
        return f'命令 "{display}" 命中权限规则 (deny)'
    return f"工具 {name} 命中权限规则 (deny)"


def extract_command(arguments: Any) -> str:
    """Extract the shell command text from tool arguments (command, then raw_command);
    arrays are joined with spaces using JSON asText scalar semantics."""
    if not isinstance(arguments, dict):
        return ""
    command = arguments.get("command")
    if command is None:
        command = arguments.get("raw_command")
    if command is None:
        return ""
    if isinstance(command, str):
        return command
    if isinstance(command, list | tuple):
        return " ".join(_as_text(item) for item in command)
    return ""


def analyze_command_arguments(
    arguments: Any, limits: AnalysisLimits | None = None
) -> AnalysisResult | None:
    """Analyze shell tool arguments, preferring the structured ``command + args``
    form (Phase 18.2) so argv literals are never re-tokenized as shell text.
    Falls back to raw command text analysis for the string form."""
    if isinstance(arguments, dict):
        command = arguments.get("command")
        raw_args = arguments.get("args")
        if (
            isinstance(command, str)
            and command.strip()
            and isinstance(raw_args, list)
            and raw_args
            and all(isinstance(item, str) for item in raw_args)
        ):
            return analyze(structured_command=command, structured_args=raw_args, limits=limits)
    command = extract_command(arguments)
    return analyze(command, limits=limits) if command.strip() else None


def _explicit_env(arguments: Any) -> Any:
    """The caller-supplied env mapping of shell-style tools (Phase 18.2)."""
    if isinstance(arguments, dict):
        return arguments.get("env")
    return None


def _as_text(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, int | float):
        return str(value)
    return ""
