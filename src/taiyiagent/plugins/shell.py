from __future__ import annotations

import asyncio
import json
import os
import shlex
from pathlib import Path
from typing import Any

from ..errors import redact
from ..models import ToolCall, ToolResult
from .definitions import tool_definition
from .manager import PluginManager, ToolExecutionContext, ToolHandler
from .processes import (
    BackgroundProcessRegistry,
    ManagedProcess,
    OutputBuffer,
    _read_stream,
    _terminate,
)
from .runtime import (
    InteractionQuestion,
    UserInteractionHandler,
    UserInteractionRequest,
)

_MAX_TIMEOUT_SECONDS = 6000.0
_MAX_STDIN_CHARS = 1_000_000


class ShellPlugin:
    def __init__(
        self,
        working_directory: str | Path,
        allowed_commands: list[str] | tuple[str, ...],
        *,
        timeout: float = 30.0,
        max_output_chars: int = 1_000_000,
        process_registry: BackgroundProcessRegistry | None = None,
        user_interaction_handler: UserInteractionHandler | None = None,
    ) -> None:
        if timeout <= 0 or max_output_chars <= 0:
            raise ValueError("Shell timeout and output limit must be positive")
        self.working_directory = Path(working_directory).expanduser().resolve()
        self.allowed_commands = frozenset(allowed_commands)
        self.timeout = timeout
        self.max_output_chars = max_output_chars
        self.processes = process_registry or BackgroundProcessRegistry()
        self.user_interaction_handler = user_interaction_handler

    async def execute(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        process: asyncio.subprocess.Process | None = None
        reader: asyncio.Task[None] | None = None
        try:
            args = call.arguments_dict
            command = args.get("command")
            if not isinstance(command, str) or not command.strip():
                return ToolResult.fail(call.id, "Missing 'command' argument")
            arguments = _resolve_argv(command, args.get("args"))
            if not arguments or arguments[0] not in self.allowed_commands:
                return ToolResult.fail(call.id, f"Command not in whitelist: {command}")
            raw_cwd = args.get("workingDirectory")
            if raw_cwd is None:
                raw_cwd = args.get("working_directory")
            if raw_cwd is None:
                raw_cwd = args.get("cwd")
            cwd = self._resolve_cwd(raw_cwd, context.workspace)
            timeout = _call_timeout(args.get("timeout"), self.timeout)
            environment = _merge_env(args.get("env"))
            stdin_text = await self._resolve_stdin(context, call)
            if isinstance(stdin_text, ToolResult):
                return stdin_text
            background = args.get("background") is True
            process = await self._start(
                arguments,
                cwd,
                background=background,
                env=environment,
                with_stdin=stdin_text is not None,
            )
            if background:
                if stdin_text is not None:
                    await self._feed_stdin(process, stdin_text)
                entry = self.processes.add(
                    process,
                    session_id=context.session_id,
                    command=arguments,
                    cwd=cwd,
                    run_id=context.run_id,
                    task_id=context.task_id,
                )
                background_result = entry.describe()
                background_result["started"] = True
                task_name = args.get("taskName")
                if isinstance(task_name, str) and task_name.strip():
                    background_result["task_name"] = task_name.strip()
                return ToolResult.ok(call.id, background_result)

            output = OutputBuffer(self.max_output_chars, drop_oldest=False)
            reader = asyncio.create_task(_read_stream(process.stdout, output))
            if stdin_text is not None:
                await self._feed_stdin(process, stdin_text)
            timed_out = False
            try:
                await asyncio.wait_for(process.wait(), timeout)
            except TimeoutError:
                timed_out = True
                _terminate(process)
                await process.wait()
            await reader
            result: dict[str, Any] = {
                "output": output.data,
                "outputTruncated": output.truncated,
                "exitCode": process.returncode,
            }
            if args.get("expectJson") is True:
                result["json"] = _try_parse_json(output.data)
            if timed_out:
                result["timedOut"] = True
                failure = ToolResult.fail(call.id, f"Command timed out after {timeout:g}s")
                failure.result = result
                return failure
            return ToolResult.ok(call.id, result)
        except asyncio.CancelledError:
            if process is not None:
                _terminate(process)
            if reader is not None:
                reader.cancel()
            raise
        except Exception as exc:
            if process is not None:
                _terminate(process)
            return ToolResult.fail(call.id, redact(exc))

    async def _resolve_stdin(
        self, context: ToolExecutionContext, call: ToolCall
    ) -> str | None | ToolResult:
        args = call.arguments_dict
        stdin_value = args.get("stdin")
        prompt = args.get("stdinPrompt")
        if stdin_value is not None and prompt is not None:
            return ToolResult.fail(call.id, "Provide either 'stdin' or 'stdinPrompt', not both")
        if stdin_value is not None:
            if not isinstance(stdin_value, str) or len(stdin_value) > _MAX_STDIN_CHARS:
                return ToolResult.fail(call.id, "Invalid 'stdin' argument")
            return stdin_value
        if prompt is None:
            return None
        if not isinstance(prompt, str) or not prompt.strip():
            return ToolResult.fail(call.id, "Invalid 'stdinPrompt' argument")
        if self.user_interaction_handler is None:
            return ToolResult.fail(
                call.id, "stdinPrompt requires a configured user interaction handler"
            )
        request = UserInteractionRequest(
            flow_id=context.flow_id,
            session_id=context.session_id,
            run_id=context.run_id,
            task_id=context.task_id,
            questions=(InteractionQuestion("stdin", prompt.strip()),),
            images=(),
            timeout_seconds=300,
        )
        cancelled = context.cancellation_requested or (lambda: False)
        response = await self.user_interaction_handler.ask(request, cancelled)
        if response.cancelled:
            return ToolResult.fail(call.id, "stdin collection cancelled")
        values = response.answers.get("stdin", ())
        answer = values[0] if values else ""
        if len(answer) > _MAX_STDIN_CHARS:
            return ToolResult.fail(call.id, "Collected stdin exceeds the size limit")
        return answer

    @staticmethod
    async def _feed_stdin(process: asyncio.subprocess.Process, text: str) -> None:
        if process.stdin is None:
            return
        try:
            process.stdin.write(text.encode("utf-8"))
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()

    async def process_list(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        return ToolResult.ok(
            call.id,
            {"processes": [entry.describe() for entry in self.processes.list(context.session_id)]},
        )

    async def process_output(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        entry, error = self._find(context, call)
        if error is not None:
            return error
        assert entry is not None
        args = call.arguments_dict
        result = entry.describe()
        result["stdout"] = entry.stdout.output(_offset(args.get("stdout_offset")))
        result["stderr"] = entry.stderr.output(_offset(args.get("stderr_offset")))
        return ToolResult.ok(call.id, result)

    async def process_stop(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        entry, error = self._find(context, call)
        if error is not None:
            return error
        assert entry is not None
        entry.stop()
        result = entry.describe()
        result["stop_requested"] = True
        return ToolResult.ok(call.id, result)

    async def process_cleanup(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        handle = _handle(call.arguments_dict)
        if handle is None:
            return ToolResult.ok(
                call.id, {"removed": self.processes.cleanup_finished(context.session_id)}
            )
        entry, error = self._find(context, call)
        if error is not None:
            return error
        assert entry is not None
        if entry.process.returncode is None:
            return ToolResult.fail(call.id, f"Process is still running: {handle}")
        return ToolResult.ok(
            call.id,
            {
                "process_handle": handle,
                "removed": self.processes.remove(handle, context.session_id),
            },
        )

    async def task_delete(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        """Delete one finished background task handle (Q19=A: distinct from batch cleanup).

        A handle is required; running processes are rejected instead of being swept.
        """
        handle = _handle(call.arguments_dict)
        if handle is None:
            return ToolResult.fail(call.id, "task_delete requires 'process_handle' (or 'handle')")
        return await self.process_cleanup(context, call)

    async def aclose(self) -> None:
        await self.processes.aclose()

    def _find(
        self, context: ToolExecutionContext, call: ToolCall
    ) -> tuple[ManagedProcess | None, ToolResult | None]:
        handle = _handle(call.arguments_dict)
        entry = self.processes.find(handle or "", context.session_id)
        if entry is not None:
            return entry, None
        failure = ToolResult.fail(
            call.id, f"Unknown or lost process handle: {handle or '<missing>'}"
        )
        failure.result = {
            "status": "lost",
            "error": "unknown_or_lost",
            "process_handle": handle,
        }
        return None, failure

    async def _start(
        self,
        arguments: list[str],
        cwd: Path,
        *,
        background: bool,
        env: dict[str, str] | None = None,
        with_stdin: bool = False,
    ) -> asyncio.subprocess.Process:
        options: dict[str, Any] = {
            "cwd": str(cwd),
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE if background else asyncio.subprocess.STDOUT,
            "stdin": asyncio.subprocess.PIPE if with_stdin else asyncio.subprocess.DEVNULL,
        }
        if env is not None:
            options["env"] = env
        if os.name == "posix":
            options["start_new_session"] = True
        return await asyncio.create_subprocess_exec(*arguments, **options)

    def _resolve_cwd(self, raw_cwd: Any, workspace: Path | None = None) -> Path:
        if raw_cwd is not None and not isinstance(raw_cwd, str):
            raise ValueError("cwd must be a string")
        root = (workspace or self.working_directory).resolve(strict=True)
        candidate = (root / (raw_cwd or ".")).resolve(strict=True)
        if not candidate.is_relative_to(root) or not candidate.is_dir():
            raise ValueError("Working directory escapes the shell sandbox")
        return candidate

    @staticmethod
    def register(
        manager: PluginManager,
        working_directory: str | Path,
        allowed_commands: list[str] | tuple[str, ...],
        *,
        timeout: float = 30.0,
        user_interaction_handler: UserInteractionHandler | None = None,
    ) -> ShellPlugin:
        plugin = ShellPlugin(
            working_directory,
            allowed_commands,
            timeout=timeout,
            user_interaction_handler=user_interaction_handler,
        )
        command_schema = {
            "command": {"type": "string"},
            "args": {"type": "array", "items": {"type": "string"}},
            "cwd": {"type": "string"},
            "workingDirectory": {"type": "string"},
            "working_directory": {"type": "string"},
            "background": {"type": "boolean"},
            "env": {"type": "object", "additionalProperties": {"type": "string"}},
            "stdin": {"type": "string"},
            "stdinPrompt": {"type": "string"},
            "timeout": {"type": "number", "exclusiveMinimum": 0},
            "taskName": {"type": "string"},
            "expectJson": {"type": "boolean"},
        }
        output_schema = {
            "process_handle": {"type": "string"},
            "handle": {"type": "string"},
            "stdout_offset": {"type": "integer"},
            "stderr_offset": {"type": "integer"},
        }
        handle_schema = {
            "process_handle": {"type": "string"},
            "handle": {"type": "string"},
        }
        for name in ("shell", "bash", "execute_command", "shell_exec"):
            manager.register(
                name,
                plugin.execute,
                definition=tool_definition(
                    name,
                    "Execute a whitelisted command in the sandbox",
                    command_schema,
                    required=("command",),
                ),
            )
        entries: tuple[tuple[tuple[str, ...], ToolHandler, str, dict[str, Any]], ...] = (
            (
                ("process_list", "task_list"),
                plugin.process_list,
                "List local background processes for this session",
                {},
            ),
            (
                ("process_output", "task_output"),
                plugin.process_output,
                "Read local background process output",
                output_schema,
            ),
            (
                ("process_stop", "task_stop"),
                plugin.process_stop,
                "Stop a local background process",
                handle_schema,
            ),
            (
                ("process_cleanup", "task_cleanup"),
                plugin.process_cleanup,
                "Clean up finished local background process handles (batch when no handle)",
                handle_schema,
            ),
            (
                ("task_delete",),
                plugin.task_delete,
                "Delete one finished local background task handle; running tasks are rejected",
                handle_schema,
            ),
        )
        for names, handler, description, properties in entries:
            for name in names:
                manager.register(
                    name,
                    handler,
                    definition=tool_definition(name, description, properties),
                )
        manager.register_closeable(plugin)
        return plugin


def _handle(args: dict[str, Any]) -> str | None:
    value = args.get("process_handle") or args.get("handle")
    return value if isinstance(value, str) and value.strip() else None


def _offset(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _resolve_argv(command: str, raw_args: Any) -> list[str]:
    """Structured ``command + args`` wins over shell-style tokenization (Phase 18.2).

    With ``args`` present the command string is used verbatim as argv[0] and each
    argument is a literal — never re-parsed by shlex, so metacharacters stay inert.
    """
    if raw_args is None:
        return shlex.split(command)
    if not isinstance(raw_args, list) or any(not isinstance(item, str) for item in raw_args):
        raise ValueError("'args' must be an array of strings")
    return [command, *raw_args]


def _call_timeout(value: Any, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("'timeout' must be a positive number of seconds")
    timeout = float(value)
    if timeout <= 0 or timeout > _MAX_TIMEOUT_SECONDS:
        raise ValueError(f"'timeout' must be within (0, {_MAX_TIMEOUT_SECONDS:g}] seconds")
    return timeout


def _merge_env(raw_env: Any) -> dict[str, str] | None:
    if raw_env is None:
        return None
    if not isinstance(raw_env, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in raw_env.items()
    ):
        raise ValueError("'env' must be an object of string values")
    if any("\0" in key or "\0" in value or not key or "=" in key for key, value in raw_env.items()):
        raise ValueError("'env' contains an invalid variable name or value")
    return {**os.environ, **raw_env}


def _try_parse_json(output: str) -> Any:
    try:
        return json.loads(output)
    except (ValueError, TypeError):
        return None
