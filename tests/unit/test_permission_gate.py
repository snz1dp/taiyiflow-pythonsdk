from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError
from types import MappingProxyType

import pytest

from taiyiagent import (
    BrowserPermissionMode,
    PermissionDecision,
    PermissionGate,
    PermissionHook,
    PermissionPolicy,
    PermissionResult,
    PermissionRule,
    PermissionRuleAction,
    PermissionSettings,
    TaiyiAgent,
    ToolCall,
    ToolCategory,
    ToolExecutionContext,
    ToolResult,
    WriteConfirmation,
)
from taiyiagent.plugins import PluginManager
from taiyiagent.security import extract_command
from taiyiagent.tools import ToolDispatcher
from taiyiagent.tools.dispatch import _confirmation_timeout_message
from taiyiagent.worker.approvals import WorkerApprovalHook
from taiyiagent.worker.config import ApprovalChannel


def call(name: str, command: object = None) -> ToolCall:
    arguments: dict[str, object] = {}
    if command is not None:
        arguments["command"] = command
    return ToolCall(id="tc-1", name=name, arguments=arguments)


def gate(
    policy: PermissionPolicy,
    *rules: PermissionRule,
    write_confirmation: WriteConfirmation = WriteConfirmation.CONFIRM,
    browser_permission_mode: BrowserPermissionMode = BrowserPermissionMode.ASK,
    category_policies: dict[ToolCategory, PermissionPolicy] | None = None,
) -> PermissionGate:
    return PermissionGate(
        PermissionSettings(
            policy=policy,
            rules=rules,
            write_confirmation=write_confirmation,
            browser_permission_mode=browser_permission_mode,
            category_policies=category_policies or {},
        )
    )


def rule(action: str, tool_name: str | None = None, prefix: str | None = None) -> PermissionRule:
    normalized = PermissionRule.of(action, tool_name, prefix)
    assert normalized is not None
    return normalized


# --- three-policy compatibility (defaults mirror PermissionPolicy) ---


def test_readonly_denies_mutating_allows_reads() -> None:
    g = gate(PermissionPolicy.READONLY)
    assert g.decide(call("shell", "ls")).decision is PermissionDecision.DENY
    assert g.decide(call("read_file")).decision is PermissionDecision.ALLOW
    assert g.decide(call("write_file")).decision is PermissionDecision.DENY


def test_confirm_asks_for_mutating_allows_reads() -> None:
    g = gate(PermissionPolicy.CONFIRM)
    assert g.decide(call("shell", "ls")).decision is PermissionDecision.ASK
    assert g.decide(call("read_file")).decision is PermissionDecision.ALLOW


def test_auto_allows_benign_but_guards_dangerous() -> None:
    g = gate(PermissionPolicy.AUTO)
    assert g.decide(call("shell", "ls -la")).decision is PermissionDecision.ALLOW
    sudo = g.decide(call("shell", "sudo ls"))
    assert sudo.decision is PermissionDecision.DENY
    assert sudo.reason and sudo.reason.strip()


# --- rule priority and matching ---


def test_deny_rule_beats_ask_and_allow_rules() -> None:
    g = gate(
        PermissionPolicy.AUTO,
        rule("allow", "shell"),
        rule("ask", "shell"),
        rule("deny", "shell"),
    )
    assert g.decide(call("shell", "ls")).decision is PermissionDecision.DENY


def test_ask_rule_beats_allow_rule() -> None:
    g = gate(PermissionPolicy.AUTO, rule("allow", "shell"), rule("ask", "shell"))
    assert g.decide(call("shell", "ls")).decision is PermissionDecision.ASK


def test_explicit_deny_applies_before_auto_allow() -> None:
    g = gate(PermissionPolicy.AUTO, rule("deny", "shell"))
    result = g.decide(call("shell", "ls"))
    assert result.decision is PermissionDecision.DENY
    assert result.reason is not None and "命中权限规则" in result.reason


def test_explicit_ask_applies_under_auto() -> None:
    g = gate(PermissionPolicy.AUTO, rule("ask", "shell"))
    assert g.decide(call("shell", "ls")).decision is PermissionDecision.ASK


def test_explicit_allow_bypasses_confirm_for_mutating_shell() -> None:
    g = gate(PermissionPolicy.CONFIRM, rule("allow", "shell"))
    assert g.decide(call("shell", "ls")).decision is PermissionDecision.ALLOW


def test_command_prefix_rule_matches_only_matching_commands() -> None:
    g = gate(PermissionPolicy.AUTO, rule("deny", None, "rm"))
    assert g.decide(call("shell", "rm -rf build")).decision is PermissionDecision.DENY
    assert g.decide(call("shell", "ls")).decision is PermissionDecision.ALLOW


