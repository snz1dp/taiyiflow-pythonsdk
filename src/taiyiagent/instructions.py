from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

MAX_FILE_SIZE = 256 * 1024
MAX_TOTAL_SIZE = 1024 * 1024

_KNOWN_FILES = ("CLAUDE.md", "AGENTS.md", ".github/copilot-instructions.md")
_PROJECT_PRIORITY = 20
_LOCAL_PRIORITY = 25


@dataclass(frozen=True)
class _Layer:
    scope: str
    file_path: str
    content: str
    priority: int
    position: int


def load_client_instructions(
    directories: Sequence[str | Path], *, files: Sequence[str | Path] = ()
) -> dict[str, Any] | None:
    """Build the client_instructions package from explicitly configured directories
    only; no managed/user/home discovery. Paths are disclosed relative to their
    configured directory, never as absolute local paths.

    ``files`` are read one by one (``project`` scope, disclosed by file name) ahead
    of the directories, so a caller can pin a single file such as an ``AGENTS.md``.
    """
    if not directories and not files:
        return None
    layers: list[_Layer] = []
    position = 0
    for file in files:
        layer = _read_layer(Path(file), _PROJECT_PRIORITY, position)
        if layer is not None:
            layers.append(layer)
            position += 1
    for directory in directories:
        # Resolve symlinks in the configured root itself so containment checks
        # compare real paths (Q13/M4); a root that cannot be resolved is skipped.
        try:
            root = Path(directory).expanduser().resolve(strict=True)
        except OSError:
            continue
        if not root.is_dir():
            continue
        for known_file in _KNOWN_FILES:
            for relative, scope, priority in (
                (known_file, "project", _PROJECT_PRIORITY),
                (_local_variant(known_file), "local", _LOCAL_PRIORITY),
            ):
                layer = _discover(root, relative, scope, priority, position)
                if layer is not None:
                    layers.append(layer)
                    position += 1
    layers.sort(key=lambda layer: (layer.priority, layer.position))

    serializable: list[dict[str, Any]] = []
    parts: list[str] = []
    total_size = 0
    for layer in layers:
        # Budget counts content characters (Java UTF-16 length), not bytes nor merged
        # headers; exceeding it drops the remaining layers rather than slicing.
        if total_size + len(layer.content) > MAX_TOTAL_SIZE:
            log.warning(
                "client_instructions total size limit (%s) reached, truncating at %s",
                MAX_TOTAL_SIZE,
                layer.file_path,
            )
            break
        serializable.append(
            {
                "scope": layer.scope,
                "filePath": layer.file_path,
                "content": layer.content,
                "priority": layer.priority,
            }
        )
        parts.append(
            f"[Instructions from {layer.file_path} ({layer.scope}, "
            f"priority {layer.priority})]\n{layer.content}"
        )
        total_size += len(layer.content)
    if not serializable:
        return None
    return {"layers": serializable, "merged": "\n\n".join(parts)}


def merge_client_instructions(existing: Any, text: str) -> str | dict[str, Any]:
    """Append one more piece of text to a client_instructions value, which the
    server may receive as plain text or as the package built above."""
    if existing is None or (isinstance(existing, str) and not existing.strip()):
        return text
    if isinstance(existing, str):
        return f"{existing.rstrip()}\n\n{text}"
    if isinstance(existing, dict):
        merged = existing.get("merged")
        base = merged.rstrip() if isinstance(merged, str) and merged.strip() else ""
        return {**existing, "merged": f"{base}\n\n{text}" if base else text}
    return existing


def _discover(
    root: Path, relative_file: str, scope: str, priority: int, position: int
) -> _Layer | None:
    file = Path(os.path.normpath(root / relative_file))
    if not file.is_relative_to(root):
        return None
    try:
        # Resolve symlinks before reading and re-check containment against the
        # resolved root: a link pointing outside the directory is skipped, the
        # same semantics as the File plugin (Q13/M4).
        resolved = file.resolve(strict=True)
        if not resolved.is_relative_to(root) or not resolved.is_file():
            return None
        if resolved.stat().st_size > MAX_FILE_SIZE:
            return None
        content = resolved.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    if not content:
        return None
    return _Layer(scope, relative_file, content, priority, position)


def _read_layer(file: Path, priority: int, position: int) -> _Layer | None:
    try:
        resolved = file.resolve(strict=True)
        if not resolved.is_file() or resolved.stat().st_size > MAX_FILE_SIZE:
            return None
        content = resolved.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    if not content:
        return None
    return _Layer("project", resolved.name, content, priority, position)


def _local_variant(known_file: str) -> str:
    stem, dot, extension = known_file.rpartition(".")
    return f"{stem}.local{dot}{extension}"
