from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from ..models import ToolCall, ToolResult
from ..plugins.manager import PluginManager, ToolExecutionContext
from ..tools.code_mode import (
    CODE_MODE_DEFAULT_TIMEOUT_SECONDS,
    CODE_MODE_MAX_CALLS,
    CODE_MODE_MAX_PARALLEL_CALLS,
    CODE_MODE_MAX_SCRIPT_BYTES,
    CODE_MODE_REPORT_ERROR_LIMIT,
    RUN_CODE_TOOL_NAME,
    CodeModeError,
    CodeModeToolClient,
    build_script_client_tool_name,
    compute_code_mode_script_timeout_ms,
    is_code_mode_script_forbidden_tool,
    normalize_code_mode_result,
    summarize_code_mode_report_args,
)

log = logging.getLogger(__name__)

RUNNER_PATH = Path(__file__).resolve().parent.parent / "tools" / "code_mode_runner.js"
NODE_MISSING_MESSAGE = "代码模式需要本机安装 Node.js（未找到 node 可执行文件）"
ClientToolGroups = Callable[[], Mapping[str, list[dict[str, Any]]]]
ScriptCall = Callable[[ToolCall], Awaitable[ToolResult]]

SubCall = dict[str, Any]


class _ScriptError(Exception):
    """A script-level failure; the run_code handler adds the common prefix."""