def test_command_prefix_rule_requires_tool_name_when_both_set() -> None:
    g = gate(PermissionPolicy.AUTO, rule("deny", "shell", "git push"))
    assert g.decide(call("shell", "git push origin main")).decision is PermissionDecision.DENY
    assert g.decide(call("shell", "git status")).decision is PermissionDecision.ALLOW


def test_rule_normalization_drops_empty_and_defaults_unknown_action_to_ask() -> None:
    assert PermissionRule.of("allow", " ", None) is None
    normalized = PermissionRule.of("bogus", " Shell ", " RM ")
    assert normalized is not None
    assert normalized.action is PermissionRuleAction.ASK
    assert normalized.tool_name == "shell"
    assert normalized.command_prefix == "rm"


def test_prefix_rule_without_analysis_does_not_match() -> None:
    g = gate(PermissionPolicy.AUTO, rule("deny", None, "rm"))
    assert g.decide(call("write_file")).decision is PermissionDecision.ASK


def test_rule_deny_reason_truncates_long_commands() -> None:
    g = gate(PermissionPolicy.AUTO, rule("deny", "shell"))
    command = "echo " + "x" * 100
    result = g.decide(call("shell", command))
    assert result.reason == f'命令 "{command[:60]}…" 命中权限规则 (deny)'
    short = g.decide(call("shell", "ls"))
    assert short.reason == '命令 "ls" 命中权限规则 (deny)'
    no_command = g.decide(call("shell"))
    assert no_command.reason == "工具 shell 命中权限规则 (deny)"


# --- opaque commands ---


def test_opaque_command_under_auto_is_guarded_then_allowed() -> None:
    g = gate(PermissionPolicy.AUTO)
    assert g.decide(call("shell", "echo $(date)")).decision is PermissionDecision.ALLOW


def test_opaque_command_with_dangerous_candidate_is_denied_under_auto() -> None:
    g = gate(PermissionPolicy.AUTO)
    result = g.decide(call("shell", "sudo ls $(date)"))
    assert result.decision is PermissionDecision.DENY
    assert result.reason


def test_opaque_command_under_confirm_asks_with_reasons() -> None:
    g = gate(PermissionPolicy.CONFIRM)
    result = g.decide(call("shell", "echo $(date)"))
    assert result.decision is PermissionDecision.ASK
    assert result.reason is not None
    assert "命令无法完全解析" in result.reason
    assert "command-substitution" in result.reason


def test_opaque_beats_explicit_allow_under_confirm() -> None:
    g = gate(PermissionPolicy.CONFIRM, rule("allow", "shell"))
    assert g.decide(call("shell", "echo $(date)")).decision is PermissionDecision.ASK


def test_explicit_deny_beats_opaque_handling() -> None:
    g = gate(PermissionPolicy.AUTO, rule("deny", "shell"))
    assert g.decide(call("shell", "echo $(date)")).decision is PermissionDecision.DENY


# --- write confirmation ---


def test_write_confirmation_confirm_asks() -> None:
    g = gate(PermissionPolicy.AUTO)
    assert g.decide(call("file_edit")).decision is PermissionDecision.ASK
    assert g.decide(call("write_file")).decision is PermissionDecision.ASK
    assert g.decide(call("write_file")).reason == "写入操作需要用户确认 (write_file)"


def test_write_confirmation_direct_allows() -> None:
    g = gate(PermissionPolicy.AUTO, write_confirmation=WriteConfirmation.DIRECT)
    assert g.decide(call("file_edit")).decision is PermissionDecision.ALLOW


def test_write_confirmation_deny_rule_wins_over_direct() -> None:
    g = gate(
        PermissionPolicy.AUTO,
        rule("deny", "write_file"),
        write_confirmation=WriteConfirmation.DIRECT,
    )
    assert g.decide(call("write_file")).decision is PermissionDecision.DENY


def test_readonly_denies_write_before_write_confirmation() -> None:
    g = gate(PermissionPolicy.READONLY, write_confirmation=WriteConfirmation.DIRECT)
    result = g.decide(call("write_file"))
    assert result.decision is PermissionDecision.DENY
    assert result.reason is not None and "只读模式" in result.reason


# --- browser / computer branch ---


def test_browser_readonly_suffix_allowed_even_under_readonly() -> None:
    g = gate(PermissionPolicy.READONLY)
    assert g.decide(call("taiyiflow-in-chrome__read_text")).decision is PermissionDecision.ALLOW
    assert g.decide(call("taiyiflow-computer__screenshot")).decision is PermissionDecision.ALLOW


