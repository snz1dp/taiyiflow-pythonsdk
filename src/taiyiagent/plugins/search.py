from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from typing import Any

from ..errors import redact
from ..models import ToolCall, ToolResult
from .definitions import tool_definition
from .manager import PluginManager

# Shared by search tools and the shell plugin's recursive grep rewrite; glob-style
# entries such as *.egg-info only take effect as grep --exclude-dir.
FILE_SEARCH_SKIP_DIRS = frozenset(
    """
    .git .svn .hg node_modules vendor bower_components .pnpm-store venv .venv env
    __pypackages__ .bundle Pods dist build out target bin obj .next .nuxt .output
    .turbo .quasar .idea .vscode .vs .eclipse .settings .cache __pycache__
    .parcel-cache .pytest_cache .mypy_cache .ruff_cache .tox .nox tmp temp .tmp
    coverage .nyc_output htmlcov .docker .terraform .serverless .DS_Store Thumbs.db
    desktop.ini .gradle .m2 .cocoapods .dart_tool .pub-cache .angular .svelte-kit
    .astro .snz1dp .eggs *.egg-info .gotestcache .tap
    """.split()
)

_BINARY_EXTENSIONS = frozenset(
    """
    .png .jpg .jpeg .gif .bmp .ico .webp .avif .tiff .tif .mp3 .mp4 .wav .ogg
    .flac .aac .avi .mov .wmv .flv .mkv .webm .zip .tar .gz .bz2 .xz .7z .rar
    .zst .exe .dll .so .dylib .a .o .obj .lib .pdf .doc .docx .xls .xlsx .ppt
    .pptx .woff .woff2 .ttf .eot .otf .class .pyc .pyo .jar .war .ear .sqlite
    .db .mdb .iso .img .dmg .bin .dat .lock .svg .wasm
    """.split()
)

_SEARCH_FILES_MAX_RESULTS = 200


