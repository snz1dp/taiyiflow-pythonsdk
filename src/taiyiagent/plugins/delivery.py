from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import redact
from ..hooks import ToolExecutionHook
from ..models import ToolCall, ToolResult
from ..transport import UploadedFile
from .definitions import tool_definition
from .manager import PluginManager

log = logging.getLogger(__name__)

MAX_DELIVERED_FILES = 10
DELIVER_FILE_TOOL = "deliver_file"
DELIVER_FILE_DESCRIPTION = (
    "Deliver workspace files to the user who dispatched the task. Call it whenever the "
    "user asks for a file to be sent to them; each file is uploaded immediately."
)
DELIVER_PROMPT_HINT = "需要交给用户的文件，请调用 deliver_file 工具发送给用户。"

FileUploader = Callable[[str, str, Path], Awaitable[UploadedFile]]


@dataclass
class _DeliveredFile:
    path: Path
    size: int
    remote_path: str = ""


@dataclass
class _TaskFiles:
    session_id: str
    flow_id: str
    workspace: Path
    files: dict[str, _DeliveredFile] = field(default_factory=dict)


class FileDelivery(ToolExecutionHook):
    """Collects files produced by a dispatched task and uploads them to its session.

    Two sources feed the same per-session ledger: tool results that report a written
    file (file write/edit, browser screenshot, media uploads) and explicit
    ``deliver_file`` calls. The ledger dedupes by local path, so a file delivered
    explicitly is never uploaded again by the automatic flush.
    """

    def __init__(self, upload: FileUploader) -> None:
        self._upload = upload
        self._tasks: dict[str, _TaskFiles] = {}

    def begin(self, session_id: str, flow_id: str, workspace: Path) -> None:
        if session_id:
            self._tasks[session_id] = _TaskFiles(session_id, flow_id, workspace)

    def discard(self, session_id: str) -> None:
        self._tasks.pop(session_id, None)

    async def after(self, session_id: str, tool_call: ToolCall, result: ToolResult) -> ToolResult:
        task = self._tasks.get(session_id)
        if task is not None and result.success and isinstance(result.result, dict):
            self._collect(task, tool_call.name, result.result)
        return result

    def _collect(self, task: _TaskFiles, tool_name: str, data: Mapping[str, Any]) -> None:
        name = tool_name.removeprefix("c_local_")
        if name == "write_file" and data.get("written") is True:
            self._record(task, data.get("path"))
        elif (
            name == "file_edit" and data.get("status") == "applied" and data.get("changed") is True
        ):
            self._record(task, data.get("path"))
        elif name.endswith("screenshot"):
            self._record(task, data.get("path"))
        uploaded = data.get("uploaded_files")
        if isinstance(uploaded, list):
            for item in uploaded:
                if not isinstance(item, Mapping):
                    continue
                record = self._record(task, item.get("local_path"))
                remote_path = item.get("remote_path")
                if record is not None and isinstance(remote_path, str) and remote_path.strip():
                    record.remote_path = remote_path

    def _record(self, task: _TaskFiles, raw_path: object) -> _DeliveredFile | None:
        if not isinstance(raw_path, str) or not raw_path.strip():
            return None
        candidate = Path(raw_path.strip())
        path = candidate if candidate.is_absolute() else task.workspace / candidate
        try:
            resolved = path.resolve(strict=True)
            inside = resolved.is_relative_to(task.workspace.resolve(strict=True))
        except OSError:
            return None
        if not inside or not resolved.is_file():
            return None
        existing = task.files.get(str(resolved))
        if existing is not None:
            return existing
        if len(task.files) >= MAX_DELIVERED_FILES:
            log.info(
                "Task file delivery cap (%d) reached; %s is not delivered",
                MAX_DELIVERED_FILES,
                resolved.name,
            )
            return None
        created = _DeliveredFile(resolved, resolved.stat().st_size)
        task.files[str(resolved)] = created
        return created

    def register(self, manager: PluginManager) -> None:
        async def handler(context: Any, call: ToolCall) -> ToolResult:
            return await self.deliver(context, call)

        manager.register(
            DELIVER_FILE_TOOL,
            handler,
            definition=tool_definition(
                DELIVER_FILE_TOOL,
                DELIVER_FILE_DESCRIPTION,
                {
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Workspace file paths (relative or absolute) to deliver",
                    },
                },
                required=("paths",),
            ),
        )

    async def deliver(self, context: Any, call: ToolCall) -> ToolResult:
        raw = call.arguments_dict.get("paths")
        paths = raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []
        if not paths or not all(isinstance(item, str) and item.strip() for item in paths):
            return ToolResult.fail(call.id, "Missing or invalid 'paths' argument")
        task = self._tasks.get(context.session_id)
        if task is None:
            workspace = Path(context.workspace) if context.workspace else None
            if workspace is None:
                return ToolResult.fail(call.id, "deliver_file requires a session workspace")
            task = _TaskFiles(context.session_id, context.flow_id or "", workspace)
        delivered: list[dict[str, Any]] = []
        failures: list[dict[str, str]] = []
        for raw_path in paths:
            record = self._record(task, str(raw_path))
            if record is None:
                failures.append(
                    {
                        "path": str(raw_path),
                        "error": "File is missing or the delivery limit is reached",
                    }
                )
                continue
            try:
                remote = await self._ensure_uploaded(task, record)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("deliver_file upload failed for %s: %s", record.path.name, redact(exc))
                failures.append({"path": str(raw_path), "error": redact(exc)})
                continue
            delivered.append(_file_entry(record, remote))
        result: dict[str, Any] = {"delivered": delivered}
        if failures:
            result["failed"] = failures
        return ToolResult.ok(call.id, result)

    async def _ensure_uploaded(self, task: _TaskFiles, record: _DeliveredFile) -> str:
        if record.remote_path:
            return record.remote_path
        uploaded = await self._upload(task.flow_id, task.session_id, record.path)
        record.remote_path = uploaded.file_path
        record.size = record.path.stat().st_size
        return record.remote_path

    async def flush(self, session_id: str) -> list[dict[str, Any]]:
        """Upload the files collected so far; a failure drops the file, never the task."""
        task = self._tasks.pop(session_id, None)
        if task is None:
            return []
        files: list[dict[str, Any]] = []
        for record in task.files.values():
            try:
                remote = await self._ensure_uploaded(task, record)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Task output upload failed for %s: %s", record.path.name, redact(exc))
                continue
            files.append(_file_entry(record, remote))
        return files


def _file_entry(record: _DeliveredFile, remote_path: str) -> dict[str, Any]:
    return {"file_path": remote_path, "name": record.path.name, "size": record.size}