def test_readonly_denies_mutating_browser_tools() -> None:
    g = gate(PermissionPolicy.READONLY)
    result = g.decide(call("taiyiflow-in-chrome__click"))
    assert result.decision is PermissionDecision.DENY
    assert result.reason is not None and "只读模式" in result.reason


def test_browser_default_mode_asks() -> None:
    g = gate(PermissionPolicy.CONFIRM)
    assert g.decide(call("taiyiflow-in-chrome__click")).decision is PermissionDecision.ASK


def test_browser_skip_all_allows() -> None:
    g = gate(
        PermissionPolicy.CONFIRM,
        browser_permission_mode=BrowserPermissionMode.SKIP_ALL_PERMISSION_CHECKS,
    )
    assert g.decide(call("taiyiflow-in-chrome__click")).decision is PermissionDecision.ALLOW


def test_browser_follow_a_plan_depends_on_effective_policy() -> None:
    confirm_gate = gate(
        PermissionPolicy.CONFIRM, browser_permission_mode=BrowserPermissionMode.FOLLOW_A_PLAN
    )
    assert (
        confirm_gate.decide(call("taiyiflow-in-chrome__click")).decision is PermissionDecision.ASK
    )
    auto_gate = gate(
        PermissionPolicy.AUTO, browser_permission_mode=BrowserPermissionMode.FOLLOW_A_PLAN
    )
    assert auto_gate.decide(call("taiyiflow-in-chrome__click")).decision is PermissionDecision.ALLOW


def test_browser_category_override_feeds_follow_a_plan() -> None:
    g = gate(
        PermissionPolicy.AUTO,
        browser_permission_mode=BrowserPermissionMode.FOLLOW_A_PLAN,
        category_policies={ToolCategory.BROWSER: PermissionPolicy.CONFIRM},
    )
    assert g.decide(call("taiyiflow-in-chrome__click")).decision is PermissionDecision.ASK


def test_browser_deny_rule_wins_over_skip_all() -> None:
    g = gate(
        PermissionPolicy.AUTO,
        rule("deny", "taiyiflow-in-chrome__click"),
        browser_permission_mode=BrowserPermissionMode.SKIP_ALL_PERMISSION_CHECKS,
    )
    assert g.decide(call("taiyiflow-in-chrome__click")).decision is PermissionDecision.DENY


def test_browser_ask_rule_and_allow_rule() -> None:
    asking = gate(PermissionPolicy.AUTO, rule("ask", "taiyiflow-in-chrome__click"))
    assert asking.decide(call("taiyiflow-in-chrome__click")).decision is PermissionDecision.ASK
    allowing = gate(PermissionPolicy.CONFIRM, rule("allow", "taiyiflow-in-chrome__click"))
    assert allowing.decide(call("taiyiflow-in-chrome__click")).decision is PermissionDecision.ALLOW


# --- category policies ---


def test_shell_category_override_relaxes_readonly() -> None:
    g = gate(
        PermissionPolicy.READONLY, category_policies={ToolCategory.SHELL: PermissionPolicy.AUTO}
    )
    assert g.decide(call("shell", "ls")).decision is PermissionDecision.ALLOW
    assert g.decide(call("write_file")).decision is PermissionDecision.DENY


def test_file_category_override_tightens_auto() -> None:
    g = gate(
        PermissionPolicy.AUTO, category_policies={ToolCategory.FILE: PermissionPolicy.READONLY}
    )
    assert g.decide(call("write_file")).decision is PermissionDecision.DENY
    assert g.decide(call("shell", "ls")).decision is PermissionDecision.ALLOW


def test_category_mapping_covers_known_tools() -> None:
    assert ToolCategory.of("shell") is ToolCategory.SHELL
    assert ToolCategory.of("process_stop") is ToolCategory.SHELL
    assert ToolCategory.of("file_edit") is ToolCategory.FILE
    assert ToolCategory.of("taiyiflow-in-chrome__click") is ToolCategory.BROWSER
    assert ToolCategory.of("skill_fetch") is ToolCategory.SKILL
    assert ToolCategory.of("schedule_create") is ToolCategory.SCHEDULE
    assert ToolCategory.of("unknown_tool") is None
    assert ToolCategory.of(None) is None


def test_category_and_policy_from_key_parse() -> None:
    assert ToolCategory.from_key(" SHELL ") is ToolCategory.SHELL
    assert ToolCategory.from_key("bogus") is None
    assert ToolCategory.from_key(None) is None
    assert PermissionPolicy.from_key(" Auto ") is PermissionPolicy.AUTO
    assert PermissionPolicy.from_key("bogus") is None
    assert PermissionPolicy.from_key(None) is None
    assert WriteConfirmation.of(" DIRECT ") is WriteConfirmation.DIRECT
    assert WriteConfirmation.of("bogus") is WriteConfirmation.CONFIRM
    assert WriteConfirmation.of(None) is WriteConfirmation.CONFIRM
    assert BrowserPermissionMode.of("Follow_A_Plan") is BrowserPermissionMode.FOLLOW_A_PLAN
    assert (
        BrowserPermissionMode.of("skip_all_permission_checks")
        is BrowserPermissionMode.SKIP_ALL_PERMISSION_CHECKS
    )
    assert BrowserPermissionMode.of("bogus") is BrowserPermissionMode.ASK


