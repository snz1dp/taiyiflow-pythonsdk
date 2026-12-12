from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import stat
from collections.abc import Callable
from dataclasses import dataclass, field, replace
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
from .search import FILE_SEARCH_SKIP_DIRS
from .workspace import (
    AUDIT_NOTE,
    AuditResult,
    WorkspaceAudit,
    WorkspaceChange,
    WorkspaceScan,
    is_ignored_directory,
)

_MAX_TIMEOUT_SECONDS = 6000.0
_MAX_STDIN_CHARS = 1_000_000
_DIRECTORY_OPS_MAX_FILES = 1000
_DIRECTORY_LIST_DEPTH = 12
_INTERPRETERS = frozenset({"python", "python3", "node", "deno", "bun", "bash", "sh", "zsh"})
_BUILD_COMMANDS = frozenset(
    {"npm", "yarn", "pnpm", "mvn", "mvnw", "gradle", "gradlew", "cargo", "go", "make"}
)
_BUILD_ACTIONS = frozenset({"run", "build", "install", "test", "generate", "compile", "package"})
_GREP_SHORT_OPTIONS = re.compile(r"-[A-Za-z]*[rR][A-Za-z]*")


@dataclass(frozen=True, slots=True)
class DeclaredOperation:
    type: str
    path: Path | None
    new_path: Path | None
    artifact: bool
    directory: bool = False


