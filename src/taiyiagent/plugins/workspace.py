"""Bounded workspace metadata baselines for best-effort artifact discovery (XD-A).

The audit keeps metadata only: it is not a transaction log and offers no
rollback. Symbolic links and well-known dependency, build, cache, state and
credential directories are excluded. Hitting a scan limit or observing a
concurrent mutation marks the result incomplete instead of presenting a
partial scan as an empty change set.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

AUDIT_NOTE = "Best-effort filtered workspace metadata diff; not a complete transaction record."
IGNORED_DIRECTORIES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "dist",
        "build",
        "out",
        "target",
        "third_party",
        "__pycache__",
        ".venv",
        "venv",
        ".cache",
        ".snz1dp",
        "coverage",
        ".idea",
        ".vscode",
        ".next",
        ".nuxt",
        ".gradle",
        "state",
        "state-dir",
        ".state",
        ".taiyiflow",
        "credentials",
        ".credentials",
        "credential-store",
        ".credential-store",
        "secrets",
        ".secrets",
    }
)
MAX_SNAPSHOT_PATHS_PER_SESSION = 10_000

TEMPORARY_PREFIX = ".taiyiflow-"
TEMPORARY_SUFFIX = ".tmp"
_HASH_CHUNK_BYTES = 8192
_MIB = 1024 * 1024


def is_ignored_directory(name: str | None) -> bool:
    return name is not None and name in IGNORED_DIRECTORIES


@dataclass(frozen=True, slots=True)
class AuditLimits:
    """Scan budgets. Hashing is an additional, separately bounded candidate-only step."""

    max_depth: int = 12
    max_entries: int = 20_000
    max_scan_millis: int = 250
    max_hashes: int = 256
    max_hash_bytes: int = 16 * _MIB

    def __post_init__(self) -> None:
        if (
            min(
                self.max_depth,
                self.max_entries,
                self.max_scan_millis,
                self.max_hashes,
                self.max_hash_bytes,
            )
            < 0
        ):
            raise ValueError("Workspace audit limits must be non-negative")


@dataclass(frozen=True, slots=True)
class FileMetadata:
    size: int
    mtime: int


@dataclass(frozen=True, slots=True)
class WorkspaceScan:
    """A complete or explicitly degraded scan; a degraded scan never exposes entries."""

    complete: bool
    degradation_reasons: tuple[str, ...] = ()
    entries: Mapping[Path, FileMetadata] = field(default_factory=dict)
    scanned_entries: int = 0

    def __post_init__(self) -> None:
        if self.complete and self.degradation_reasons:
            raise ValueError("A complete scan cannot have degradation reasons")
        if not self.complete and not self.degradation_reasons:
            raise ValueError("A degraded scan requires a reason")

    @staticmethod
    def degraded(reason: str, scanned_entries: int = 0) -> WorkspaceScan:
        return WorkspaceScan(False, (reason,), {}, scanned_entries)


@dataclass(frozen=True, slots=True)
class WorkspaceChange:
    """Artifact-oriented change metadata; ``None`` size/mtime/hash denote unavailable values."""

    type: str
    path: Path
    size: int | None
    mtime: int | None
    sha256: str | None


@dataclass(frozen=True, slots=True)
class AuditResult:
    """Diff output; ``complete=False`` always comes with one or more degradation reasons."""

    complete: bool
    degradation_reasons: tuple[str, ...] = ()
    changes: tuple[WorkspaceChange, ...] = ()
    scanned_entries: int = 0

    def __post_init__(self) -> None:
        if self.complete and self.degradation_reasons:
            raise ValueError("A complete audit cannot have degradation reasons")
        if not self.complete and not self.degradation_reasons:
            raise ValueError("A degraded audit requires a reason")

    @staticmethod
    def degraded(reason: str, scanned_entries: int = 0) -> AuditResult:
        return AuditResult(False, (reason,), (), scanned_entries)


class _ScanDegraded(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_Bucket = tuple[str, str]


def _bucket(session_id: str | None, run_id: str | None) -> _Bucket:
    return (session_id or "", run_id or "")


def _mtime_ms(info: os.stat_result) -> int:
    return info.st_mtime_ns // 1_000_000


class WorkspaceAudit:
    def __init__(self, root: str | Path | None, limits: AuditLimits | None = None) -> None:
        self._root = Path(os.path.abspath(root or "."))
        self._limits = limits or AuditLimits()
        self._lock = threading.RLock()
        self._baselines: dict[_Bucket, WorkspaceScan] = {}
        self._reported: dict[_Bucket, set[str]] = {}
        self._snapshots: dict[str, OrderedDict[str, None]] = {}

    @property
    def root(self) -> Path:
        return self._root

    async def capture_baseline(self, session_id: str | None, run_id: str | None) -> WorkspaceScan:
        """Get or lazily create the metadata baseline of a session/run bucket."""
        return await asyncio.to_thread(self._capture_baseline, session_id, run_id)

    def _capture_baseline(self, session_id: str | None, run_id: str | None) -> WorkspaceScan:
        bucket = _bucket(session_id, run_id)
        with self._lock:
            baseline = self._baselines.get(bucket)
            if baseline is None:
                # A degraded baseline is cached too, so a full scan is not retried
                # after every command.
                baseline = self._scan()
                self._baselines[bucket] = baseline
            return baseline

    async def diff_and_refresh(
        self,
        session_id: str | None,
        run_id: str | None,
        baseline: WorkspaceScan,
        declared_paths: Iterable[Path] = (),
    ) -> AuditResult:
        """Diff the workspace against a baseline and refresh that bucket's baseline.

        Declared paths are excluded from scan-generated changes. Fingerprints
        deduplicate overlapping scans in the same session/run without hiding
        later, different revisions.
        """
        paths = tuple(declared_paths)
        return await asyncio.to_thread(self._diff_and_refresh, session_id, run_id, baseline, paths)

    def _diff_and_refresh(
        self,
        session_id: str | None,
        run_id: str | None,
        baseline: WorkspaceScan,
        declared_paths: tuple[Path, ...],
    ) -> AuditResult:
        bucket = _bucket(session_id, run_id)
        with self._lock:
            if not baseline.complete:
                return AuditResult(
                    False, baseline.degradation_reasons, (), baseline.scanned_entries
                )
            current = self._scan()
            self._baselines[bucket] = current
            if not current.complete:
                return AuditResult(
                    False,
                    _merge_reasons(baseline.degradation_reasons, current.degradation_reasons),
                    (),
                    current.scanned_entries,
                )
            declared = {self._normalize_declared_path(path) for path in declared_paths}
            candidates = []
            for path, after in current.entries.items():
                if path in declared:
                    continue
                before = baseline.entries.get(path)
                if before is None:
                    candidates.append(
                        WorkspaceChange("create", path, after.size, after.mtime, None)
                    )
                elif before != after:
                    candidates.append(WorkspaceChange("edit", path, after.size, after.mtime, None))
            for path in baseline.entries:
                if path not in declared and path not in current.entries:
                    candidates.append(WorkspaceChange("delete", path, None, None, None))
            candidates.sort(key=lambda change: str(change.path))

            hashed: list[WorkspaceChange] = []
            try:
                for candidate in candidates:
                    if (
                        candidate.size is not None
                        and len(hashed) < self._limits.max_hashes
                        and candidate.size <= self._limits.max_hash_bytes
                    ):
                        candidate = replace(
                            candidate,
                            sha256=self._hash(
                                candidate.path, FileMetadata(candidate.size, candidate.mtime or 0)
                            ),
                        )
                    hashed.append(candidate)
            except _ScanDegraded as degraded:
                self._baselines[bucket] = WorkspaceScan.degraded(
                    degraded.reason, current.scanned_entries
                )
                return AuditResult(False, (degraded.reason,), (), current.scanned_entries)

            reported = self._reported.setdefault(bucket, set())
            changes = []
            for candidate in hashed:
                fingerprint = (
                    f"{candidate.type}|{candidate.path}|{candidate.size}|"
                    f"{candidate.mtime}|{candidate.sha256}"
                )
                if fingerprint not in reported:
                    reported.add(fingerprint)
                    changes.append(candidate)
            return AuditResult(True, (), tuple(changes), current.scanned_entries)

    def clear(self, session_id: str | None, run_id: str | None) -> None:
        """Clear one bucket, or every in-memory baseline when both identifiers are None."""
        with self._lock:
            if session_id is None and run_id is None:
                self._baselines.clear()
                self._reported.clear()
                self._snapshots.clear()
                return
            self._baselines.pop(_bucket(session_id, run_id), None)
            self._reported.pop(_bucket(session_id, run_id), None)

    def mark_snapshot(self, session_id: str | None, path: Path | None) -> None:
        """Record that this session's agent wrote or declared a path.

        Scan-discovered edits are attributed to the session only when such a
        snapshot exists; edits to never-touched files are external process changes.
        """
        if path is None:
            return
        key = _bucket(session_id, None)[0]
        with self._lock:
            bucket = self._snapshots.setdefault(key, OrderedDict())
            snapshot = str(self._normalize_declared_path(path)).replace("\\", "/")
            bucket.pop(snapshot, None)
            bucket[snapshot] = None
            while len(bucket) > MAX_SNAPSHOT_PATHS_PER_SESSION:
                bucket.popitem(last=False)

    def has_snapshot(self, session_id: str | None, path: Path | None) -> bool:
        if path is None:
            return False
        with self._lock:
            bucket = self._snapshots.get(_bucket(session_id, None)[0])
            if bucket is None:
                return False
            snapshot = str(self._normalize_declared_path(path)).replace("\\", "/")
            return snapshot in bucket

    def clear_session(self, session_id: str | None) -> None:
        """Release every in-memory state of one finished session."""
        key = _bucket(session_id, None)[0]
        with self._lock:
            self._snapshots.pop(key, None)
            for store in (self._baselines, self._reported):
                for bucket in [item for item in store if item[0] == key]:
                    store.pop(bucket, None)

    def _normalize_declared_path(self, path: Path) -> Path:
        absolute = path if path.is_absolute() else self._root / path
        absolute = Path(os.path.abspath(absolute))
        ancestor = absolute
        while not os.path.lexists(ancestor):
            ancestor = ancestor.parent
        try:
            real = ancestor.resolve(strict=True)
            return Path(os.path.abspath(real / absolute.relative_to(ancestor)))
        except (OSError, ValueError):
            return absolute

    def _scan(self) -> WorkspaceScan:
        started = time.monotonic()
        budget = self._limits.max_scan_millis / 1000
        entries: dict[Path, FileMetadata] = {}
        directory_mtimes: dict[Path, int] = {}
        try:
            self._check_budget(started, budget)
            scan_root = self._root.resolve(strict=True)
            if not scan_root.is_dir():
                return WorkspaceScan.degraded("SCAN_IO_ERROR")
            # ("visit" | "post", directory, depth): a directory's mtime is compared
            # again after its subtree was read to detect concurrent mutation.
            pending: list[tuple[str, Path, int]] = [("visit", scan_root, 0)]
            while pending:
                self._check_budget(started, budget)
                kind, directory, depth = pending.pop()
                if kind == "post":
                    before = directory_mtimes.pop(directory, None)
                    if before is not None and _mtime_ms(_lstat(directory)) != before:
                        raise _ScanDegraded("SCAN_CONFLICT")
                    continue
                if depth > self._limits.max_depth:
                    raise _ScanDegraded("MAX_DEPTH_EXCEEDED")
                directory_mtimes[directory] = _mtime_ms(_lstat(directory))
                children: list[tuple[str, Path, int]] = []
                with os.scandir(directory) as items:
                    for item in items:
                        self._check_budget(started, budget)
                        if item.is_symlink():
                            continue
                        if item.is_dir(follow_symlinks=False):
                            if not is_ignored_directory(item.name):
                                children.append(("visit", Path(item.path), depth + 1))
                            continue
                        if not item.is_file(follow_symlinks=False):
                            continue
                        name = item.name
                        if name.startswith(TEMPORARY_PREFIX) and name.endswith(TEMPORARY_SUFFIX):
                            continue
                        if len(entries) >= self._limits.max_entries:
                            raise _ScanDegraded("MAX_ENTRIES_EXCEEDED")
                        observed = item.stat(follow_symlinks=False)
                        confirmed = _lstat(Path(item.path))
                        if observed.st_size != confirmed.st_size or _mtime_ms(
                            observed
                        ) != _mtime_ms(confirmed):
                            raise _ScanDegraded("SCAN_CONFLICT")
                        entries[Path(item.path)] = FileMetadata(
                            confirmed.st_size, _mtime_ms(confirmed)
                        )
                pending.append(("post", directory, depth))
                pending.extend(children)
            return WorkspaceScan(True, (), dict(entries), len(entries))
        except _ScanDegraded as degraded:
            return WorkspaceScan.degraded(degraded.reason, len(entries))
        except FileNotFoundError:
            return WorkspaceScan.degraded("SCAN_CONFLICT", len(entries))
        except (OSError, ValueError):
            return WorkspaceScan.degraded("SCAN_IO_ERROR", len(entries))

    def _hash(self, path: Path, expected: FileMetadata) -> str:
        try:
            if path.is_symlink():
                raise _ScanDegraded("SCAN_CONFLICT")
            digest = hashlib.sha256()
            with path.open("rb") as source:
                while chunk := source.read(_HASH_CHUNK_BYTES):
                    digest.update(chunk)
            info = _lstat(path)
        except FileNotFoundError:
            raise _ScanDegraded("SCAN_CONFLICT") from None
        except (OSError, ValueError):
            raise _ScanDegraded("SCAN_IO_ERROR") from None
        if FileMetadata(info.st_size, _mtime_ms(info)) != expected:
            raise _ScanDegraded("SCAN_CONFLICT")
        return digest.hexdigest()

    @staticmethod
    def _check_budget(started: float, budget: float) -> None:
        if time.monotonic() - started >= budget:
            raise _ScanDegraded("TIME_BUDGET_EXCEEDED")


def _lstat(path: Path) -> os.stat_result:
    return os.stat(path, follow_symlinks=False)


def _merge_reasons(*groups: Iterable[str]) -> tuple[str, ...]:
    merged: dict[str, None] = {}
    for group in groups:
        for reason in group:
            merged.setdefault(reason, None)
    return tuple(merged)