# --- command extraction ---


def test_array_command_is_joined_for_analysis() -> None:
    g = gate(PermissionPolicy.AUTO)
    assert g.decide(call("shell", ["sudo", "ls"])).decision is PermissionDecision.DENY


def test_raw_command_fallback_is_analyzed() -> None:
    g = gate(PermissionPolicy.AUTO)
    tool_call = ToolCall(id="tc-1", name="shell", arguments={"raw_command": "sudo ls"})
    assert g.decide(tool_call).decision is PermissionDecision.DENY


def test_extract_command_semantics() -> None:
    assert extract_command(None) == ""
    assert extract_command("command text") == ""
    assert extract_command({}) == ""
    assert extract_command({"command": None, "raw_command": "ls"}) == "ls"
    assert extract_command({"command": None, "raw_command": None}) == ""
    assert extract_command({"command": 42}) == ""
    assert extract_command({"command": True}) == ""
    assert extract_command({"command": ["echo", 1, True, None, {}]}) == "echo 1 true null "
    assert extract_command({"command": "ls -la"}) == "ls -la"


def test_model_arguments_cannot_alter_rules() -> None:
    g = gate(PermissionPolicy.AUTO, rule("deny", "shell"))
    tool_call = ToolCall(
        id="tc-1",
        name="shell",
        arguments={
            "command": "ls",
            "permission_policy": "auto",
            "permission_rules": [{"action": "allow", "tool_name": "shell"}],
            "write_confirmation": "direct",
        },
    )
    assert g.decide(tool_call).decision is PermissionDecision.DENY


# --- tamper-proof immutability ---


def test_settings_are_immutable_and_defensively_copied() -> None:
    source = [rule("deny", "shell")]
    categories = {ToolCategory.SHELL: PermissionPolicy.AUTO}
    settings = PermissionSettings(
        policy=PermissionPolicy.AUTO, rules=source, category_policies=categories
    )
    source.clear()
    categories.clear()
    assert len(settings.rules) == 1
    assert settings.category_policies[ToolCategory.SHELL] is PermissionPolicy.AUTO
    with pytest.raises(FrozenInstanceError):
        settings.policy = PermissionPolicy.READONLY  # type: ignore[misc]
    with pytest.raises(TypeError):
        settings.category_policies[ToolCategory.FILE] = (  # type: ignore[index]
            PermissionPolicy.AUTO
        )
    assert isinstance(settings.category_policies, MappingProxyType)
    assert isinstance(settings.rules, tuple)


def test_settings_drop_none_rules() -> None:
    settings = PermissionSettings(rules=[rule("deny", "shell"), None])  # type: ignore[list-item]
    assert len(settings.rules) == 1


def test_defaults_are_readonly_confirm_ask() -> None:
    defaults = PermissionSettings()
    assert defaults.policy is PermissionPolicy.READONLY
    assert defaults.write_confirmation is WriteConfirmation.CONFIRM
    assert defaults.browser_permission_mode is BrowserPermissionMode.ASK
    assert defaults.rules == ()
    assert dict(defaults.category_policies) == {}
    assert PermissionGate().settings.policy is PermissionPolicy.READONLY


# --- dispatcher integration: deny reason reaches the model ---


def context() -> ToolExecutionContext:
    return ToolExecutionContext(session_id="s-1")


async def test_dispatcher_surfaces_guard_deny_reason() -> None:
    plugins = PluginManager()
    plugins.register("shell", lambda _context, tool_call: ToolResult.ok(tool_call.id, {}))
    dispatcher = ToolDispatcher(plugins, permission_hook=gate(PermissionPolicy.AUTO))
    result = await dispatcher.dispatch(context(), call("shell", "sudo ls"))
    assert not result.success
    assert result.error != "Permission denied by hook"
    assert result.error and result.error.strip()


async def test_dispatcher_keeps_legacy_deny_message_for_plain_hooks() -> None:
    class DenyHook(PermissionHook):
        async def on_permission(self, session_id: str, tool_call: ToolCall) -> PermissionDecision:
            return PermissionDecision.DENY

    plugins = PluginManager()
    plugins.register("shell", lambda _context, tool_call: ToolResult.ok(tool_call.id))
    dispatcher = ToolDispatcher(plugins, permission_hook=DenyHook())
    result = await dispatcher.dispatch(context(), call("shell", "ls"))
    assert not result.success
    assert result.error == "Permission denied by hook"