@dataclass(slots=True)
class _BackgroundAudit:
    session_id: str
    run_id: str | None
    declared: list[DeclaredOperation]
    baseline: WorkspaceScan | None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    extra_reasons: list[str] = field(default_factory=list)
    effective: list[DeclaredOperation] = field(default_factory=list)
    audit: AuditResult | None = None
    settled: bool = False
    task: asyncio.Task[None] | None = None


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
        workspace_audit: WorkspaceAudit | None = None,
    ) -> None:
        if timeout <= 0 or max_output_chars <= 0:
            raise ValueError("Shell timeout and output limit must be positive")
        self.working_directory = Path(working_directory).expanduser().resolve()
        self.workspace_audit = workspace_audit or WorkspaceAudit(self.working_directory)
        self._background_audits: dict[str, _BackgroundAudit] = {}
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
            arguments = _with_default_grep_excludes(arguments)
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
            declared = self._parse_declared_operations(args)
            for operation in declared:
                self.workspace_audit.mark_snapshot(context.session_id, operation.path)
                self.workspace_audit.mark_snapshot(context.session_id, operation.new_path)
            baseline = (
                await self._capture_baseline(context) if _should_scan(args, arguments) else None
            )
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
                self._track_background_audit(entry, context, declared, baseline)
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
            await self._append_artifacts(context, declared, baseline, result)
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
        await self._append_background_audit(entry, result)
        return ToolResult.ok(call.id, result)

    async def process_stop(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        entry, error = self._find(context, call)
        if error is not None:
            return error
        assert entry is not None
        entry.stop()
        result = entry.describe()
        result["stop_requested"] = True
        await self._append_background_audit(entry, result)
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
        removed = self.processes.remove(handle, context.session_id)
        if removed:
            self._background_audits.pop(handle, None)
        return ToolResult.ok(call.id, {"process_handle": handle, "removed": removed})

    async def task_delete(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        """Delete one finished background task handle (Q19=A: distinct from batch cleanup).

        A handle is required; running processes are rejected instead of being swept.
        """
        handle = _handle(call.arguments_dict)
        if handle is None:
            return ToolResult.fail(call.id, "task_delete requires 'process_handle' (or 'handle')")
        return await self.process_cleanup(context, call)

    async def aclose(self) -> None:
        tasks = [
            record.task for record in self._background_audits.values() if record.task is not None
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_audits.clear()
        await self.processes.aclose()
        self.workspace_audit.clear(None, None)

    def close_session(self, session_id: str) -> None:
        # Runs may still read a process after DONE, so finish_session keeps them;
        # only the session close stops them.
        self.processes.stop_session(session_id)

    async def _capture_baseline(self, context: ToolExecutionContext) -> WorkspaceScan:
        try:
            return await self.workspace_audit.capture_baseline(context.session_id, context.run_id)
        except Exception:
            return WorkspaceScan.degraded("SCAN_IO_ERROR")

    async def _append_artifacts(
        self,
        context: ToolExecutionContext,
        declared: list[DeclaredOperation],
        baseline: WorkspaceScan | None,
        result: dict[str, Any],
    ) -> None:
        """Merge declared and discovered artifacts into the file_operations result channel."""
        extra_reasons: list[str] = []
        exclusions: set[Path] = set()
        effective = await self._expand_directory_declarations(
            context.session_id, declared, extra_reasons, exclusions
        )
        operations: dict[str, dict[str, Any]] = {}
        declared_count = _merge_declared_operations(effective, operations)
        if baseline is not None:
            try:
                audit = await self.workspace_audit.diff_and_refresh(
                    context.session_id,
                    context.run_id,
                    baseline,
                    [*exclusions, *_declared_paths(declared)],
                )
            except Exception:
                audit = AuditResult.degraded("SCAN_IO_ERROR")
            # Foreground commands report every scan-discovered change, including edits
            # to files this session never wrote. The attribution filter is kept for
            # background tasks only, where external process changes are common.
            scanned_changes = _merge_scan_changes(audit.changes, operations, None)
            _append_audit_node(result, audit, scanned_changes, declared_count, extra_reasons)
        if operations:
            result["file_operations"] = list(operations.values())

    def _track_background_audit(
        self,
        entry: ManagedProcess,
        context: ToolExecutionContext,
        declared: list[DeclaredOperation],
        baseline: WorkspaceScan | None,
    ) -> None:
        for handle in [
            handle
            for handle, record in self._background_audits.items()
            if self.processes.find(handle, record.session_id) is None
        ]:
            self._background_audits.pop(handle, None)
        record = _BackgroundAudit(context.session_id, context.run_id, list(declared), baseline)
        self._background_audits[entry.handle] = record
        record.task = asyncio.create_task(self._finish_background_audit(entry, record))

    async def _finish_background_audit(
        self, entry: ManagedProcess, record: _BackgroundAudit
    ) -> None:
        try:
            await entry.process.wait()
            await self._settle_background_audit(record)
        except asyncio.CancelledError:
            raise
        except Exception:
            if record.baseline is not None:
                record.audit = AuditResult.degraded("SCAN_IO_ERROR")

    async def _settle_background_audit(self, record: _BackgroundAudit) -> None:
        """Diff once at process exit; later reads reuse the same expansion and diff."""
        async with record.lock:
            if record.settled:
                return
            exclusions: set[Path] = set()
            record.effective = await self._expand_directory_declarations(
                record.session_id, record.declared, record.extra_reasons, exclusions
            )
            if record.baseline is not None:
                record.audit = await self.workspace_audit.diff_and_refresh(
                    record.session_id,
                    record.run_id,
                    record.baseline,
                    [*exclusions, *_declared_paths(record.declared)],
                )
            record.settled = True

    async def _append_background_audit(self, entry: ManagedProcess, result: dict[str, Any]) -> None:
        record = self._background_audits.get(entry.handle)
        if record is None:
            return
        if entry.process.returncode is not None:
            await self._settle_background_audit(record)
        operations: dict[str, dict[str, Any]] = {}
        declared_count = _merge_declared_operations(record.effective, operations)
        audit = record.audit
        if audit is not None:
            # Background attribution filter: edits to files this session never wrote or
            # declared are external process changes and are not reported.
            scanned_changes = _merge_scan_changes(
                audit.changes,
                operations,
                lambda path: self.workspace_audit.has_snapshot(record.session_id, path),
            )
            _append_audit_node(result, audit, scanned_changes, declared_count, record.extra_reasons)
        elif declared_count > 0 or record.extra_reasons:
            # Declarations are consumable even without a scan baseline.
            result["workspace_audit"] = {
                "enabled": False,
                "complete": not record.extra_reasons,
                "degradation_reasons": list(record.extra_reasons),
                "scanned_entries": 0,
                "scan_changes": 0,
                "declared_operations": declared_count,
                "note": AUDIT_NOTE,
            }
        if operations:
            result["file_operations"] = list(operations.values())

    async def _expand_directory_declarations(
        self,
        session_id: str,
        declared: list[DeclaredOperation],
        extra_reasons: list[str],
        scan_exclusions: set[Path],
    ) -> list[DeclaredOperation]:
        """Expand directory-level create/edit declarations into per-file operations.

        Expansion runs after the command, so directories the command created are
        covered. Files with a session snapshot become edits, others creates; the
        directory's is_artifact flag is inherited. rename/delete/read declarations
        are never expanded.
        """
        expanded: list[DeclaredOperation] = []
        for operation in declared:
            if (
                operation.type not in {"create", "edit"}
                or operation.path is None
                or not operation.directory
            ):
                expanded.append(operation)
                continue
            files = await asyncio.to_thread(_list_directory_files, operation.path)
            if files is None:
                # Directory no longer exists (or unreadable): retain the declaration itself.
                expanded.append(operation)
                continue
            # The whole directory leaves the scan channel, including files beyond the
            # expansion cap; otherwise truncation would be undone by scan re-reporting.
            scan_exclusions.update(files)
            if len(files) > _DIRECTORY_OPS_MAX_FILES:
                if "DIRECTORY_OPS_TRUNCATED" not in extra_reasons:
                    extra_reasons.append("DIRECTORY_OPS_TRUNCATED")
                files = files[:_DIRECTORY_OPS_MAX_FILES]
            for file in files:
                kind = "edit" if self.workspace_audit.has_snapshot(session_id, file) else "create"
                expanded.append(
                    replace(operation, type=kind, path=file, new_path=None, directory=False)
                )
                self.workspace_audit.mark_snapshot(session_id, file)
        return expanded

    def _parse_declared_operations(self, args: dict[str, Any]) -> list[DeclaredOperation]:
        declarations = (
            args.get("fileOperations") if "fileOperations" in args else args.get("file_operations")
        )
        if not isinstance(declarations, list):
            return []
        result: list[DeclaredOperation] = []
        for declaration in declarations:
            if not isinstance(declaration, dict):
                continue
            kind = declaration.get("type")
            path_text = declaration.get("path")
            if (
                not isinstance(kind, str)
                or not kind.strip()
                or not isinstance(path_text, str)
                or not path_text.strip()
            ):
                continue
            new_path_text = declaration.get("newPath")
            if new_path_text is None:
                new_path_text = declaration.get("new_path")
            resolved = self._safe_declared_path(path_text)
            # Directory declaration: trailing slash (may not exist yet) or an existing directory.
            directory = resolved is not None and (path_text.endswith("/") or resolved.is_dir())
            result.append(
                DeclaredOperation(
                    kind,
                    resolved,
                    (
                        self._safe_declared_path(new_path_text)
                        if isinstance(new_path_text, str) and new_path_text.strip()
                        else None
                    ),
                    _as_boolean(declaration.get("is_artifact"), True),
                    directory,
                )
            )
        return result

    def _safe_declared_path(self, value: str) -> Path | None:
        """Resolve a declaration without following a final symlink or leaving the sandbox."""
        try:
            root = self.workspace_audit.root
            candidate = Path(value)
            normalized = Path(
                os.path.abspath(candidate if candidate.is_absolute() else root / candidate)
            )
            if not normalized.is_relative_to(root) or normalized.is_symlink():
                return None
            ancestor = normalized
            while not os.path.lexists(ancestor):
                if ancestor.parent == ancestor:
                    return None
                ancestor = ancestor.parent
            real_ancestor = ancestor.resolve(strict=True)
            if not real_ancestor.is_relative_to(root.resolve(strict=True)):
                return None
            return Path(os.path.abspath(real_ancestor / normalized.relative_to(ancestor)))
        except (OSError, ValueError):
            return None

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
        workspace_audit: WorkspaceAudit | None = None,
    ) -> ShellPlugin:
        plugin = ShellPlugin(
            working_directory,
            allowed_commands,
            timeout=timeout,
            user_interaction_handler=user_interaction_handler,
            workspace_audit=workspace_audit,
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
            "scan_workspace": {
                "type": "boolean",
                "description": (
                    "是否在命令执行前后对比工作区文件变更，补报未在 fileOperations 中声明的产物。"
                    "当命令可能产生未声明的文件或修改时设为 true，典型场景：执行脚本"
                    "（python/node/shell）、构建（npm run build/mvn）、代码生成器、批量数据处理。"
                    "纯查询类命令（ls/cat/grep/git status）无需开启。"
                    "已在 fileOperations 中声明的路径无需扫描即可追踪；"
                    "扫描不覆盖 dist、build、out、target、third_party、"
                    "node_modules 等目录，这些目录下的产物需通过 fileOperations 声明目录路径。"
                    "缺省时解释器与构建类命令自动开启。后台任务（background=true）下同样支持："
                    "任务结束时自动补报"
                ),
            },
            "fileOperations": {
                "type": "array",
                "description": (
                    "声明本次命令涉及的目标产物与文件操作列表（可选）。每个条目包含 "
                    "type(操作类型)、path(目标路径)、newPath(仅 rename 新路径)、"
                    "is_artifact(是否为项目产物，默认 true)。type 为 create/edit/rename 的条目"
                    "即本次命令的目标产物，无需开启 scan_workspace 即会被追踪并出现在结果的 "
                    "file_operations 中。type 为 create/edit 时可以填目录，表示追踪该目录下的产出"
                    "文件（每目录最多展开 1000 个文件）；目录尚不存在时以 / 结尾（如 dist/）。"
                    "非产物文件（如临时脚本、中间文件）应设 is_artifact 为 false，使其不出现在"
                    "变更列表中。后台任务（background=true）下同样生效，结果在任务结束后通过 "
                    "task_output 返回"
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": ["read", "create", "edit", "delete", "rename"],
                        },
                        "path": {"type": "string"},
                        "newPath": {"type": "string"},
                        "is_artifact": {"type": "boolean"},
                    },
                    "required": ["type", "path"],
                },
            },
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
                    _COMMAND_DESCRIPTION,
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
        manager.register_session_finish(plugin.workspace_audit.clear_session)
        manager.register_session_cleanup(plugin.close_session)
        manager.register_session_cleanup(plugin.workspace_audit.clear_session)
        manager.register_closeable(plugin)
        return plugin


_COMMAND_DESCRIPTION = (
    "执行白名单内的沙盒命令。命令按分词规则解析引号与转义（或用 args 逐项传入），"
    "不经系统 shell，第一个词元必须精确命中白名单。当命令可能写出或修改文件时，"
    "必须通过 fileOperations 声明目标文件（即使保存路径写在代码变量里也要声明），"
    "并按需开启 scan_workspace 补报未声明的变更。"
    '示例：{"command":"python3","scan_workspace":true,'
    '"fileOperations":[{"type":"edit","path":"报告.xlsx"}]}；'
    "构建或批量输出落在某个目录时声明目录路径（不存在的目录以 / 结尾）："
    '{"command":"npm run build","fileOperations":[{"type":"create",'
    '"path":"dist/"}]}。'
    "递归 grep（带 -r/-R）会自动追加 --exclude-dir，跳过与 search_files 相同的默认排除目录"
    "（node_modules、.git、dist、build 等）；"
    "需要搜索这些目录时显式传入 --exclude-dir 或 --no-exclude-dir。"
)


def _declared_paths(declared: list[DeclaredOperation]) -> list[Path]:
    return [path for operation in declared for path in (operation.path, operation.new_path) if path]


def _merge_declared_operations(
    declared: list[DeclaredOperation], operations: dict[str, dict[str, Any]]
) -> int:
    """Merge artifact declarations; returns the number of artifact-bearing declarations."""
    declared_count = 0
    for operation in declared:
        if not operation.artifact or operation.path is None:
            continue
        declared_count += 1
        output: dict[str, Any] = {"type": operation.type, "path": str(operation.path)}
        if operation.new_path is not None:
            output["newPath"] = str(operation.new_path)
        target = operation.path
        if operation.type == "rename" and operation.new_path is not None:
            target = operation.new_path
        _add_metadata(target, output)
        operations.setdefault(f"{operation.type}|{operation.path}|{operation.new_path}", output)
    return declared_count


def _merge_scan_changes(
    changes: tuple[WorkspaceChange, ...],
    operations: dict[str, dict[str, Any]],
    attribution: Callable[[Path], bool] | None,
) -> int:
    """Merge scan-discovered changes, deduplicating against declarations.

    With an attribution probe (background tasks), edits without a session snapshot
    are skipped.
    """
    scanned_changes = 0
    for change in changes:
        if attribution is not None and change.type == "edit" and not attribution(change.path):
            continue
        key = f"{change.type}|{change.path}|null"
        if key in operations:
            continue
        output: dict[str, Any] = {
            "type": change.type,
            "path": str(change.path),
            "size": change.size,
            "mtime": change.mtime,
        }
        if change.sha256 is not None:
            output["sha256"] = change.sha256
        output["source"] = "workspace_scan"
        operations[key] = output
        scanned_changes += 1
    return scanned_changes


def _append_audit_node(
    result: dict[str, Any],
    audit: AuditResult,
    scanned_changes: int,
    declared_count: int,
    extra_reasons: list[str],
) -> None:
    result["workspace_audit"] = {
        "enabled": True,
        "complete": audit.complete and not extra_reasons,
        "degradation_reasons": [*audit.degradation_reasons, *extra_reasons],
        "scanned_entries": audit.scanned_entries,
        "scan_changes": scanned_changes,
        "declared_operations": declared_count,
        "note": AUDIT_NOTE,
    }


def _add_metadata(path: Path, output: dict[str, Any]) -> None:
    try:
        info = os.stat(path, follow_symlinks=False)
    except OSError:
        # A declared read/delete target may no longer exist; retain the declaration itself.
        return
    if stat.S_ISREG(info.st_mode):
        output["size"] = info.st_size
        output["mtime"] = info.st_mtime_ns // 1_000_000


def _list_directory_files(directory: Path) -> list[Path] | None:
    """Regular files under a declared directory; symlinks and ignored directories skipped."""
    if directory.is_symlink() or not directory.is_dir():
        return None
    files: list[Path] = []

    def walk(current: Path, depth: int) -> None:
        try:
            with os.scandir(current) as items:
                for item in items:
                    if item.is_symlink():
                        continue
                    if item.is_dir(follow_symlinks=False):
                        if not is_ignored_directory(item.name) and depth < _DIRECTORY_LIST_DEPTH:
                            walk(Path(item.path), depth + 1)
                    elif item.is_file(follow_symlinks=False):
                        files.append(Path(item.path))
        except OSError:
            # Keep what was listed; an unreadable or vanished directory yields None below.
            pass

    walk(directory, 0)
    files.sort(key=str)
    return files


def _as_boolean(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return isinstance(value, str) and value.lower() == "true"


def _should_scan(args: dict[str, Any], arguments: list[str]) -> bool:
    if "scan_workspace" in args:
        return args["scan_workspace"] is True
    if "scanWorkspace" in args:
        return args["scanWorkspace"] is True
    if not arguments:
        return False
    executable = Path(arguments[0]).name.lower()
    if executable in _INTERPRETERS:
        return True
    if executable in _BUILD_COMMANDS:
        return any(value.lower() in _BUILD_ACTIONS for value in arguments[1:])
    return False


def _handle(args: dict[str, Any]) -> str | None:
    value = args.get("process_handle") or args.get("handle")
    return value if isinstance(value, str) and value.strip() else None


def _with_default_grep_excludes(arguments: list[str]) -> list[str]:
    # A recursive grep otherwise walks dependency and build directories; the
    # caller's own --exclude-dir/--no-exclude-dir replaces the default.
    if not arguments or _base_executable_name(arguments[0]) != "grep":
        return arguments
    recursive = False
    for option in arguments[1:]:
        if option == "--":
            break
        if option in ("--recursive", "--dereference-recursive") or _GREP_SHORT_OPTIONS.fullmatch(
            option
        ):
            recursive = True
        elif option.startswith("--exclude-dir") or option.startswith("--no-exclude-dir"):
            return arguments
    if not recursive:
        return arguments
    return [
        arguments[0],
        *(f"--exclude-dir={name}" for name in FILE_SEARCH_SKIP_DIRS),
        *arguments[1:],
    ]


def _base_executable_name(executable: str) -> str:
    name = executable.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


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
