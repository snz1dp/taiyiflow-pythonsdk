"""26.4 XD-A: bounded workspace metadata baselines (WorkspaceAuditTest behaviours)."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from taiyiagent import ToolCall
from taiyiagent.plugins import FilePlugin
from taiyiagent.plugins import files as files_module
from taiyiagent.plugins import workspace as workspace_module
from taiyiagent.plugins.workspace import AuditLimits, WorkspaceAudit, _ScanDegraded


def limits(depth: int = 4, entries: int = 20) -> AuditLimits:
    return AuditLimits(depth, entries, 5_000, 32, 1024 * 1024)


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.mark.asyncio
async def test_session_snapshots_are_isolated_and_clearable(tmp_path: Path) -> None:
    audit = WorkspaceAudit(tmp_path)
    file = tmp_path / "owned.txt"
    write(file, "content")
    assert not audit.has_snapshot("s1", file)
    audit.mark_snapshot("s1", file)
    assert audit.has_snapshot("s1", file)
    assert audit.has_snapshot("s1", Path("owned.txt"))
    assert not audit.has_snapshot("s2", file)
    assert not audit.has_snapshot("s1", tmp_path / "never-touched.txt")

    audit.clear_session("s1")
    assert not audit.has_snapshot("s1", file)
    audit.mark_snapshot("s1", file)
    audit.mark_snapshot("s2", file)
    audit.clear(None, None)
    assert not audit.has_snapshot("s1", file)
    assert not audit.has_snapshot("s2", file)


@pytest.mark.asyncio
async def test_clear_session_releases_only_that_sessions_state(tmp_path: Path) -> None:
    audit = WorkspaceAudit(tmp_path)
    file = tmp_path / "tracked.txt"
    write(file, "before")
    baseline1 = await audit.capture_baseline("s1", "run-1")
    baseline2 = await audit.capture_baseline("s2", "run-1")
    write(file, "after")
    assert (await audit.diff_and_refresh("s1", "run-1", baseline1)).changes
    assert not (await audit.diff_and_refresh("s1", "run-1", baseline1)).changes, (
        "fingerprints are reported once per bucket"
    )
    assert (await audit.diff_and_refresh("s2", "run-1", baseline2)).changes

    audit.clear_session("s1")
    assert (await audit.diff_and_refresh("s1", "run-1", baseline1)).changes, (
        "a cleared session reports the edit again"
    )
    assert not (await audit.diff_and_refresh("s2", "run-1", baseline2)).changes, (
        "other sessions keep their reported fingerprints"
    )


@pytest.mark.asyncio
async def test_diff_detects_creates_edits_and_deletes_with_candidate_hashes(tmp_path: Path) -> None:
    existing = tmp_path / "existing.txt"
    write(existing, "before")
    audit = WorkspaceAudit(tmp_path, limits())
    baseline = await audit.capture_baseline("session-1", "run-1")
    assert baseline.complete
    assert baseline.scanned_entries == 1

    write(existing, "after-with-new-size")
    created = tmp_path / "created.txt"
    write(created, "created")
    result = await audit.diff_and_refresh("session-1", "run-1", baseline)

    assert result.complete
    assert [change.type for change in result.changes] == ["create", "edit"]
    edit = result.changes[1]
    assert edit.path == existing.resolve()
    assert edit.size == existing.stat().st_size
    assert edit.mtime == existing.stat().st_mtime_ns // 1_000_000
    assert len(edit.sha256) == 64

    refreshed = await audit.capture_baseline("session-1", "run-1")
    assert not (await audit.diff_and_refresh("session-1", "run-1", refreshed)).changes

    before_delete = await audit.capture_baseline("s", "r")
    created.unlink()
    deletion = await audit.diff_and_refresh("s", "r", before_delete)
    assert deletion.complete
    assert [change.type for change in deletion.changes] == ["delete"]
    expected = (tmp_path / "created.txt").resolve()
    assert deletion.changes[0].path == expected
    assert deletion.changes[0].sha256 is None


@pytest.mark.asyncio
async def test_same_size_edit_with_changed_mtime_is_detected(tmp_path: Path) -> None:
    file = tmp_path / "same-size.txt"
    write(file, "aaaa")
    audit = WorkspaceAudit(tmp_path, limits())
    baseline = await audit.capture_baseline("s", "r")

    write(file, "bbbb")
    modified = file.stat().st_mtime + 5
    os.utime(file, (modified, modified))
    result = await audit.diff_and_refresh("s", "r", baseline)

    assert result.complete
    assert [change.type for change in result.changes] == ["edit"]


@pytest.mark.asyncio
async def test_declared_paths_are_deduplicated_without_hiding_other_artifacts(
    tmp_path: Path,
) -> None:
    audit = WorkspaceAudit(tmp_path, limits())
    baseline = await audit.capture_baseline("s", "r")
    declared = tmp_path / "declared.txt"
    discovered = tmp_path / "discovered.txt"
    write(declared, "declared")
    write(discovered, "discovered")

    result = await audit.diff_and_refresh("s", "r", baseline, [Path("declared.txt")])

    assert result.complete
    assert [change.path for change in result.changes] == [discovered.resolve()]


@pytest.mark.asyncio
async def test_session_and_run_buckets_have_independent_baselines(tmp_path: Path) -> None:
    audit = WorkspaceAudit(tmp_path, limits())
    first = await audit.capture_baseline("s1", "r1")
    write(tmp_path / "artifact.txt", "content")
    second = await audit.capture_baseline("s2", "r2")

    assert len((await audit.diff_and_refresh("s1", "r1", first)).changes) == 1
    assert not (await audit.diff_and_refresh("s2", "r2", second)).changes


@pytest.mark.asyncio
async def test_entry_limit_returns_explicit_incomplete_degradation(tmp_path: Path) -> None:
    write(tmp_path / "one", "1")
    write(tmp_path / "two", "2")
    audit = WorkspaceAudit(tmp_path, AuditLimits(2, 1, 5_000, 4, 1024))

    baseline = await audit.capture_baseline("s", "r")
    result = await audit.diff_and_refresh("s", "r", baseline)

    assert not baseline.complete
    assert not baseline.entries
    assert baseline.degradation_reasons == ("MAX_ENTRIES_EXCEEDED",)
    assert not result.complete
    assert result.degradation_reasons == ("MAX_ENTRIES_EXCEEDED",)
    assert not result.changes


@pytest.mark.asyncio
async def test_depth_and_time_limits_are_not_reported_as_empty_complete_scans(
    tmp_path: Path,
) -> None:
    (tmp_path / "nested").mkdir()
    depth = await WorkspaceAudit(tmp_path, AuditLimits(0, 10, 5_000, 1, 10)).capture_baseline(
        "depth", "r"
    )
    assert not depth.complete
    assert depth.degradation_reasons == ("MAX_DEPTH_EXCEEDED",)

    expired = await WorkspaceAudit(tmp_path, AuditLimits(2, 10, 0, 1, 10)).capture_baseline(
        "time", "r"
    )
    assert not expired.complete
    assert expired.degradation_reasons == ("TIME_BUDGET_EXCEEDED",)


@pytest.mark.asyncio
async def test_ignored_directories_and_symlinks_are_excluded_without_following_them(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside_root = tmp_path_factory.mktemp("outside")
    for name in ("node_modules", "build", "state-dir", "credentials", "third_party"):
        write(tmp_path / name / "file", "ignored")
    outside = outside_root / "secret"
    write(outside, "outside")
    (tmp_path / "outside-link").symlink_to(outside_root, target_is_directory=True)
    (tmp_path / "file-link").symlink_to(outside)

    audit = WorkspaceAudit(tmp_path, limits())
    baseline = await audit.capture_baseline("s", "r")
    assert baseline.complete
    assert not baseline.entries

    artifact = tmp_path / "artifact.txt"
    write(artifact, "visible")
    result = await audit.diff_and_refresh("s", "r", baseline)

    assert result.complete
    assert [change.path for change in result.changes] == [artifact.resolve()]


@pytest.mark.asyncio
async def test_zero_hash_budget_still_returns_complete_metadata_audit(tmp_path: Path) -> None:
    audit = WorkspaceAudit(tmp_path, AuditLimits(2, 10, 5_000, 0, 10))
    baseline = await audit.capture_baseline("s", "r")
    write(tmp_path / "artifact", "content")

    result = await audit.diff_and_refresh("s", "r", baseline)

    assert result.complete
    assert len(result.changes) == 1
    assert result.changes[0].sha256 is None
    assert result.changes[0].size == 7
    assert result.changes[0].mtime is not None


@pytest.mark.asyncio
async def test_oversized_candidates_are_reported_without_a_hash(tmp_path: Path) -> None:
    audit = WorkspaceAudit(tmp_path, AuditLimits(2, 10, 5_000, 4, 4))
    baseline = await audit.capture_baseline("s", "r")
    write(tmp_path / "small", "abc")
    write(tmp_path / "large", "abcdef")

    result = await audit.diff_and_refresh("s", "r", baseline)

    assert result.complete
    hashes = {change.path.name: change.sha256 for change in result.changes}
    assert len(hashes["small"]) == 64
    assert hashes["large"] is None


@pytest.mark.asyncio
async def test_hash_budget_stops_after_max_hashes_candidates(tmp_path: Path) -> None:
    audit = WorkspaceAudit(tmp_path, AuditLimits(2, 10, 5_000, 1, 1024))
    baseline = await audit.capture_baseline("s", "r")
    write(tmp_path / "a", "a")
    write(tmp_path / "b", "b")

    result = await audit.diff_and_refresh("s", "r", baseline)

    assert result.complete
    assert [change.sha256 is not None for change in result.changes] == [True, False]


@pytest.mark.asyncio
async def test_hash_failure_degrades_instead_of_reporting_a_partial_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit = WorkspaceAudit(tmp_path, limits())
    baseline = await audit.capture_baseline("s", "r")
    write(tmp_path / "artifact", "content")
    monkeypatch.setattr(
        WorkspaceAudit,
        "_hash",
        lambda self, path, expected: (_ for _ in ()).throw(_ScanDegraded("SCAN_IO_ERROR")),
    )

    result = await audit.diff_and_refresh("s", "r", baseline)

    assert not result.complete
    assert result.degradation_reasons == ("SCAN_IO_ERROR",)
    assert not result.changes
    assert result.scanned_entries == 1
    refreshed = await audit.capture_baseline("s", "r")
    assert not refreshed.complete, "the bucket stays degraded for the rest of the session"


@pytest.mark.asyncio
async def test_degraded_refresh_is_explicit_and_keeps_the_bucket_degraded(
    tmp_path: Path,
) -> None:
    write(tmp_path / "one", "1")
    audit = WorkspaceAudit(tmp_path, AuditLimits(2, 1, 5_000, 4, 1024))
    baseline = await audit.capture_baseline("s", "r")
    assert baseline.complete

    write(tmp_path / "two", "2")
    result = await audit.diff_and_refresh("s", "r", baseline)

    assert not result.complete
    assert result.degradation_reasons == ("MAX_ENTRIES_EXCEEDED",)
    assert not result.changes, "a partial scan is never presented as an empty change set"
    assert not (await audit.capture_baseline("s", "r")).complete


@pytest.mark.asyncio
async def test_missing_root_conflicts_and_a_file_root_is_an_io_degradation(
    tmp_path: Path,
) -> None:
    missing = await WorkspaceAudit(tmp_path / "absent").capture_baseline("s", "r")
    assert not missing.complete
    assert missing.degradation_reasons == ("SCAN_CONFLICT",)

    write(tmp_path / "file", "not a directory")
    not_directory = await WorkspaceAudit(tmp_path / "file").capture_baseline("s", "r")
    assert not not_directory.complete
    assert not_directory.degradation_reasons == ("SCAN_IO_ERROR",)


@pytest.mark.asyncio
async def test_concurrent_sessions_and_same_bucket_diffs_stay_consistent(tmp_path: Path) -> None:
    audit = WorkspaceAudit(tmp_path, limits())
    write(tmp_path / "a", "a")
    first, second = await asyncio.gather(
        audit.capture_baseline("s1", "r"), audit.capture_baseline("s2", "r")
    )
    write(tmp_path / "b", "b")
    own1, own2 = await asyncio.gather(
        audit.diff_and_refresh("s1", "r", first),
        audit.diff_and_refresh("s2", "r", second),
    )
    for result in (own1, own2):
        assert result.complete
        assert [change.path.name for change in result.changes] == ["b"]

    shared = await audit.capture_baseline("s3", "r")
    write(tmp_path / "c", "c")
    raced = await asyncio.gather(
        audit.diff_and_refresh("s3", "r", shared),
        audit.diff_and_refresh("s3", "r", shared),
    )
    assert all(result.complete for result in raced)
    reported = [change for result in raced for change in result.changes]
    assert [change.path.name for change in reported] == ["c"], "reported exactly once"


@pytest.mark.asyncio
async def test_file_rewritten_between_the_two_stats_is_a_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path / "raced", "before")
    write(tmp_path / "replacement", "after-with-another-size")
    audit = WorkspaceAudit(tmp_path, limits())
    original = workspace_module._lstat
    confirmed: list[str] = []

    def rewritten_after_observation(path: Path) -> os.stat_result:
        if Path(path).name == "raced":
            confirmed.append(path.name)
            if len(confirmed) == 1:
                return original(tmp_path / "replacement")
        return original(path)

    monkeypatch.setattr(workspace_module, "_lstat", rewritten_after_observation)
    scan = await audit.capture_baseline("s", "r")
    assert confirmed, "the file reached the confirming stat"
    assert not scan.complete
    assert scan.degradation_reasons == ("SCAN_CONFLICT",)


@pytest.mark.skipif(sys.platform == "win32", reason="slower stat calls would not fit the budget")
@pytest.mark.asyncio
async def test_realistic_tree_is_scanned_within_the_default_budget(tmp_path: Path) -> None:
    for directory in range(40):
        base = tmp_path / f"packages/pkg-{directory}/src/nested"
        base.mkdir(parents=True)
        for index in range(50):
            write(base / f"module-{index}.py", "x = 1\n")
    audit = WorkspaceAudit(tmp_path)

    scan = await audit.capture_baseline("s", "r")

    assert scan.complete, scan.degradation_reasons
    assert scan.scanned_entries == 2_000


def test_limits_must_be_non_negative() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        AuditLimits(-1, 1, 1, 1, 1)
    assert AuditLimits().max_depth == 12
    assert AuditLimits().max_entries == 20_000
    assert AuditLimits().max_scan_millis == 250
    assert AuditLimits().max_hashes == 256
    assert AuditLimits().max_hash_bytes == 16 * 1024 * 1024


def test_snapshot_capacity_evicts_the_oldest_paths(tmp_path: Path) -> None:
    audit = WorkspaceAudit(tmp_path)
    for index in range(10_002):
        audit.mark_snapshot("s", Path(f"file-{index}"))
    assert not audit.has_snapshot("s", Path("file-0"))
    assert not audit.has_snapshot("s", Path("file-1"))
    assert audit.has_snapshot("s", Path("file-2"))
    assert audit.has_snapshot("s", Path("file-10001"))


@pytest.mark.asyncio
async def test_temporary_files_are_skipped(tmp_path: Path) -> None:
    write(tmp_path / ".taiyiflow-abc.tmp", "partial")
    write(tmp_path / ".taiyiflow-abc.tmp.bak", "kept")
    scan = await WorkspaceAudit(tmp_path, limits()).capture_baseline("s", "r")
    assert scan.complete
    assert [path.name for path in scan.entries] == [".taiyiflow-abc.tmp.bak"]


@pytest.mark.asyncio
async def test_atomic_write_temporary_file_is_skipped_by_a_concurrent_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    audit = WorkspaceAudit(tmp_path, limits())
    await audit.capture_baseline("s", "r")
    observed: dict[str, object] = {}
    original = files_module.os.replace

    def scan_during_commit(temporary: Path, target: Path) -> None:
        scan = audit._scan()
        observed["temporary"] = temporary.name
        observed["temporary_scanned"] = temporary in scan.entries
        original(temporary, target)

    monkeypatch.setattr(files_module.os, "replace", scan_during_commit)
    expected = (tmp_path / "out.txt").resolve()
    await FilePlugin(tmp_path).write_file(
        ToolCall(id="w", name="write_file", arguments={"path": "out.txt", "content": "x"})
    )

    name = observed["temporary"]
    assert isinstance(name, str)
    assert name.startswith(".taiyiflow-") and name.endswith(".tmp")
    assert observed["temporary_scanned"] is False
    baseline = audit._baselines[("s", "r")]
    diff = await audit.diff_and_refresh("s", "r", baseline)
    assert [change.type for change in diff.changes] == ["create"]
    assert diff.changes[0].path == expected


@pytest.mark.skipif(sys.platform == "win32", reason="posix symlink semantics")
def test_directory_mutation_during_scan_is_a_conflict(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    audit = WorkspaceAudit(tmp_path, limits())
    original = os.scandir

    class RacingDirectory:
        def __init__(self, path) -> None:
            self._path = path
            self._items: list[os.DirEntry[str]] = []

        def __enter__(self) -> list[os.DirEntry[str]]:
            self._items = list(original(self._path))
            if Path(self._path).name == "sub":
                write(tmp_path / "sub" / "late", "written during the scan")
                # A write inside the same clock tick may leave the mtime unchanged;
                # move it so the conflict is deterministic.
                late = os.stat(tmp_path / "sub").st_mtime + 10
                os.utime(tmp_path / "sub", (late, late))
            return self._items

        def __exit__(self, *exception: object) -> bool:
            return False

    os.scandir = RacingDirectory  # type: ignore[assignment]
    try:
        scan = audit._scan()
    finally:
        os.scandir = original  # type: ignore[assignment]
    assert not scan.complete
    assert scan.degradation_reasons == ("SCAN_CONFLICT",)