async def test_dispatcher_surfaces_rule_and_write_reasons() -> None:
    plugins = PluginManager()
    plugins.register("write_file", lambda _context, tool_call: ToolResult.ok(tool_call.id))
    dispatcher = ToolDispatcher(
        plugins,
        permission_hook=gate(PermissionPolicy.AUTO, rule("deny", "write_file")),
    )
    result = await dispatcher.dispatch(context(), call("write_file"))
    assert result.error == "工具 write_file 命中权限规则 (deny)"


async def test_gate_evaluate_and_on_permission_agree() -> None:
    g = gate(PermissionPolicy.AUTO)
    tool_call = call("shell", "sudo ls")
    evaluated = await g.evaluate("s-1", tool_call)
    assert evaluated.decision is PermissionDecision.DENY
    assert await g.on_permission("s-1", tool_call) is PermissionDecision.DENY
    allowed = await g.evaluate("s-1", call("read_file"))
    assert allowed == PermissionResult(PermissionDecision.ALLOW)


# --- approval timeout semantics (timeout != policy DENY) ---


def test_confirmation_timeout_message_formats() -> None:
    assert _confirmation_timeout_message("write_file", 300.0) == (
        "工具 write_file 的执行确认已超时（等待用户确认超过 300 秒），用户未及时响应。"
        "请尝试其他不需要用户确认的方案，或在用户在线时重新尝试。"
    )
    assert "超过 1 秒" in _confirmation_timeout_message("shell", 1.9)
    assert "超过 10 毫秒" in _confirmation_timeout_message("shell", 0.01)
    assert "超过 500 毫秒" in _confirmation_timeout_message("shell", 0.5)


async def test_approval_timeout_invalidates_pending_queue() -> None:
    plugins = PluginManager()
    plugins.register("write_file", lambda _context, tool_call: ToolResult.ok(tool_call.id))
    dispatcher = ToolDispatcher(
        plugins, permission_policy=PermissionPolicy.CONFIRM, permission_timeout=0.01
    )
    result = await dispatcher.dispatch(context(), call("write_file"))
    assert not result.success
    assert result.error is not None and "执行确认已超时" in result.error
    assert dispatcher.approvals.approve("tc-1") is False
    assert dispatcher.approvals.deny("tc-1") is False


async def test_zero_timeout_waits_indefinitely_until_approval() -> None:
    plugins = PluginManager()
    plugins.register("write_file", lambda _context, tool_call: ToolResult.ok(tool_call.id, "ok"))
    dispatcher = ToolDispatcher(
        plugins, permission_policy=PermissionPolicy.CONFIRM, permission_timeout=0
    )
    task = asyncio.create_task(dispatcher.dispatch(context(), call("write_file")))
    await asyncio.sleep(0.02)
    assert not task.done()
    assert dispatcher.approvals.approve("tc-1") is True
    result = await task
    assert result.success
    assert dispatcher.approvals.approve("tc-1") is False


async def test_hook_evaluation_timeout_uses_confirmation_message() -> None:
    class SlowHook(PermissionHook):
        async def evaluate(self, session_id: str, tool_call: ToolCall) -> PermissionResult:
            await asyncio.sleep(1)
            return PermissionResult(PermissionDecision.ALLOW)

    plugins = PluginManager()
    dispatcher = ToolDispatcher(plugins, permission_hook=SlowHook(), permission_timeout=0.01)
    result = await dispatcher.dispatch(context(), call("shell", "ls"))
    assert not result.success
    assert result.error is not None and "工具 shell 的执行确认已超时" in result.error


# --- agent wiring: gate replaces plain policy, explicit hook overrides gate ---


async def test_agent_gate_replaces_plain_policy() -> None:
    agent = TaiyiAgent(
        base_url="https://taiyi.test",
        api_key="test-key",
        client_id="client-test",
        permission_policy=PermissionPolicy.AUTO,
        permission_timeout=0.01,
        enable_builtin_tools=False,
    )
    try:
        assert agent.tools.permission_hook is agent.permission_gate
        agent.register_tool("write_file", lambda _context, tool_call: ToolResult.ok(tool_call.id))
        result = await agent.tools.dispatch(context(), call("write_file"))
        assert not result.success
        assert result.error is not None and "写入操作需要用户确认" not in result.error
        assert "执行确认已超时" in result.error
    finally:
        await agent.aclose()