class SearchPlugin:
    def __init__(
        self,
        sandbox_root: str | Path,
        *,
        max_results: int = 100,
        max_file_bytes: int = 1_000_000,
    ) -> None:
        if max_results <= 0 or max_file_bytes <= 0:
            raise ValueError("Search limits must be positive")
        self.root = Path(sandbox_root).expanduser().resolve()
        self.max_results = max_results
        self.max_file_bytes = max_file_bytes

    async def search(self, call: ToolCall, *, root: Path | None = None) -> ToolResult:
        workspace = (root or self.root).expanduser().resolve()
        return await asyncio.to_thread(self._search, call, workspace)

    def _search(self, call: ToolCall, workspace: Path) -> ToolResult:
        try:
            args = call.arguments_dict
            pattern = args.get("pattern")
            if not isinstance(pattern, str):
                raise ValueError("Missing 'pattern' argument")
            raw_path = args.get("path", ".")
            if not isinstance(raw_path, str):
                raise ValueError("path must be a string")
            root = (workspace / raw_path).resolve(strict=True)
            if not root.is_relative_to(workspace):
                raise ValueError("Path escapes sandbox")
            expression = re.compile(pattern if args.get("regex") is True else re.escape(pattern))
            matches: list[dict[str, Any]] = []
            truncated = False
            for directory, names, files in os.walk(root, followlinks=False):
                # The walk starts at root, so a root inside an excluded dir is still searched.
                names[:] = [
                    name
                    for name in names
                    if name not in FILE_SEARCH_SKIP_DIRS
                    and not (Path(directory) / name).is_symlink()
                    and (Path(directory) / name).resolve().is_relative_to(workspace)
                ]
                for name in sorted(files):
                    path = Path(directory) / name
                    if path.is_symlink() or not path.is_file():
                        continue
                    resolved = path.resolve()
                    if not resolved.is_relative_to(workspace):
                        continue
                    try:
                        if resolved.stat().st_size > self.max_file_bytes:
                            continue
                        content = resolved.read_text(encoding="utf-8")
                    except (OSError, UnicodeError):
                        continue
                    for line_number, line in enumerate(content.splitlines(), 1):
                        if expression.search(line):
                            matches.append(
                                {
                                    "file": str(resolved.relative_to(workspace)),
                                    "line": line_number,
                                    "content": line.strip(),
                                }
                            )
                            if len(matches) >= self.max_results:
                                truncated = True
                                break
                    if truncated:
                        break
                if truncated:
                    break
            return ToolResult.ok(
                call.id,
                {
                    "matches": matches,
                    "totalMatches": len(matches),
                    "truncated": truncated,
                },
            )
        except Exception as exc:
            return ToolResult.fail(call.id, f"Search failed: {redact(exc)}")

    async def glob(self, call: ToolCall, *, root: Path | None = None) -> ToolResult:
        workspace = (root or self.root).expanduser().resolve()
        return await asyncio.to_thread(self._glob, call, workspace)

    def _glob(self, call: ToolCall, workspace: Path) -> ToolResult:
        try:
            args = call.arguments_dict
            pattern = args.get("pattern")
            raw_path = args.get("path", ".")
            if (
                not isinstance(pattern, str)
                or not pattern
                or Path(pattern).is_absolute()
                or ".." in Path(pattern).parts
            ):
                raise ValueError("Missing or unsafe 'pattern' argument")
            if not isinstance(raw_path, str):
                raise ValueError("path must be a string")
            root = (workspace / raw_path).resolve(strict=True)
            if not root.is_relative_to(workspace) or not root.is_dir():
                raise ValueError("Path escapes sandbox or is not a directory")
            matches: list[str] = []
            truncated = False
            for path in sorted(root.glob(pattern)):
                if path.is_symlink() or not path.is_file():
                    continue
                resolved = path.resolve()
                if not resolved.is_relative_to(workspace):
                    continue
                matches.append(str(resolved.relative_to(workspace)))
                if len(matches) >= self.max_results:
                    truncated = True
                    break
            return ToolResult.ok(
                call.id,
                {"files": matches, "count": len(matches), "truncated": truncated},
            )
        except Exception as exc:
            return ToolResult.fail(call.id, f"Glob failed: {redact(exc)}")

    async def search_files(self, call: ToolCall, *, root: Path | None = None) -> ToolResult:
        workspace = (root or self.root).expanduser().resolve()
        return await asyncio.to_thread(self._search_files, call, workspace)

    def _search_files(self, call: ToolCall, workspace: Path) -> ToolResult:
        try:
            args = call.arguments_dict
            pattern = args.get("pattern")
            if not isinstance(pattern, str):
                raise ValueError("Missing 'pattern' argument")
            raw_path = args.get("path", ".")
            if not isinstance(raw_path, str):
                raise ValueError("path must be a string")
            root = (workspace / raw_path).resolve(strict=True)
            if not root.is_relative_to(workspace):
                raise ValueError("Path escapes sandbox")
            case_sensitive = _boolean(args, "caseSensitive", True)
            is_regexp = _boolean(args, "isRegexp", False)
            include_hidden = _boolean(args, "includeHidden", False)
            include_excluded_dirs = _boolean(args, "includeExcludedDirs", False)
            mode = args.get("outputMode")
            if mode not in {"files_with_matches", "count"}:
                mode = "content"
            max_results = _positive_int(args, "maxResults", _SEARCH_FILES_MAX_RESULTS)
            max_results = min(max_results, _SEARCH_FILES_MAX_RESULTS)
            offset = _positive_int(args, "offset", 0)
            expression = re.compile(
                pattern if is_regexp else re.escape(pattern),
                0 if case_sensitive else re.IGNORECASE,
            )
            glob_regex = _compile_glob(args.get("glob"))
            includes = _compile_globs(args.get("includePatterns"))
            excludes = _compile_globs(args.get("excludePatterns"))
            candidates = _candidates(root, include_hidden, include_excluded_dirs)
            matches: list[dict[str, Any]] = []
            file_counts: dict[str, int] = {}
            total = 0
            stopped = False
            for path in candidates:
                relative = path.name if root.is_file() else path.relative_to(root).as_posix()
                if glob_regex is not None and not glob_regex.match(relative):
                    continue
                if includes and not _matches_globs(includes, relative):
                    continue
                if _matches_globs(excludes, relative, ancestors=True):
                    continue
                if path.suffix.lower() in _BINARY_EXTENSIONS or (
                    not include_excluded_dirs and path.name in FILE_SEARCH_SKIP_DIRS
                ):
                    continue
                try:
                    with path.open("rb") as probe:
                        if b"\x00" in probe.read(512):
                            continue
                except OSError:
                    continue
                file_count = 0
                try:
                    with path.open("r", encoding="utf-8") as handle:
                        for line_number, line in enumerate(handle, 1):
                            if not expression.search(line):
                                continue
                            total += 1
                            file_count += 1
                            if mode == "content":
                                if total > offset and len(matches) < max_results:
                                    matches.append(
                                        {
                                            "path": path.relative_to(workspace).as_posix(),
                                            "relative_path": relative,
                                            "line": line_number,
                                            "text": line.rstrip(),
                                        }
                                    )
                                if len(matches) >= max_results:
                                    stopped = True
                                    break
                except (OSError, UnicodeError):
                    continue
                if mode == "files_with_matches" and file_count:
                    file_counts[relative] = file_count
                    if len(file_counts) >= max_results:
                        stopped = True
                if stopped:
                    break
            result: dict[str, Any] = {
                "root": "." if root == workspace else root.relative_to(workspace).as_posix(),
                "engine": "python",
                "output_mode": mode,
                "total_matches": total,
            }
            if mode == "content":
                result.update(
                    matches=matches,
                    count=len(matches),
                    offset=offset,
                    has_more=len(matches) >= max_results,
                )
            elif mode == "files_with_matches":
                result.update(
                    files=[
                        {"relative_path": name, "count": count}
                        for name, count in sorted(file_counts.items())
                    ],
                    count=len(file_counts),
                )
            else:
                result.update(matches=[], count=total)
            return ToolResult.ok(call.id, result)
        except Exception as exc:
            return ToolResult.fail(call.id, f"Search files failed: {redact(exc)}")

    @staticmethod
    def register(manager: PluginManager, sandbox_root: str | Path) -> SearchPlugin:
        plugin = SearchPlugin(sandbox_root)
        schema = {
            "pattern": {"type": "string"},
            "path": {"type": "string"},
            "regex": {"type": "boolean"},
        }
        for name in ("search", "grep"):
            manager.register(
                name,
                lambda context, call: plugin.search(call, root=context.workspace),
                definition=tool_definition(
                    name, "Search text in workspace files", schema, required=("pattern",)
                ),
            )
        manager.register(
            "glob_files",
            lambda context, call: plugin.glob(call, root=context.workspace),
            definition=tool_definition(
                "glob_files",
                "List sandbox files matching a glob pattern",
                {"pattern": {"type": "string"}, "path": {"type": "string"}},
                required=("pattern",),
            ),
        )
        manager.register(
            "search_files",
            lambda context, call: plugin.search_files(call, root=context.workspace),
            definition=tool_definition(
                "search_files",
                "Search workspace files with the platform search_files contract.",
                {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                    "caseSensitive": {"type": "boolean"},
                    "isRegexp": {"type": "boolean"},
                    "includeHidden": {"type": "boolean"},
                    "includeExcludedDirs": {"type": "boolean"},
                    "outputMode": {"type": "string"},
                    "maxResults": {"type": "integer"},
                    "offset": {"type": "integer"},
                    "glob": {"type": "string"},
                    "includePatterns": {"type": "array", "items": {"type": "string"}},
                    "excludePatterns": {"type": "array", "items": {"type": "string"}},
                },
                required=("pattern",),
            ),
        )
        return plugin


