"""Phase 18.2 follow-up: AUTO-mode loader-env injection guard (Electron parity).

The explicit ``env`` argument of shell_exec reintroduces the LD_PRELOAD /
NODE_OPTIONS class injection surface, so guard_loader_env must deny it under
AUTO while CONFIRM keeps the ASK path.
"""

from __future__ import annotations

import pytest

from taiyiagent import PermissionDecision, PermissionPolicy, ToolCall
from taiyiagent.security.command_guard import guard_loader_env
from taiyiagent.security.gate import PermissionGate
from taiyiagent.security.permission import PermissionSettings


def shell_call(env: dict[str, str] | None = None, **extra: object) -> ToolCall:
    arguments: dict[str, object] = {"command": "ls", "args": ["-la"], **extra}
    if env is not None:
        arguments["env"] = env
    return ToolCall(id="1", name="shell_exec", arguments=arguments)


def test_guard_loader_env_matrix() -> None:
    for key in (
        "LD_PRELOAD",
        "ld_library_path",
        "DYLD_INSERT_LIBRARIES",
        "NODE_OPTIONS",
        "node_path",
        "PYTHONPATH",
        "pythonstartup",
        "PERL5OPT",
        "RUBYOPT",
        "BASH_ENV",
        "GIT_CONFIG_PARAMETERS",
        "git_config_count",
        "GIT_SSH_COMMAND",
        # git's own execution-class variables and editor/pager selectors (shared with the
        # command-line VAR=value path; matrix aligned with Electron 574fb275)
        "GIT_CONFIG_KEY_0",
        "GIT_CONFIG_VALUE_0",
        "GIT_SSH",
        "GIT_PAGER",
        "PAGER",
        "GIT_EDITOR",
        "GIT_SEQUENCE_EDITOR",
        "GIT_EXTERNAL_DIFF",
        "EDITOR",
        "VISUAL",
    ):
        assert guard_loader_env({key: "x"}) is not None, key
        message = guard_loader_env({key: "x"})
        assert message is not None and key in message
    assert guard_loader_env({"PATH": "/usr/bin", "LANG": "zh_CN.UTF-8"}) is None
    assert guard_loader_env({}) is None
    assert guard_loader_env(None) is None
    assert guard_loader_env("not-a-dict") is None


def test_auto_denies_loader_env() -> None:
    gate = PermissionGate(PermissionSettings(policy=PermissionPolicy.AUTO))
    result = gate.decide(shell_call({"LD_PRELOAD": "/nonexistent/evil.so"}))
    assert result.decision is PermissionDecision.DENY
    assert "加载器" in (result.reason or "")


def test_auto_denies_loader_env_even_for_allow_ruled_command() -> None:
    gate = PermissionGate(PermissionSettings(policy=PermissionPolicy.AUTO))
    # Benign command, malicious env: still denied under AUTO.
    result = gate.decide(shell_call({"NODE_OPTIONS": "--require /nonexistent/evil.js"}))
    assert result.decision is PermissionDecision.DENY


def test_auto_allows_benign_env() -> None:
    gate = PermissionGate(PermissionSettings(policy=PermissionPolicy.AUTO))
    result = gate.decide(shell_call({"MY_FLAG": "1"}))
    assert result.decision is PermissionDecision.ALLOW


def test_confirm_asks_instead_of_denying_loader_env() -> None:
    gate = PermissionGate(PermissionSettings(policy=PermissionPolicy.CONFIRM))
    result = gate.decide(shell_call({"LD_PRELOAD": "/nonexistent/evil.so"}))
    assert result.decision is PermissionDecision.ASK


@pytest.mark.parametrize("policy", [PermissionPolicy.AUTO])
def test_loader_env_guard_applies_to_opaque_commands(policy: PermissionPolicy) -> None:
    gate = PermissionGate(PermissionSettings(policy=policy))
    result = gate.decide(
        ToolCall(
            id="1",
            name="shell_exec",
            arguments={"command": "ls $TARGET", "env": {"PYTHONSTARTUP": "/nonexistent/x.py"}},
        )
    )
    assert result.decision is PermissionDecision.DENY