async def test_agent_permission_settings_flow_into_gate() -> None:
    agent = TaiyiAgent(
        base_url="https://taiyi.test",
        api_key="test-key",
        client_id="client-test",
        permission_policy=PermissionPolicy.AUTO,
        permission_settings=PermissionSettings(
            policy=PermissionPolicy.AUTO, write_confirmation=WriteConfirmation.DIRECT
        ),
        enable_builtin_tools=False,
    )
    try:
        agent.register_tool("write_file", lambda _context, tool_call: ToolResult.ok(tool_call.id))
        result = await agent.tools.dispatch(context(), call("write_file"))
        assert result.success
    finally:
        await agent.aclose()


async def test_agent_explicit_permission_hook_overrides_gate() -> None:
    class Allow(PermissionHook):
        async def on_permission(self, session_id: str, tool_call: ToolCall) -> PermissionDecision:
            return PermissionDecision.ALLOW

    hook = Allow()
    agent = TaiyiAgent(
        base_url="https://taiyi.test",
        api_key="test-key",
        client_id="client-test",
        permission_policy=PermissionPolicy.READONLY,
        permission_hook=hook,
        enable_builtin_tools=False,
    )
    try:
        assert agent.tools.permission_hook is hook
        agent.register_tool("write_file", lambda _context, tool_call: ToolResult.ok(tool_call.id))
        result = await agent.tools.dispatch(context(), call("write_file"))
        assert result.success
    finally:
        await agent.aclose()


# --- worker approval hook: gate reasons, policy timeout, final-decision contract ---


async def test_worker_approval_hook_propagates_gate_reason() -> None:
    hook = WorkerApprovalHook(
        PermissionGate(PermissionSettings(policy=PermissionPolicy.AUTO)),
        ApprovalChannel.PLATFORM,
    )
    result = await hook.evaluate("s-1", call("shell", "sudo ls"))
    assert result.decision is PermissionDecision.DENY
    assert result.reason and "sudo" in result.reason
    assert await hook.on_permission("s-1", call("shell", "sudo ls")) is PermissionDecision.DENY


async def test_worker_approval_hook_policy_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    class NeverCompletes(PermissionHook):
        async def evaluate(self, session_id: str, tool_call: ToolCall) -> PermissionResult:
            await asyncio.sleep(10)
            return PermissionResult(PermissionDecision.ALLOW)

    monkeypatch.setattr("taiyiagent.worker.approvals._POLICY_EVALUATE_TIMEOUT", 0.01)
    hook = WorkerApprovalHook(NeverCompletes(), ApprovalChannel.PLATFORM)
    from taiyiagent.errors import ToolExecutionError

    with pytest.raises(ToolExecutionError, match="Permission policy evaluation timed out"):
        await hook.evaluate("s-1", call("shell", "ls"))


async def test_worker_approval_hook_requires_final_decision() -> None:
    class AskHandler(PermissionHook):
        async def evaluate(self, session_id: str, tool_call: ToolCall) -> PermissionResult:
            return PermissionResult(PermissionDecision.ASK)

    from taiyiagent.errors import ToolExecutionError

    hook = WorkerApprovalHook(
        PermissionPolicy.CONFIRM,
        ApprovalChannel.PLATFORM,
        approval_handler=AskHandler(),
    )
    with pytest.raises(ToolExecutionError, match="ALLOW or DENY"):
        await hook.evaluate("s-1", call("shell", "ls"))


async def test_worker_approval_hook_local_audit_receives_decision() -> None:
    class AllowHandler(PermissionHook):
        async def evaluate(self, session_id: str, tool_call: ToolCall) -> PermissionResult:
            return PermissionResult(PermissionDecision.ALLOW, "approved by operator")

    recorded: list[PermissionDecision] = []

    class Audit:
        def record(
            self, session_id: str, tool_call: ToolCall, decision: PermissionDecision
        ) -> None:
            recorded.append(decision)

    hook = WorkerApprovalHook(
        PermissionPolicy.CONFIRM,
        ApprovalChannel.LOCAL,
        approval_handler=AllowHandler(),
        approval_audit=Audit(),
    )
    result = await hook.evaluate("s-1", call("shell", "ls"))
    assert result.decision is PermissionDecision.ALLOW
    assert result.reason == "approved by operator"
    assert recorded == [PermissionDecision.ALLOW]


# --- H1: READONLY fail-closed whitelist (cross-SDK proposal, decisions D1-A / D3-A) ---


@pytest.mark.parametrize(
    "name",
    ["c_myserver_any_tool", "custom_write_tool", "run_subtask", "totally_unknown"],
)
def test_readonly_denies_unclassified_tools(name: str) -> None:
    g = gate(PermissionPolicy.READONLY)
    result = g.decide(call(name))
    assert result.decision is PermissionDecision.DENY
    assert result.reason is not None and "只读" in result.reason