def _boolean(args: dict[str, Any], name: str, default: bool) -> bool:
    value = args.get(name)
    return value if isinstance(value, bool) else default


def _positive_int(args: dict[str, Any], name: str, default: int) -> int:
    value = args.get(name)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return default
    return value


def _compile_glob(value: Any) -> re.Pattern[str] | None:
    if not isinstance(value, str) or not value:
        return None
    return re.compile("^" + _glob_to_regex(value) + "$")


def _compile_globs(value: Any) -> list[tuple[re.Pattern[str], bool]]:
    if not isinstance(value, list):
        return []
    return [
        (regex, "/" in item)
        for item in value
        if isinstance(item, str) and (regex := _compile_glob(item)) is not None
    ]


def _matches_globs(
    filters: list[tuple[re.Pattern[str], bool]], relative: str, *, ancestors: bool = False
) -> bool:
    # ripgrep -g semantics: a pattern without a slash matches the file name at any depth.
    def hit(target: str) -> bool:
        name = target.rsplit("/", 1)[-1]
        return any(regex.match(target if has_slash else name) for regex, has_slash in filters)

    if hit(relative):
        return True
    if not ancestors:
        return False
    index = relative.rfind("/")
    while index > 0:
        if hit(relative[:index]):
            return True
        index = relative.rfind("/", 0, index)
    return False