class CodeModePlugin:
    """Registers ``run_code``: a JavaScript function body run by a Node subprocess whose
    ``call`` requests are answered by the host through the dispatcher chain."""

    def __init__(
        self,
        *,
        client: CodeModeToolClient,
        client_tool_groups: ClientToolGroups,
        node_command: str | None = None,
    ) -> None:
        self._client = client
        self._client_tool_groups = client_tool_groups
        self._node_command = node_command

    @staticmethod
    def register(
        plugins: PluginManager,
        *,
        client: CodeModeToolClient,
        client_tool_groups: ClientToolGroups,
        node_command: str | None = None,
    ) -> None:
        plugin = CodeModePlugin(
            client=client, client_tool_groups=client_tool_groups, node_command=node_command
        )
        # Handler only: the definition joins the supply from the request preparation
        # when code mode is on, so an agent without code mode never advertises it.
        plugins.register(RUN_CODE_TOOL_NAME, plugin.run_code)

    def _node(self) -> str | None:
        return self._node_command or os.environ.get("TAIYI_CODE_MODE_NODE") or shutil.which("node")

    async def run_code(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        dispatch = context.dispatch_script_call
        if dispatch is None:
            return ToolResult.fail(call.id, "当前配置未启用代码模式")
        args = call.arguments_dict
        code = str(args.get("code") or args.get("script") or "").strip()
        if not code:
            return ToolResult.fail(call.id, "run_code 缺少 code")
        if len(code.encode("utf-8")) > CODE_MODE_MAX_SCRIPT_BYTES:
            return ToolResult.fail(
                call.id, f"run_code 脚本超过 {CODE_MODE_MAX_SCRIPT_BYTES} 字节限制"
            )
        try:
            requested = int(
                args.get("timeout")
                or args.get("timeout_seconds")
                or CODE_MODE_DEFAULT_TIMEOUT_SECONDS
            )
        except (TypeError, ValueError):
            requested = CODE_MODE_DEFAULT_TIMEOUT_SECONDS
        budget = (
            compute_code_mode_script_timeout_ms(
                getattr(call, "timeout_seconds", None), max(1, min(requested, 600)) * 1000.0
            )
            / 1000.0
        )
        node = self._node()
        if node is None:
            return ToolResult.fail(call.id, NODE_MISSING_MESSAGE)

        runner = _ScriptSession(self, context, call)
        try:
            proc = await asyncio.create_subprocess_exec(
                node,
                str(RUNNER_PATH),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=CODE_MODE_MAX_SCRIPT_BYTES * 4,
            )
        except OSError as exc:
            return ToolResult.fail(call.id, f"代码模式脚本启动失败： {exc}")
        try:
            value = await asyncio.wait_for(runner.pump(proc), timeout=budget)
            return ToolResult.ok(call.id, normalize_code_mode_result(value))
        except TimeoutError:
            return ToolResult.fail(call.id, "代码模式脚本执行超时")
        except asyncio.CancelledError:
            return ToolResult.fail(call.id, "代码模式脚本已取消")
        except CodeModeError as exc:
            return ToolResult.fail(call.id, str(exc))
        except Exception as exc:  # noqa: BLE001 - surfaced to the model verbatim
            return ToolResult.fail(call.id, f"代码模式脚本执行失败： {exc}")
        finally:
            await runner.close(proc)


class _ScriptSession:
    def __init__(
        self, plugin: CodeModePlugin, context: ToolExecutionContext, call: ToolCall
    ) -> None:
        self.context = context
        self.call = call
        self._client = plugin._client
        self._groups = plugin._client_tool_groups
        self._count = 0
        self._gate = asyncio.Semaphore(CODE_MODE_MAX_PARALLEL_CALLS)
        self._tasks: set[asyncio.Task[None]] = set()
        self._sub_calls: list[SubCall] = []
        self._cancel = context.cancellation_requested

    async def pump(self, proc: asyncio.subprocess.Process) -> Any:
        assert proc.stdout is not None and proc.stdin is not None
        proc.stdin.write(
            (json.dumps({"code": self.call.arguments_dict.get("code")}) + "\n").encode("utf-8")
        )
        await proc.stdin.drain()
        while True:
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=0.5)
            except TimeoutError:
                if self._cancel is not None and self._cancel():
                    raise asyncio.CancelledError from None
                continue
            if not raw:
                raise CodeModeError("代码模式脚本进程意外退出")
            message = json.loads(raw.decode("utf-8"))
            if message.get("type") == "done":
                for task in list(self._tasks):
                    task.cancel()
                await asyncio.gather(*self._tasks, return_exceptions=True)
                if "error" in message:
                    raise _ScriptError(message["error"])
                return message.get("value")
            task = asyncio.create_task(self._answer(proc, message))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _answer(self, proc: asyncio.subprocess.Process, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        started = asyncio.get_running_loop().time()
        name = str(message.get("name") or "")
        server_call = name.startswith("p_") or name.startswith("s_")
        try:
            async with self._gate:
                self._count += 1
                if self._count > CODE_MODE_MAX_CALLS:
                    raise CodeModeError(f"代码模式脚本工具调用超过 {CODE_MODE_MAX_CALLS} 次限制")
                value = await self._invoke(message.get("name"), message.get("args"))
            await self._send(proc, {"id": request_id, "ok": True, "result": value})
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the error text goes back to the script
            if not server_call:
                self._record(message, "error", str(exc), started)
            await self._send(proc, {"id": request_id, "ok": False, "error": str(exc)})
        else:
            if not server_call:
                self._record(message, "success", None, started)

    async def _invoke(self, name: Any, arguments: Any) -> Any:
        tool = str(name or "").strip()
        if not tool:
            raise CodeModeError("call 缺少工具名")
        if is_code_mode_script_forbidden_tool(tool) or tool.startswith("c_local_schedule_"):
            raise CodeModeError(f"代码模式脚本禁止调用对话控制工具: {tool}")
        if not isinstance(arguments, dict):
            raise CodeModeError("工具参数必须是对象")
        if tool.startswith("p_") or tool.startswith("s_"):
            return await self._server_call(tool, arguments)
        dispatch = self.context.dispatch_script_call
        if dispatch is None:
            raise CodeModeError("当前配置未启用代码模式")
        sub = ToolCall(
            id=str(uuid.uuid4()),
            name=self._handler_name(tool),
            arguments=arguments,
            flow_id=self.call.flow_id,
            session_id=self.call.session_id,
            run_id=self.call.run_id,
        )
        result = await dispatch(sub)
        if not result.success:
            raise CodeModeError(result.error or "工具调用失败")
        return result.result

    async def _server_call(self, tool: str, arguments: dict[str, Any]) -> Any:
        return await self._client.call(
            flow_id=self.context.flow_id or self.call.flow_id or "",
            session_id=self.context.session_id,
            run_id=self.context.run_id or self.call.run_id or "",
            call_id=self.call.id,
            sub_call_id=str(uuid.uuid4()),
            name=tool,
            arguments=arguments,
        )

    def _handler_name(self, tool: str) -> str:
        if tool.startswith("c_local_"):
            local = tool[len("c_local_") :]
            if not local or "-" in local:
                raise CodeModeError(f"本机工具名无效: {tool}")
            return local
        if "-" in tool:
            raise CodeModeError(f"本机工具名无效: {tool}")
        if tool.startswith("c_"):
            for server, definitions in self._groups().items():
                for definition in definitions:
                    if (
                        isinstance(definition, Mapping)
                        and build_script_client_tool_name(server, str(definition.get("name") or ""))
                        == tool
                    ):
                        return tool
            raise CodeModeError(f"未知的代码模式客户端工具: {tool}")
        return tool

    def _record(
        self, message: Mapping[str, Any], status: str, error: str | None, started: float
    ) -> None:
        self._sub_calls.append(
            {
                "sub_call_id": str(len(self._sub_calls) + 1),
                "name": str(message.get("name") or ""),
                "arguments": summarize_code_mode_report_args(message.get("args") or {}),
                "status": status,
                "error": (error or "")[:CODE_MODE_REPORT_ERROR_LIMIT] or None,
                "duration_ms": int((asyncio.get_running_loop().time() - started) * 1000),
            }
        )

    async def _send(self, proc: asyncio.subprocess.Process, message: dict[str, Any]) -> None:
        assert proc.stdin is not None
        try:
            proc.stdin.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass

    async def close(self, proc: asyncio.subprocess.Process) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        run_id = self.context.run_id or self.call.run_id or ""
        if self._sub_calls and run_id:
            report = {
                "flow_id": self.context.flow_id or self.call.flow_id or "",
                "session_id": self.context.session_id,
                "run_id": run_id,
                "call_id": self.call.id,
                "sub_calls": [
                    {key: value for key, value in sub.items() if value is not None}
                    for sub in self._sub_calls
                ],
            }
            try:
                await self._client.report_sub_calls(report)
            except Exception:  # noqa: BLE001 - reporting must never mask the result
                log.warning("Unable to report code mode sub-calls", exc_info=True)