@pytest.mark.parametrize(
    "name",
    [
        "read_file",
        "glob_files",
        "search_files",
        "list_files",
        "search",
        "grep",
        "task_list",
        "task_output",
        "process_list",
        "process_output",
        "ask_user",
        "skill_list",
        "skill_fetch",
        "image_understanding",
        "audio_understanding",
        "video_understanding",
        "schedule_list",
        "schedule_runs",
        "session_context",
    ],
)
def test_readonly_allows_every_whitelisted_tool(name: str) -> None:
    assert gate(PermissionPolicy.READONLY).decide(call(name)).decision is PermissionDecision.ALLOW


def test_readonly_allow_rule_exempts_unclassified_tool() -> None:
    g = gate(PermissionPolicy.READONLY, rule("allow", "c_myserver_any_tool"))
    assert g.decide(call("c_myserver_any_tool")).decision is PermissionDecision.ALLOW
    # other unclassified tools stay denied
    assert g.decide(call("custom_write_tool")).decision is PermissionDecision.DENY


def test_readonly_deny_and_ask_rules_still_win_for_whitelisted_tools() -> None:
    denied = gate(PermissionPolicy.READONLY, rule("deny", "read_file"))
    assert denied.decide(call("read_file")).decision is PermissionDecision.DENY
    asking = gate(PermissionPolicy.READONLY, rule("ask", "read_file"))
    assert asking.decide(call("read_file")).decision is PermissionDecision.ASK


def test_confirm_and_auto_keep_blacklist_semantics_for_unclassified_tools() -> None:
    assert (
        gate(PermissionPolicy.CONFIRM).decide(call("custom_write_tool")).decision
        is PermissionDecision.ALLOW
    )
    assert (
        gate(PermissionPolicy.AUTO).decide(call("custom_write_tool")).decision
        is PermissionDecision.ALLOW
    )
    # run_subtask joined MUTATING_TOOLS: CONFIRM now asks
    assert (
        gate(PermissionPolicy.CONFIRM).decide(call("run_subtask")).decision
        is PermissionDecision.ASK
    )


def test_readonly_category_override_still_relaxes_whitelisted_denials() -> None:
    g = gate(
        PermissionPolicy.READONLY, category_policies={ToolCategory.SHELL: PermissionPolicy.AUTO}
    )
    assert g.decide(call("shell", "ls")).decision is PermissionDecision.ALLOW
    assert g.decide(call("custom_write_tool")).decision is PermissionDecision.DENY


def test_plain_readonly_policy_decide_is_fail_closed() -> None:
    assert PermissionPolicy.READONLY.decide(call("c_myserver_any_tool")) is PermissionDecision.DENY
    assert PermissionPolicy.READONLY.decide(call("run_subtask")) is PermissionDecision.DENY
    assert PermissionPolicy.READONLY.decide(call("read_file")) is PermissionDecision.ALLOW


def test_auto_guard_denies_indirect_execution_end_to_end() -> None:
    g = gate(PermissionPolicy.AUTO)
    for command in (
        "find . -name '*.py' -exec rm -rf / {} +",
        "find / -delete",
        "git -c alias.x='!rm -rf /' x",
    ):
        result = g.decide(call("shell", command))
        assert result.decision is PermissionDecision.DENY, command
        assert result.reason
    assert g.decide(call("shell", "find . -name '*.py'")).decision is PermissionDecision.ALLOW
    assert (
        g.decide(call("shell", "git -c color.ui=always status")).decision
        is PermissionDecision.ALLOW
    )


# --- wrappers, inline assignments and analysis budget (Electron 574fb275 parity) ---


def test_auto_guard_denies_wrapped_dangerous_commands_end_to_end() -> None:
    g = gate(PermissionPolicy.AUTO)
    for command in (
        "FOO=bar rm -rf /",
        "find . | xargs rm -rf ~",
        "timeout 5 rm -rf /",
        "busybox find . -exec rm {} +",
        "git config --global core.pager evil",
        "GIT_CONFIG_COUNT=1 git x",
    ):
        result = g.decide(call("shell", command))
        assert result.decision is PermissionDecision.DENY, command
        assert result.reason
    structured = ToolCall(
        id="tc-1", name="shell", arguments={"command": "xargs", "args": ["rm", "-rf", "~"]}
    )
    assert g.decide(structured).decision is PermissionDecision.DENY
    assert (
        g.decide(call("shell", "git ls-files --deleted | xargs rm")).decision
        is PermissionDecision.ALLOW
    )


