from __future__ import annotations

import asyncio
import codecs
import hashlib
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from ..errors import redact
from ..models import ToolCall, ToolResult
from .definitions import tool_definition
from .manager import PluginManager
from .workspace import TEMPORARY_PREFIX, TEMPORARY_SUFFIX, WorkspaceAudit


class FilePlugin:
    def __init__(
        self,
        sandbox_root: str | Path,
        *,
        max_file_bytes: int = 1_000_000,
        workspace_audit: WorkspaceAudit | None = None,
    ) -> None:
        if max_file_bytes <= 0:
            raise ValueError("max_file_bytes must be positive")
        self.root = Path(sandbox_root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.max_file_bytes = max_file_bytes
        self.workspace_audit = workspace_audit

    async def read_file(self, call: ToolCall, *, root: Path | None = None) -> ToolResult:
        return await asyncio.to_thread(self._read_file, call, self._workspace(root))

    async def write_file(
        self, call: ToolCall, *, root: Path | None = None, session_id: str = ""
    ) -> ToolResult:
        return await asyncio.to_thread(self._write_file, call, self._workspace(root), session_id)

    async def edit_file(
        self, call: ToolCall, *, root: Path | None = None, session_id: str = ""
    ) -> ToolResult:
        return await asyncio.to_thread(self._edit_file, call, self._workspace(root), session_id)

    def _mark_snapshot(self, session_id: str, path: Path) -> None:
        # A write snapshot lets the shell workspace scan attribute later edits of this
        # file to the session (background tasks report only attributed edits).
        if self.workspace_audit is not None:
            self.workspace_audit.mark_snapshot(session_id, path)

    async def list_files(self, call: ToolCall, *, root: Path | None = None) -> ToolResult:
        return await asyncio.to_thread(self._list_files, call, self._workspace(root))

    def _workspace(self, root: Path | None) -> Path:
        if root is None:
            return self.root
        workspace = root.expanduser().resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        return workspace

    def _read_file(self, call: ToolCall, root: Path) -> ToolResult:
        try:
            args = call.arguments_dict
            path = self._required_string(args, "path")
            target = self._resolve_existing(path, root)
            if not target.is_file():
                raise ValueError(f"Not a file: {path}")
            start_line = _positive_int(args.get("start_line"), "start_line")
            end_line = _positive_int(args.get("end_line"), "end_line")
            if start_line is not None and end_line is not None and end_line < start_line:
                raise ValueError("end_line must not be smaller than start_line")
            max_bytes = _positive_int(args.get("max_bytes"), "max_bytes")
            limit = min(max_bytes, self.max_file_bytes) if max_bytes else self.max_file_bytes
            total_bytes = target.stat().st_size
            if total_bytes > self.max_file_bytes:
                raise ValueError("File exceeds the configured size limit")
            raw = target.read_bytes()
            if _looks_binary(raw):
                return ToolResult.ok(
                    call.id,
                    {
                        "path": str(target),
                        "binary": True,
                        "content": "",
                        "size": len(raw),
                        "total_bytes": total_bytes,
                        "sha256": _sha256(raw),
                    },
                )
            text, encoding = _decode_text(raw)
            lines = text.splitlines()
            total_lines = len(lines)
            begin = start_line if start_line is not None else 1
            finish = end_line if end_line is not None else total_lines
            window = lines[begin - 1 : finish] if begin <= total_lines else []
            content = "\n".join(window)
            truncated = False
            if len(content.encode("utf-8")) > limit:
                content = _safe_truncate(content, limit)
                truncated = True
            result: dict[str, Any] = {
                "path": str(target),
                "content": content,
                "size": len(raw),
                "sha256": _sha256(raw),
                "encoding": encoding,
                "total_lines": total_lines,
                "total_bytes": total_bytes,
                "binary": False,
            }
            if start_line is not None or end_line is not None:
                result["start_line"] = begin
                result["end_line"] = min(finish, total_lines)
            if truncated:
                result["truncated"] = True
            return ToolResult.ok(call.id, result)
        except Exception as exc:
            return ToolResult.fail(call.id, f"Read failed: {redact(exc)}")

    def _write_file(self, call: ToolCall, root: Path, session_id: str = "") -> ToolResult:
        temporary: Path | None = None
        try:
            args = call.arguments_dict
            path = self._required_string(args, "path")
            mode = args.get("mode", "overwrite")
            if mode not in {"create", "overwrite", "append"}:
                raise ValueError("mode must be create, overwrite or append")
            content = self._required_string(args, "content", allow_empty=True).encode("utf-8")
            target = self._resolve_writable(path, root)
            if mode == "create" and target.exists():
                raise ValueError("File already exists; use mode=overwrite or mode=append")
            if mode == "append" and target.exists():
                content = target.read_bytes() + content
            if len(content) > self.max_file_bytes:
                raise ValueError("File exceeds the configured size limit")
            temporary = self._atomic_write(target, content)
            self._mark_snapshot(session_id, target)
            return ToolResult.ok(
                call.id,
                {
                    "path": str(target),
                    "written": True,
                    "mode": mode,
                    "size": len(content),
                    "sha256_after": _sha256(content),
                },
            )
        except Exception as exc:
            return ToolResult.fail(call.id, f"Write failed: {redact(exc)}")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _edit_file(self, call: ToolCall, root: Path, session_id: str = "") -> ToolResult:
        temporary: Path | None = None
        try:
            args = call.arguments_dict
            path = self._required_string(args, "path")
            old_string = self._required_string(args, "old_string")
            new_string = self._required_string(args, "new_string", allow_empty=True)
            if not old_string:
                raise ValueError("old_string must not be empty")
            target = self._resolve_writable(path, root)
            before_bytes = self._read_bytes(target)
            before_hash = _sha256(before_bytes)
            expected = args.get("expected_sha256_before")
            if isinstance(expected, str) and expected and expected.lower() != before_hash:
                return _edit_conflict(
                    call,
                    target,
                    "STALE_CONTENT",
                    before_hash,
                    "Expected content SHA-256 does not match current content",
                    before_bytes=before_bytes,
                    old_string=old_string,
                    new_string=new_string,
                )
            before = before_bytes.decode("utf-8")
            matched_old, matched_new, normalized = _adapt_line_endings(
                before, old_string, new_string
            )
            occurrences = before.count(matched_old)
            replace_all = args.get("replace_all") is True
            dry_run = args.get("dry_run") is True
            if occurrences == 0:
                return _edit_conflict(
                    call,
                    target,
                    "MATCH_NOT_FOUND",
                    before_hash,
                    "old_string was not found",
                    before_bytes=before_bytes,
                    old_string=old_string,
                    new_string=new_string,
                )
            if occurrences > 1 and not replace_all:
                return _edit_conflict(
                    call,
                    target,
                    "AMBIGUOUS_MATCH",
                    before_hash,
                    "old_string is ambiguous; add context or set replace_all=true",
                    before_bytes=before_bytes,
                    old_string=old_string,
                    new_string=new_string,
                )
            after = before.replace(matched_old, matched_new, -1 if replace_all else 1)
            after_bytes = after.encode("utf-8")
            if len(after_bytes) > self.max_file_bytes:
                raise ValueError("File exceeds the configured size limit")
            if not dry_run and after != before:
                temporary = self._atomic_write(target, after_bytes, before_hash)
                self._mark_snapshot(session_id, target)
            result: dict[str, Any] = {
                "status": "applied",
                "path": str(target),
                "dry_run": dry_run,
                "replacements": occurrences if replace_all else 1,
                "occurrences": occurrences,
                "replace_all": replace_all,
                "bytes_before": len(before_bytes),
                "bytes_after": len(after_bytes),
                "sha256_before": before_hash,
                "sha256_after": _sha256(after_bytes),
                "changed": after != before,
            }
            if normalized:
                result["normalized_old_string_match"] = True
            return ToolResult.ok(call.id, result)
        except Exception as exc:
            return ToolResult.fail(call.id, f"Edit failed: {redact(exc)}")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _list_files(self, call: ToolCall, root: Path) -> ToolResult:
        try:
            args = call.arguments_dict
            raw_path = args.get("path", ".")
            if not isinstance(raw_path, str):
                raise ValueError("path must be a string")
            target = self._resolve_existing(raw_path, root)
            if not target.is_dir():
                raise ValueError(f"Not a directory: {raw_path}")
            # lstat never follows symlinks: a link is reported by its own name
            # with size 0, not by the target's metadata (Q13/L6).
            files = []
            for item in sorted(target.iterdir(), key=lambda value: value.name):
                info = item.lstat()
                files.append(
                    {
                        "name": item.name,
                        "directory": stat.S_ISDIR(info.st_mode),
                        "size": info.st_size if stat.S_ISREG(info.st_mode) else 0,
                    }
                )
            return ToolResult.ok(call.id, {"path": str(target), "files": files})
        except Exception as exc:
            return ToolResult.fail(call.id, f"List failed: {redact(exc)}")

    def _resolve_existing(self, raw_path: str, root: Path) -> Path:
        candidate = (root / raw_path).resolve(strict=True)
        self._require_inside(candidate, raw_path, root)
        return candidate

    def _resolve_writable(self, raw_path: str, root: Path) -> Path:
        candidate = Path(os.path.normpath(root / raw_path))
        self._require_inside(candidate, raw_path, root)
        if candidate == root:
            raise ValueError("Path does not identify a file")
        ancestor = candidate.parent
        while not ancestor.exists():
            if ancestor == ancestor.parent:
                raise ValueError("Path has no existing sandbox ancestor")
            ancestor = ancestor.parent
        self._require_inside(ancestor.resolve(strict=True), raw_path, root)
        candidate.parent.mkdir(parents=True, exist_ok=True)
        real_parent = candidate.parent.resolve(strict=True)
        self._require_inside(real_parent, raw_path, root)
        target = real_parent / candidate.name
        if target.is_symlink():
            raise ValueError("Symbolic link writes are not allowed")
        if target.exists() and not target.is_file():
            raise ValueError("Write target is not a regular file")
        return target

    def _require_inside(self, candidate: Path, raw_path: str, root: Path) -> None:
        if not candidate.is_relative_to(root):
            raise ValueError(f"Path escapes sandbox: {raw_path}")

    def _read_bytes(self, path: Path) -> bytes:
        if path.stat().st_size > self.max_file_bytes:
            raise ValueError("File exceeds the configured size limit")
        return path.read_bytes()

    def _atomic_write(
        self, target: Path, content: bytes, expected_before_hash: str | None = None
    ) -> Path:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=TEMPORARY_PREFIX, suffix=TEMPORARY_SUFFIX, dir=target.parent
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.chmod(temporary, target.stat().st_mode if target.exists() else 0o600)
            if expected_before_hash is not None:
                current_hash = _sha256(target.read_bytes()) if target.exists() else None
                if current_hash != expected_before_hash:
                    raise ValueError(
                        "File content changed before the atomic edit could be committed"
                    )
            if target.is_symlink() or not temporary.parent.samefile(target.parent):
                raise ValueError("Atomic write target failed sandbox validation")
            os.replace(temporary, target)
            return temporary
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    @staticmethod
    def _required_string(args: dict[str, Any], name: str, *, allow_empty: bool = False) -> str:
        value = args.get(name)
        if not isinstance(value, str) or (not allow_empty and not value):
            raise ValueError(f"Missing or invalid '{name}' argument")
        return value

    @staticmethod
    def register(
        manager: PluginManager,
        sandbox_root: str | Path,
        *,
        workspace_audit: WorkspaceAudit | None = None,
    ) -> FilePlugin:
        plugin = FilePlugin(sandbox_root, workspace_audit=workspace_audit)
        path_schema = {"path": {"type": "string"}}
        entries = (
            (
                "read_file",
                "Read a text file inside the workspace with optional line window, "
                "byte limit and automatic encoding detection",
                {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "minimum": 1},
                    "end_line": {"type": "integer", "minimum": 1},
                    "max_bytes": {"type": "integer", "minimum": 1},
                },
                ("path",),
                lambda context, call: plugin.read_file(call, root=context.workspace),
            ),
            (
                "write_file",
                "Write a UTF-8 file inside the workspace; mode=create fails when the "
                "file exists, mode=append appends, default overwrite replaces",
                {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "mode": {"type": "string", "enum": ["create", "overwrite", "append"]},
                },
                ("path", "content"),
                lambda context, call: plugin.write_file(
                    call, root=context.workspace, session_id=context.session_id
                ),
            ),
            (
                "file_edit",
                "Edit a UTF-8 file with exact string replacement",
                {
                    "path": {"type": "string"},
                    "old_string": {"type": "string"},
                    "new_string": {"type": "string"},
                    "expected_sha256_before": {"type": "string"},
                    "dry_run": {"type": "boolean"},
                    "replace_all": {"type": "boolean"},
                },
                ("path", "old_string", "new_string"),
                lambda context, call: plugin.edit_file(
                    call, root=context.workspace, session_id=context.session_id
                ),
            ),
            (
                "list_files",
                "List files inside the workspace",
                path_schema,
                (),
                lambda context, call: plugin.list_files(call, root=context.workspace),
            ),
        )
        for name, description, properties, required, handler in entries:
            manager.register(
                name,
                handler,
                definition=tool_definition(name, description, properties, required=required),
            )
        return plugin


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _positive_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _looks_binary(raw: bytes) -> bool:
    # BOM-prefixed UTF-16/32 files legitimately contain NUL bytes; detect them first.
    if raw.startswith(
        (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE, codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)
    ):
        return False
    return b"\x00" in raw[:512]