def _candidates(root: Path, include_hidden: bool, include_excluded_dirs: bool) -> list[Path]:
    if root.is_file():
        return [] if root.is_symlink() else [root]
    candidates: list[Path] = []
    for directory, names, files in os.walk(root, followlinks=False):
        dirpath = Path(directory)
        names[:] = [
            name
            for name in names
            if (include_excluded_dirs or name not in FILE_SEARCH_SKIP_DIRS)
            and (include_hidden or not name.startswith("."))
            and not (dirpath / name).is_symlink()
        ]
        for name in files:
            if (not include_excluded_dirs and name in FILE_SEARCH_SKIP_DIRS) or (
                not include_hidden and name.startswith(".")
            ):
                continue
            path = dirpath / name
            if path.is_symlink() or not path.is_file():
                continue
            candidates.append(path)
    candidates.sort()
    return candidates


def _glob_to_regex(pattern: str) -> str:
    # Follows the Java translation: `**/` matches zero directories, and +()|^$ are
    # escaped literally (Electron leaves them as regex metacharacters).
    parts: list[str] = []
    i = 0
    while i < len(pattern):
        char = pattern[i]
        if char == "*":
            if pattern.startswith("**/", i):
                parts.append("(?:.*/)?")
                i += 3
            elif pattern.startswith("**", i):
                parts.append(".*")
                i += 2
            else:
                parts.append("[^/]*")
                i += 1
        elif char == "?":
            parts.append("[^/]")
            i += 1
        elif char == "{":
            close = _matching_brace(pattern, i)
            if close < 0:
                parts.append(re.escape(char))
                i += 1
            else:
                alternatives = _split_alternatives(pattern[i + 1 : close])
                parts.append("(?:" + "|".join(_glob_to_regex(a) for a in alternatives) + ")")
                i = close + 1
        elif char == "[":
            close = _class_end(pattern, i)
            if close < 0:
                parts.append("\\[")
                i += 1
            else:
                body = pattern[i + 1 : close]
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append("[" + body + "]")
                i = close + 1
        elif char in ".\\+()^$|]":
            parts.append("\\" + char)
            i += 1
        else:
            parts.append(char)
            i += 1
    return "".join(parts)


def _matching_brace(pattern: str, start: int) -> int:
    depth = 0
    for index in range(start, len(pattern)):
        if pattern[index] == "{":
            depth += 1
        elif pattern[index] == "}":
            depth -= 1
            if depth == 0:
                return index
    return -1


def _split_alternatives(inner: str) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    for char in inner:
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    return parts


def _class_end(pattern: str, start: int) -> int:
    index = start + 1
    if index < len(pattern) and pattern[index] in "!^":
        index += 1
    if index < len(pattern) and pattern[index] == "]":
        index += 1
    while index < len(pattern):
        if pattern[index] == "]":
            return index
        index += 1
    return -1