def test_confirm_asks_for_wrapped_dangerous_commands() -> None:
    g = gate(PermissionPolicy.CONFIRM)
    assert g.decide(call("shell", "xargs rm -rf ~")).decision is PermissionDecision.ASK


def test_inline_assignment_does_not_occupy_command_position_for_rules() -> None:
    g = gate(PermissionPolicy.CONFIRM, rule("deny", None, "git push"))
    assert (
        g.decide(call("shell", "GIT_DIR=/tmp/x git push origin main")).decision
        is PermissionDecision.DENY
    )
    assert g.decide(call("shell", "GIT_DIR=/tmp/x git status")).decision is PermissionDecision.ASK


def test_auto_denies_command_still_exhausted_after_raised_budget() -> None:
    g = gate(PermissionPolicy.AUTO)
    padding = "; ".join(f"echo {index}" for index in range(70))
    dangerous = g.decide(call("shell", f"{padding}; rm -rf /"))
    assert dangerous.decision is PermissionDecision.DENY
    harmless = g.decide(call("shell", f"{padding}; ls"))
    assert harmless.decision is PermissionDecision.ALLOW
    exhausted = g.decide(call("shell", f"{'; '.join(['echo'] * 17000)}; ls"))
    assert exhausted.decision is PermissionDecision.DENY
    assert exhausted.reason and "无法完整进行安全检查" in exhausted.reason


def test_structured_args_beyond_candidate_budget_are_reanalysed_for_the_guard() -> None:
    g = gate(PermissionPolicy.AUTO)
    tool_call = ToolCall(
        id="tc-1", name="shell", arguments={"command": "xargs", "args": ["xargs"] * 200 + ["sudo"]}
    )
    assert g.decide(tool_call).decision is PermissionDecision.DENY


# --- credential-path hard deny before confirmation (CONFIRM mode, aligned with Electron) ---


def test_confirm_denies_sensitive_read_before_confirmation() -> None:
    g = gate(PermissionPolicy.CONFIRM)
    result = g.decide(call("shell", "cat ~/.ssh/id_rsa"))
    assert result.decision is PermissionDecision.DENY
    assert result.reason and "用户确认也无法放行" in result.reason


def test_confirm_denies_sensitive_write_before_confirmation() -> None:
    # 可执行名清单（tee/cp）与重定向写入两条通路都硬拒绝，与 AUTO 档口径一致
    g = gate(PermissionPolicy.CONFIRM)
    assert g.decide(call("shell", "tee ~/.zshrc < payload")).decision is PermissionDecision.DENY


def test_confirm_denies_redirect_write_to_sensitive_path_before_confirmation() -> None:
    # echo 重定向写凭据路径：CONFIRM 下用户确认也不能放行
    g = gate(PermissionPolicy.CONFIRM)
    result = g.decide(call("shell", "echo evil >> ~/.zshrc"))
    assert result.decision is PermissionDecision.DENY
    assert result.reason and "用户确认也无法放行" in result.reason


def test_confirm_denies_sensitive_read_even_for_non_mutating_command() -> None:
    # ls 非变更命令在 CONFIRM 下原本直接 ALLOW，凭据路径同样必须硬拒绝
    g = gate(PermissionPolicy.CONFIRM)
    assert g.decide(call("shell", "ls ~/.ssh/")).decision is PermissionDecision.DENY


def test_confirm_denies_sensitive_path_in_wrapped_command() -> None:
    # 包装命令（bash -c）展开后仍命中敏感路径，CONFIRM 下同样硬拒绝
    g = gate(PermissionPolicy.CONFIRM)
    result = g.decide(call("shell", "bash -c 'cat ~/.ssh/id_rsa'"))
    assert result.decision is PermissionDecision.DENY


def test_confirm_allow_rule_remains_admin_escape_hatch_for_sensitive_paths() -> None:
    # 显式 allow 规则是管理员豁免通道，保持可绕过（与既有 allow 语义一致）
    g = gate(PermissionPolicy.CONFIRM, rule("allow", "shell"))
    assert g.decide(call("shell", "cat ~/.ssh/id_rsa")).decision is PermissionDecision.ALLOW


def test_confirm_benign_commands_keep_asking() -> None:
    g = gate(PermissionPolicy.CONFIRM)
    assert g.decide(call("shell", "cat README.md")).decision is PermissionDecision.ASK
    assert g.decide(call("shell", "ls -la")).decision is PermissionDecision.ASK


def test_auto_sensitive_deny_message_unchanged() -> None:
    # AUTO 档守卫文案与行为保持不变
    g = gate(PermissionPolicy.AUTO)
    result = g.decide(call("shell", "cat ~/.ssh/id_rsa"))
    assert result.decision is PermissionDecision.DENY
    assert result.reason and "当前为自动模式" in result.reason
