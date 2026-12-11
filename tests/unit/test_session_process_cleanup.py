"""Session close stops that session's background processes (Java ShellPlugin onClose)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from taiyiagent import TaiyiAgent, ToolCall, ToolExecutionContext
from taiyiagent.plugins import PluginManager, ShellPlugin

SLEEP = "import time; time.sleep(60)"


def context(session_id: str) -> ToolExecutionContext:
    return ToolExecutionContext(session_id=session_id)


def start(session_id: str, call_id: str) -> ToolCall:
    return ToolCall(
        id=call_id,
        name="shell_exec",
        arguments={
            "command": sys.executable,
            "args": ["-c", SLEEP],
            "background": True,
            "scan_workspace": False,
        },
    )


async def status(plugin: ShellPlugin, session_id: str, handle: str) -> str:
    entry = plugin.processes.find(handle, session_id)
    assert entry is not None
    await asyncio.wait_for(entry.tasks[-1], 5)
    assert entry.status != "running"
    return entry.status


@pytest.mark.asyncio
async def test_closing_a_session_stops_its_background_processes(tmp_path: Path) -> None:
    agent = TaiyiAgent(
        base_url="https://example.test",
        api_key="k",
        workspace=tmp_path,
        allowed_shell_commands=[sys.executable],
    )
    try:
        session = agent.session("session-1")
        started = await agent.plugins.execute(context("session-1"), start("session-1", "1"))
        plugin = next(p for p in agent.plugins._closeables if isinstance(p, ShellPlugin))
        assert plugin.processes.find(started.result["process_handle"], "session-1") is not None

        await session.aclose()

        assert await status(plugin, "session-1", started.result["process_handle"]) == "stopped"
    finally:
        await agent.aclose()


@pytest.mark.asyncio
async def test_terminal_finish_keeps_processes_for_reads_across_runs(tmp_path: Path) -> None:
    manager = PluginManager()
    plugin = ShellPlugin.register(manager, tmp_path, [sys.executable])
    try:
        started = await plugin.execute(context("session-1"), start("session-1", "1"))
        handle = started.result["process_handle"]

        await manager.finish_session("session-1")

        assert plugin.processes.find(handle, "session-1").status == "running"
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_closing_one_session_leaves_other_sessions_processes_running(
    tmp_path: Path,
) -> None:
    manager = PluginManager()
    plugin = ShellPlugin.register(manager, tmp_path, [sys.executable])
    try:
        closing = await plugin.execute(context("closing"), start("closing", "1"))
        other = await plugin.execute(context("other"), start("other", "2"))

        await manager.close_session("closing")

        assert await status(plugin, "closing", closing.result["process_handle"]) == "stopped"
        assert plugin.processes.find(other.result["process_handle"], "other").status == "running"
    finally:
        await manager.aclose()
