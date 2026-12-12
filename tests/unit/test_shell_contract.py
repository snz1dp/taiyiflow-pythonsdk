"""Phase 18.2: shell_exec structured args, env, stdin, per-call timeout,
workingDirectory alias and task_delete/task_cleanup separation (Q19=A)."""

from __future__ import annotations

import asyncio
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from taiyiagent import ToolCall, ToolExecutionContext
from taiyiagent.plugins import PluginManager, ShellPlugin
from taiyiagent.plugins.runtime import (
    UserInteractionRequest,
    UserInteractionResponse,
)


def call(call_id: str, name: str = "shell_exec", **arguments: object) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments)


def context(session_id: str = "session") -> ToolExecutionContext:
    return ToolExecutionContext(session_id=session_id)


@pytest.mark.asyncio
async def test_structured_args_are_literals_not_shell_text(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    script = "import sys; print(sys.argv[1])"
    literal = "a b; echo injected && rm -rf /"
    result = await plugin.execute(
        context(),
        call("1", command=sys.executable, args=["-c", script, literal]),
    )
    assert result.success
    assert result.result["output"].strip() == literal
    assert result.result["exitCode"] == 0


@pytest.mark.asyncio
async def test_structured_args_take_priority_over_command_string(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    # command carries extra shell-style tokens; with args present they are ignored.
    result = await plugin.execute(
        context(),
        call(
            "1",
            command=f"{sys.executable} --ignored",
            args=["-c", "print('structured')"],
        ),
    )
    # argv[0] is the verbatim command string, which is not a real executable here.
    assert not result.success


@pytest.mark.asyncio
async def test_invalid_args_shape_rejected(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    result = await plugin.execute(context(), call("1", command=sys.executable, args=["-c", 42]))
    assert not result.success
    assert "args" in (result.error or "")


@pytest.mark.asyncio
async def test_env_merge_and_invalid_env(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    script = "import os; print(os.environ['TAIYI_TEST_VAR']); print('PATH' in os.environ)"
    result = await plugin.execute(
        context(),
        call(
            "1",
            command=sys.executable,
            args=["-c", script],
            env={"TAIYI_TEST_VAR": "custom-value"},
        ),
    )
    assert result.success
    assert result.result["output"].splitlines() == ["custom-value", "True"]
    invalid = await plugin.execute(
        context(), call("2", command=sys.executable, args=["-c", "pass"], env={"A=B": "x"})
    )
    assert not invalid.success


@pytest.mark.asyncio
async def test_stdin_is_delivered_to_foreground_process(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    result = await plugin.execute(
        context(),
        call(
            "1",
            command=sys.executable,
            args=["-c", "import sys; print(sys.stdin.read().strip().upper())"],
            stdin="hello stdin",
        ),
    )
    assert result.success
    assert result.result["output"].strip() == "HELLO STDIN"


@pytest.mark.asyncio
async def test_stdin_and_stdin_prompt_are_mutually_exclusive(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    result = await plugin.execute(
        context(),
        call("1", command=sys.executable, args=["-c", "pass"], stdin="x", stdinPrompt="y"),
    )
    assert not result.success


@pytest.mark.asyncio
async def test_stdin_prompt_without_handler_fails_closed(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    result = await plugin.execute(
        context(),
        call("1", command=sys.executable, args=["-c", "pass"], stdinPrompt="需要输入"),
    )
    assert not result.success
    assert "interaction handler" in (result.error or "")


class _PromptHandler:
    def __init__(self, answer: str, *, cancelled: bool = False) -> None:
        self.answer = answer
        self.cancelled = cancelled
        self.requests: list[UserInteractionRequest] = []

    async def ask(
        self, request: UserInteractionRequest, cancellation_requested: Callable[[], bool]
    ) -> UserInteractionResponse:
        self.requests.append(request)
        return UserInteractionResponse(answers={"stdin": (self.answer,)}, cancelled=self.cancelled)


@pytest.mark.asyncio
async def test_stdin_prompt_collects_via_interaction_handler(tmp_path: Path) -> None:
    handler = _PromptHandler("collected line")
    plugin = ShellPlugin(tmp_path, [sys.executable], user_interaction_handler=handler)
    result = await plugin.execute(
        context(),
        call(
            "1",
            command=sys.executable,
            args=["-c", "import sys; print(sys.stdin.read().strip())"],
            stdinPrompt="请输入一行内容",
        ),
    )
    assert result.success
    assert result.result["output"].strip() == "collected line"
    assert handler.requests[0].questions[0].prompt == "请输入一行内容"


@pytest.mark.asyncio
async def test_stdin_prompt_cancelled_fails(tmp_path: Path) -> None:
    plugin = ShellPlugin(
        tmp_path, [sys.executable], user_interaction_handler=_PromptHandler("x", cancelled=True)
    )
    result = await plugin.execute(
        context(),
        call("1", command=sys.executable, args=["-c", "pass"], stdinPrompt="prompt"),
    )
    assert not result.success
    assert "cancelled" in (result.error or "")


@pytest.mark.asyncio
async def test_per_call_timeout_overrides_default(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable], timeout=30.0)
    result = await plugin.execute(
        context(),
        call(
            "1",
            command=sys.executable,
            args=["-c", "import time; time.sleep(10)"],
            timeout=0.05,
        ),
    )
    assert not result.success
    assert result.result["timedOut"] is True
    assert "0.05" in (result.error or "")
    invalid = await plugin.execute(
        context(), call("2", command=sys.executable, args=["-c", "pass"], timeout=0)
    )
    assert not invalid.success
    over = await plugin.execute(
        context(), call("3", command=sys.executable, args=["-c", "pass"], timeout=99999)
    )
    assert not over.success


@pytest.mark.asyncio
async def test_working_directory_alias_and_precedence(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    plugin = ShellPlugin(tmp_path, [sys.executable])
    script = "import os; print(os.path.basename(os.getcwd()))"
    alias = await plugin.execute(
        context(),
        call("1", command=sys.executable, args=["-c", script], workingDirectory="sub"),
    )
    assert alias.success
    assert alias.result["output"].strip() == "sub"
    snake = await plugin.execute(
        context(),
        call("2", command=sys.executable, args=["-c", script], working_directory="sub"),
    )
    assert snake.result["output"].strip() == "sub"
    # workingDirectory wins over legacy cwd when both are present.
    both = await plugin.execute(
        context(),
        call(
            "3",
            command=sys.executable,
            args=["-c", script],
            workingDirectory="sub",
            cwd=".",
        ),
    )
    assert both.result["output"].strip() == "sub"
    escaped = await plugin.execute(
        context(),
        call("4", command=sys.executable, args=["-c", script], workingDirectory=".."),
    )
    assert not escaped.success


@pytest.mark.asyncio
async def test_expect_json_parses_output(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    result = await plugin.execute(
        context(),
        call(
            "1",
            command=sys.executable,
            args=["-c", "print('{\"ok\": true}')"],
            expectJson=True,
        ),
    )
    assert result.success
    assert result.result["json"] == {"ok": True}
    plain = await plugin.execute(
        context(),
        call("2", command=sys.executable, args=["-c", "print('not json')"], expectJson=True),
    )
    assert plain.success
    assert plain.result["json"] is None


@pytest.mark.asyncio
async def test_background_task_name_and_stdin(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    started = await plugin.execute(
        context(),
        call(
            "1",
            command=sys.executable,
            args=["-c", "import sys; print(sys.stdin.read().strip(), flush=True)"],
            background=True,
            stdin="bg input",
            taskName="演示任务",
        ),
    )
    assert started.success
    assert started.result["task_name"] == "演示任务"
    handle = started.result["process_handle"]
    entry = plugin.processes.find(handle, "session")
    assert entry is not None
    await asyncio.wait_for(entry.tasks[-1], 2)
    output = await plugin.process_output(context(), call("2", "task_output", process_handle=handle))
    assert "bg input" in output.result["stdout"]["data"]
    await plugin.aclose()


@pytest.mark.asyncio
async def test_task_delete_requires_handle_and_rejects_running(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    missing = await plugin.task_delete(context(), call("1", "task_delete"))
    assert not missing.success
    assert "process_handle" in (missing.error or "")

    started = await plugin.execute(
        context(),
        call(
            "2",
            command=sys.executable,
            args=["-c", "import time; time.sleep(10)"],
            background=True,
        ),
    )
    handle = started.result["process_handle"]
    running = await plugin.task_delete(context(), call("3", "task_delete", process_handle=handle))
    assert not running.success
    assert "still running" in (running.error or "")
    # Batch cleanup must not sweep the running process either.
    swept = await plugin.process_cleanup(context(), call("4", "task_cleanup"))
    assert swept.success
    assert plugin.processes.find(handle, "session") is not None

    await plugin.process_stop(context(), call("5", "task_stop", process_handle=handle))
    entry = plugin.processes.find(handle, "session")
    assert entry is not None
    await asyncio.wait_for(entry.tasks[-1], 2)
    deleted = await plugin.task_delete(context(), call("6", "task_delete", process_handle=handle))
    assert deleted.success
    assert deleted.result["removed"] is True
    assert plugin.processes.find(handle, "session") is None
    await plugin.aclose()


def test_registered_task_tools_have_distinct_handlers(tmp_path: Path) -> None:
    manager = PluginManager()
    plugin = ShellPlugin.register(manager, tmp_path, [sys.executable])
    assert manager._handlers["task_delete"] == plugin.task_delete
    assert manager._handlers["task_cleanup"] == plugin.process_cleanup
    assert manager._handlers["process_cleanup"] == plugin.process_cleanup


@pytest.mark.asyncio
async def test_structured_args_reach_permission_guard(tmp_path: Path) -> None:
    from taiyiagent.models import ToolCall as WireCall
    from taiyiagent.security import PermissionGate, analyze_command_arguments
    from taiyiagent.security.permission import PermissionSettings

    arguments = {"command": "find", "args": [".", "-delete"]}
    analysis = analyze_command_arguments(arguments)
    assert analysis is not None
    assert analysis.candidates[0].executable_base == "find"
    gate = PermissionGate(PermissionSettings())
    decision = gate.decide(WireCall(id="1", name="shell_exec", arguments=arguments))
    assert decision.decision.value == "deny"

    # Shell metacharacters inside a literal arg must not be re-tokenized.
    literal = analyze_command_arguments({"command": "echo", "args": ["a; rm -rf /"]})
    assert literal is not None
    assert [item.executable_base for item in literal.candidates] == ["echo"]


def test_recursive_grep_gets_default_exclude_dirs() -> None:
    from taiyiagent.plugins.search import FILE_SEARCH_SKIP_DIRS
    from taiyiagent.plugins.shell import _with_default_grep_excludes

    rewritten = _with_default_grep_excludes(["grep", "-rl", "needle", "."])
    size = len(FILE_SEARCH_SKIP_DIRS)
    assert len(rewritten) == 1 + size + 3
    assert rewritten[0] == "grep"
    assert {arg.removeprefix("--exclude-dir=") for arg in rewritten[1 : 1 + size]} == (
        FILE_SEARCH_SKIP_DIRS
    )
    assert rewritten[1 : 1 + size].count("--exclude-dir=*.egg-info") == 1
    assert rewritten[1 + size :] == ["-rl", "needle", "."]


@pytest.mark.parametrize(
    "arguments",
    [
        ["grep", "-R", "-i", "needle"],
        ["grep", "--dereference-recursive", "needle"],
        ["/usr/bin/GREP.exe", "-r", "needle"],
        [r"C:\bin\grep.EXE", "-R", "needle"],
    ],
)
def test_grep_excludes_follow_the_recursive_flag(arguments: list[str]) -> None:
    from taiyiagent.plugins.shell import _with_default_grep_excludes

    assert _with_default_grep_excludes(arguments)[1].startswith("--exclude-dir=")


@pytest.mark.parametrize(
    "arguments",
    [
        ["grep", "needle", "a.txt"],
        ["grep", "-r", "--exclude-dir=dist", "needle"],
        ["grep", "-r", "--no-exclude-dir=dist", "needle"],
        ["grep", "--", "-r"],
        ["find", "-r", "."],
        ["egrep", "-r", "needle"],
        ["rg", "needle"],
        [],
    ],
)
def test_grep_without_recursion_or_with_own_excludes_is_untouched(arguments: list[str]) -> None:
    from taiyiagent.plugins.shell import _with_default_grep_excludes

    assert _with_default_grep_excludes(arguments) == arguments


@pytest.mark.skipif(shutil.which("grep") is None, reason="grep is not installed")
@pytest.mark.asyncio
async def test_recursive_grep_skips_excluded_dirs_unless_caller_excludes_others(
    tmp_path: Path,
) -> None:
    (tmp_path / "node_modules" / "dep").mkdir(parents=True)
    (tmp_path / "node_modules" / "dep" / "dep.txt").write_text("needle\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.txt").write_text("needle\n")
    plugin = ShellPlugin(tmp_path, ["grep"])

    defaulted = await plugin.execute(context(), call("1", command="grep -rl needle ."))
    assert defaulted.success, defaulted.error
    assert defaulted.result["exitCode"] == 0
    assert "main.txt" in defaulted.result["output"]
    assert "dep.txt" not in defaulted.result["output"]

    own = await plugin.execute(
        context(),
        call("2", command="grep", args=["-rl", "--exclude-dir=src", "needle", "."]),
    )
    assert own.success, own.error
    assert own.result["exitCode"] == 0
    assert "dep.txt" in own.result["output"]
    assert "main.txt" not in own.result["output"]