def _decode_text(raw: bytes) -> tuple[str, str]:
    for bom, encoding in (
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF32_LE, "utf-32"),
        (codecs.BOM_UTF32_BE, "utf-32"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if raw.startswith(bom):
            return raw.decode(encoding), encoding
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass
    # gb18030 accepts nearly any byte sequence, so try the stricter Big5 first;
    # simplified-Chinese text fails Big5 and falls through to gb18030.
    for encoding in ("big5", "gb18030"):
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8 (lossy)"


def _safe_truncate(content: str, limit: int) -> str:
    encoded = content.encode("utf-8")[:limit]
    return encoded.decode("utf-8", errors="ignore")


def _edit_conflict(
    call: ToolCall,
    path: Path,
    reason: str,
    current_hash: str,
    message: str,
    *,
    before_bytes: bytes | None = None,
    old_string: str | None = None,
    new_string: str | None = None,
) -> ToolResult:
    """Conflict result with prefetch + retry hint (Phase 18.4).

    ``prefetched_read`` carries the current file content so the model can compose
    the next edit without another read_file round trip; ``retry_hint`` recommends
    the exact arguments for that retry.
    """
    result = ToolResult.fail(call.id, message)
    payload: dict[str, Any] = {
        "status": "conflict",
        "reason": reason,
        "path": str(path),
        "sha256_before": current_hash,
    }
    if before_bytes is not None and b"\x00" not in before_bytes[:512]:
        text, encoding = _decode_text(before_bytes)
        lines = text.splitlines()
        payload["prefetched_read"] = {
            "content": text,
            "encoding": encoding,
            "total_lines": len(lines),
            "total_bytes": len(before_bytes),
            "sha256": current_hash,
        }
        excerpt = _nearest_excerpt(lines, old_string or "")
        if excerpt:
            payload["nearest_excerpt"] = excerpt
        recommended: dict[str, Any] = {
            "path": str(path),
            "expected_sha256_before": current_hash,
        }
        if old_string is not None:
            recommended["old_string"] = old_string
        if new_string is not None:
            recommended["new_string"] = new_string
        hint = (
            "Re-read prefetched_read.content, adjust old_string to the current text, "
            "then retry file_edit with recommended_args (update expected_sha256_before)."
        )
        if reason == "AMBIGUOUS_MATCH":
            recommended["replace_all"] = True
            hint = (
                "old_string matches multiple locations; add surrounding context to "
                "old_string, or retry with replace_all=true as in recommended_args."
            )
        payload["retry_hint"] = {"message": hint, "recommended_args": recommended}
    result.result = payload
    return result


def _nearest_excerpt(lines: list[str], old_string: str) -> dict[str, Any] | None:
    """Locate the line closest to old_string's first line for a numbered excerpt."""
    needle = old_string.splitlines()[0].strip() if old_string.strip() else ""
    if not needle:
        return None
    best_index: int | None = None
    for index, line in enumerate(lines):
        if needle in line:
            best_index = index
            break
    if best_index is None:
        # Fall back to the first non-empty line so the model still gets an anchor.
        best_index = next((i for i, line in enumerate(lines) if line.strip()), None)
    if best_index is None:
        return None
    start = max(0, best_index - 2)
    end = min(len(lines), best_index + 3)
    return {
        "start_line": start + 1,
        "end_line": end,
        "lines": [{"line": offset + 1, "content": lines[offset]} for offset in range(start, end)],
    }


def _adapt_line_endings(content: str, old: str, new: str) -> tuple[str, str, bool]:
    if old in content:
        return old, new, False
    normalized_old = old.replace("\r\n", "\n")
    normalized_new = new.replace("\r\n", "\n")
    if normalized_old != old and normalized_old in content:
        return normalized_old, normalized_new, True
    crlf_old = normalized_old.replace("\n", "\r\n")
    if crlf_old != old and crlf_old in content:
        return crlf_old, normalized_new.replace("\n", "\r\n"), True
    return old, new, False
