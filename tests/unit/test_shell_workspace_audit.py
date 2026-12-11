"""26.4 XD-A: shell workspace scan audit, fileOperations declarations and directory
expansion (ShellPluginTest behaviours)."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from taiyiagent import ToolCall, ToolExecutionContext
from taiyiagent.plugins import FilePlugin, PluginManager, ShellPlugin, register_builtin_plugins
from taiyiagent.plugins.shell import _should_scan
from taiyiagent.plugins.workspace import AuditLimits, WorkspaceAudit

CREATE = "open('artifact.txt', 'w').close()"


def call(
    arguments: dict[str, Any] | None = None, *, code: str = "pass", name: str = "shell_exec"
) -> ToolCall:
    return ToolCall(
        id="call-1",
        name=name,
        arguments={"command": sys.executable, "args": ["-c", code], **(arguments or {})},
    )


def context(session_id: str = "session-1") -> ToolExecutionContext:
    return ToolExecutionContext(session_id=session_id, run_id="run-1")


def scan_call(code: str = "pass", declared: dict[str, Any] | None = None, **extra: Any) -> ToolCall:
    arguments: dict[str, Any] = {"scan_workspace": True, **extra}
    if declared is not None:
        arguments["fileOperations"] = [declared]
    return call(arguments, code=code)


async def await_exit(plugin: ShellPlugin, session: ToolExecutionContext, handle: str) -> dict:
    deadline = time.monotonic() + 10
    while True:
        result = (
            await plugin.process_output(
                session,
                ToolCall(id="read", name="process_output", arguments={"process_handle": handle}),
            )
        ).result
        assert isinstance(result, dict)
        if result["exit_code"] is not None:
            return result
        assert time.monotonic() < deadline, "background process did not exit"
        await asyncio.sleep(0.02)


def operations(result: dict[str, Any]) -> list[dict[str, Any]]:
    return result["file_operations"]


@pytest.mark.asyncio
async def test_workspace_scan_reports_undeclared_artifact_metadata(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])

    result = await plugin.execute(context(), scan_call(code=CREATE))

    assert result.success
    audit = result.result["workspace_audit"]
    assert audit["enabled"] is True and audit["complete"] is True
    assert audit["degradation_reasons"] == []
    assert "not a complete transaction record" in audit["note"]
    assert audit["scan_changes"] == 1 and audit["declared_operations"] == 0
    [artifact] = operations(result.result)
    assert artifact["type"] == "create"
    assert artifact["path"] == str((tmp_path / "artifact.txt").resolve())
    assert artifact["size"] == 0
    assert "mtime" in artifact
    assert len(artifact["sha256"]) == 64
    assert artifact["source"] == "workspace_scan"


@pytest.mark.asyncio
async def test_declared_and_scanned_artifacts_are_deduplicated(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])

    result = await plugin.execute(
        context(), scan_call(code=CREATE, declared={"type": "create", "path": "artifact.txt"})
    )

    assert result.success
    [declared] = operations(result.result)
    assert declared == {
        "type": "create",
        "path": str((tmp_path / "artifact.txt").resolve()),
        "size": 0,
        "mtime": declared["mtime"],
    }
    audit = result.result["workspace_audit"]
    assert audit["declared_operations"] == 1 and audit["scan_changes"] == 0


@pytest.mark.asyncio
async def test_non_artifact_declaration_is_also_excluded_from_scan(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])

    result = await plugin.execute(
        context(),
        scan_call(
            code="open('temporary.txt', 'w').close()",
            declared={"type": "create", "path": "temporary.txt", "is_artifact": False},
        ),
    )

    assert result.success
    assert "file_operations" not in result.result
    assert result.result["workspace_audit"]["complete"] is True
    assert result.result["workspace_audit"]["scan_changes"] == 0


@pytest.mark.asyncio
async def test_refreshed_baseline_does_not_report_the_same_artifact_twice(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    first = await plugin.execute(context(), scan_call(code=CREATE))
    assert len(operations(first.result)) == 1

    second = await plugin.execute(context(), scan_call())

    assert second.success
    assert second.result["workspace_audit"]["complete"] is True
    assert "file_operations" not in second.result


@pytest.mark.asyncio
async def test_foreground_scan_reports_edits_without_session_attribution(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    external = tmp_path / "external.txt"
    external.write_text("v1", encoding="utf-8")
    assert (await plugin.execute(context(), scan_call())).success

    external.write_text("v2-external-change", encoding="utf-8")
    unattributed = await plugin.execute(context(), scan_call())

    assert unattributed.result["workspace_audit"]["scan_changes"] == 1
    [change] = operations(unattributed.result)
    assert change["type"] == "edit"
    assert change["path"] == str(external.resolve())
    assert change["source"] == "workspace_scan"

    external.unlink()
    deleted = await plugin.execute(context(), scan_call())
    assert operations(deleted.result)[0]["type"] == "delete"
    assert operations(deleted.result)[0]["mtime"] is None
    assert operations(deleted.result)[0]["size"] is None
    assert "sha256" not in operations(deleted.result)[0]


@pytest.mark.asyncio
async def test_file_tool_writes_and_foreign_edits_are_both_reported_in_foreground(
    tmp_path: Path,
) -> None:
    manager = PluginManager()
    register_builtin_plugins(manager, tmp_path, [sys.executable])
    try:
        owned = tmp_path / "owned.txt"
        foreign = tmp_path / "foreign.txt"
        foreign.write_text("f1", encoding="utf-8")
        written = await manager.execute(
            context(),
            ToolCall(id="w-1", name="write_file", arguments={"path": "owned.txt", "content": "o1"}),
        )
        assert written.success
        assert (await manager.execute(context(), scan_call())).success

        owned.write_text("o2-external", encoding="utf-8")
        foreign.write_text("f2-external", encoding="utf-8")
        result = await manager.execute(context(), scan_call())

        assert result.success, result.error
        assert [operation["type"] for operation in operations(result.result)] == ["edit", "edit"]
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_file_edit_applied_through_the_plugin_marks_a_snapshot(tmp_path: Path) -> None:
    audit = WorkspaceAudit(tmp_path)
    manager = PluginManager()
    FilePlugin.register(manager, tmp_path, workspace_audit=audit)
    (tmp_path / "note.txt").write_text("a", encoding="utf-8")
    edit = {"path": "note.txt", "old_string": "a", "new_string": "b"}

    await manager.execute(
        context(), ToolCall(id="1", name="file_edit", arguments={**edit, "dry_run": True})
    )
    assert not audit.has_snapshot("session-1", tmp_path / "note.txt")
    applied = await manager.execute(context(), ToolCall(id="2", name="file_edit", arguments=edit))
    assert applied.success and applied.result["status"] == "applied"
    assert audit.has_snapshot("session-1", tmp_path / "note.txt")


@pytest.mark.asyncio
async def test_scan_budget_degradation_is_explicit_and_does_not_fake_no_changes(
    tmp_path: Path,
) -> None:
    (tmp_path / "one").write_text("1", encoding="utf-8")
    (tmp_path / "two").write_text("2", encoding="utf-8")
    plugin = ShellPlugin(
        tmp_path,
        [sys.executable],
        workspace_audit=WorkspaceAudit(tmp_path, AuditLimits(4, 1, 5_000, 4, 1024)),
    )

    result = await plugin.execute(context(), scan_call())

    assert result.success
    audit = result.result["workspace_audit"]
    assert audit["complete"] is False
    assert audit["degradation_reasons"] == ["MAX_ENTRIES_EXCEEDED"]
    assert "file_operations" not in result.result


@pytest.mark.asyncio
async def test_explicit_opt_out_and_opt_in_override_the_automatic_rule(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])

    opted_out = await plugin.execute(context(), call({"scan_workspace": False}, code=CREATE))
    assert opted_out.success
    assert "workspace_audit" not in opted_out.result
    assert "file_operations" not in opted_out.result
    assert (tmp_path / "artifact.txt").exists()

    legacy_key = await plugin.execute(
        context(), call({"scanWorkspace": True, "file_operations": []})
    )
    assert legacy_key.result["workspace_audit"]["enabled"] is True


@pytest.mark.parametrize(
    ("executable", "arguments", "expected"),
    [
        ("python3", [], True),
        ("/usr/bin/node", ["script.js"], True),
        ("npm", ["run", "build"], True),
        ("npm", ["install"], True),
        ("npm", ["--version"], False),
        ("make", [], False),
        ("echo", ["hi"], False),
        ("Python3", [], True),
    ],
)
def test_automatic_scan_rule(executable: str, arguments: list[str], expected: bool) -> None:
    assert _should_scan({}, [executable, *arguments]) is expected
    assert _should_scan({"scan_workspace": False}, ["python3"]) is False
    assert _should_scan({"scan_workspace": True}, ["echo"]) is True
    assert _should_scan({"scan_workspace": False, "scanWorkspace": True}, ["echo"]) is False


@pytest.mark.asyncio
async def test_timeout_still_reports_artifacts_written_before_the_deadline(
    tmp_path: Path,
) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])

    result = await plugin.execute(
        context(),
        call(
            {"scan_workspace": True, "timeout": 0.3},
            code=f"{CREATE}\nimport time\ntime.sleep(5)",
        ),
    )

    assert not result.success and "timed out" in (result.error or "")
    assert result.result["timedOut"] is True
    assert result.result["workspace_audit"]["complete"] is True
    assert operations(result.result)[0]["type"] == "create"
    await plugin.aclose()


@pytest.mark.asyncio
async def test_background_exit_refreshes_the_workspace_artifact_audit(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    try:
        started = await plugin.execute(
            context(), call({"background": True, "scan_workspace": True}, code=CREATE)
        )
        assert started.success, started.error
        assert "workspace_audit" not in started.result
        assert "file_operations" not in started.result

        finished = await await_exit(plugin, context(), started.result["process_handle"])

        assert finished["workspace_audit"]["complete"] is True
        [change] = operations(finished)
        assert change["type"] == "create"
        assert change["path"] == str((tmp_path / "artifact.txt").resolve())
        assert change["source"] == "workspace_scan"
    finally:
        await plugin.aclose()


@pytest.mark.asyncio
async def test_background_scan_keeps_the_attribution_filter_for_unattributed_edits(
    tmp_path: Path,
) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    try:
        external = tmp_path / "bg-external.txt"
        external.write_text("v1", encoding="utf-8")
        background = {"background": True, "scan_workspace": True}
        warm = await plugin.execute(context(), call(background))
        await await_exit(plugin, context(), warm.result["process_handle"])

        external.write_text("v2-external", encoding="utf-8")
        started = await plugin.execute(context(), call(background))
        finished = await await_exit(plugin, context(), started.result["process_handle"])

        assert finished["workspace_audit"]["complete"] is True
        assert "file_operations" not in finished, (
            "a background edit without session attribution stays filtered"
        )
    finally:
        await plugin.aclose()


@pytest.mark.asyncio
async def test_background_task_consumes_file_operations_declarations(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    try:
        started = await plugin.execute(
            context(),
            call(
                {
                    "background": True,
                    "scan_workspace": True,
                    "fileOperations": [{"type": "create", "path": "declared-bg.txt"}],
                },
                code="open('declared-bg.txt', 'w').close()",
            ),
        )
        assert started.success, started.error

        finished = await await_exit(plugin, context(), started.result["process_handle"])

        [operation] = operations(finished)
        assert operation["type"] == "create"
        assert operation["path"] == str((tmp_path / "declared-bg.txt").resolve())
        assert "source" not in operation
        assert finished["workspace_audit"]["declared_operations"] == 1
        assert finished["workspace_audit"]["scan_changes"] == 0
    finally:
        await plugin.aclose()


@pytest.mark.asyncio
async def test_background_declarations_without_a_scan_are_still_consumed(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    try:
        started = await plugin.execute(
            context(),
            call(
                {
                    "background": True,
                    "scan_workspace": False,
                    "fileOperations": [{"type": "create", "path": "out.txt"}],
                },
                code="open('out.txt', 'w').close()",
            ),
        )

        finished = await await_exit(plugin, context(), started.result["process_handle"])

        assert finished["workspace_audit"] == {
            "enabled": False,
            "complete": True,
            "degradation_reasons": [],
            "scanned_entries": 0,
            "scan_changes": 0,
            "declared_operations": 1,
            "note": finished["workspace_audit"]["note"],
        }
        assert [operation["type"] for operation in operations(finished)] == ["create"]
    finally:
        await plugin.aclose()


@pytest.mark.asyncio
async def test_background_directory_expansion_is_reported_once_and_stays_stable(
    tmp_path: Path,
) -> None:
    # Java re-expands the declaration on every read, so the second read turns the same
    # fresh files from create into edit; Python expands once at process exit.
    plugin = ShellPlugin(tmp_path, [sys.executable])
    try:
        started = await plugin.execute(
            context(),
            call(
                {
                    "background": True,
                    "scan_workspace": True,
                    "fileOperations": [{"type": "create", "path": "build/"}],
                },
                code=(
                    "import os\n"
                    "os.mkdir('build')\n"
                    "open('build/x.js', 'w').close()\n"
                    "open('build/y.js', 'w').close()"
                ),
            ),
        )
        handle = started.result["process_handle"]
        first = await await_exit(plugin, context(), handle)
        second = (
            await plugin.process_output(
                context(), ToolCall(id="r", name="task_output", arguments={"handle": handle})
            )
        ).result

        for result in (first, second):
            assert result["workspace_audit"]["declared_operations"] == 2
            assert result["workspace_audit"]["scan_changes"] == 0
            assert [operation["type"] for operation in operations(result)] == [
                "create",
                "create",
            ]
    finally:
        await plugin.aclose()


@pytest.mark.asyncio
async def test_session_finish_and_close_hooks_release_audit_state(tmp_path: Path) -> None:
    manager = PluginManager()
    plugin = ShellPlugin.register(manager, tmp_path, [sys.executable])
    audit = plugin.workspace_audit
    file = tmp_path / "owned.txt"
    audit.mark_snapshot("session-1", file)
    await audit.capture_baseline("session-1", "run-1")

    await manager.finish_session("session-1")
    assert not audit.has_snapshot("session-1", file), "finish releases the session snapshots"
    assert not audit._baselines, "finish releases the session's run buckets"

    audit.mark_snapshot("session-2", file)
    await manager.close_session("session-2")
    assert not audit.has_snapshot("session-2", file), (
        "close releases sessions that never reached a terminal finish"
    )
    await manager.aclose()
    assert not audit.has_snapshot("session-2", file)


@pytest.mark.asyncio
async def test_directory_declaration_expands_files_created_by_the_command(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])

    result = await plugin.execute(
        context(),
        scan_call(
            code=(
                "import os\n"
                "os.mkdir('dist')\n"
                "for name in ('a', 'b', 'c'):\n"
                "    open('dist/%s.txt' % name, 'w').close()"
            ),
            declared={"type": "create", "path": "dist/"},
        ),
    )

    assert result.success, result.error
    expanded = operations(result.result)
    assert len(expanded) == 3
    assert [operation["path"].rsplit("/", 1)[-1] for operation in expanded] == [
        "a.txt",
        "b.txt",
        "c.txt",
    ]
    assert {operation["type"] for operation in expanded} == {"create"}
    assert all("source" not in operation for operation in expanded)
    audit = result.result["workspace_audit"]
    assert audit["declared_operations"] == 3 and audit["scan_changes"] == 0


@pytest.mark.asyncio
async def test_directory_expansion_types_follow_session_snapshots(tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "known.txt").write_text("k1", encoding="utf-8")
    (tmp_path / "out" / "fresh.txt").write_text("f1", encoding="utf-8")
    plugin = ShellPlugin(tmp_path, [sys.executable])
    warm = await plugin.execute(
        context(), scan_call(declared={"type": "edit", "path": "out/known.txt"})
    )
    assert warm.success, warm.error

    result = await plugin.execute(
        context(),
        scan_call(
            code=("open('out/known.txt', 'w').write('k2')\nopen('out/fresh.txt', 'w').write('f2')"),
            declared={"type": "edit", "path": "out"},
        ),
    )

    assert result.success, result.error
    kinds = {
        operation["path"].rsplit("/", 1)[-1]: operation["type"]
        for operation in operations(result.result)
    }
    assert kinds == {"known.txt": "edit", "fresh.txt": "create"}


@pytest.mark.asyncio
async def test_directory_expansion_truncates_at_the_cap_with_explicit_degradation(
    tmp_path: Path,
) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    bulk = (
        "import os\n"
        "os.mkdir('bulk')\n"
        "for index in range(1005):\n"
        "    open('bulk/f%04d.txt' % index, 'w').close()"
    )

    result = await plugin.execute(
        context(), scan_call(code=bulk, declared={"type": "create", "path": "bulk/"})
    )

    assert result.success, result.error
    assert len(operations(result.result)) == 1000
    audit = result.result["workspace_audit"]
    assert audit["complete"] is False
    assert "DIRECTORY_OPS_TRUNCATED" in audit["degradation_reasons"]
    assert audit["scan_changes"] == 0, "files beyond the cap do not leak back through the scan"


@pytest.mark.asyncio
async def test_non_artifact_directory_declaration_stays_out_of_the_change_list(
    tmp_path: Path,
) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])

    result = await plugin.execute(
        context(),
        scan_call(
            code="import os\nos.mkdir('tmpwork')\nopen('tmpwork/a.txt', 'w').close()",
            declared={"type": "create", "path": "tmpwork/", "is_artifact": False},
        ),
    )

    assert result.success, result.error
    assert "file_operations" not in result.result
    assert result.result["workspace_audit"]["complete"] is True


@pytest.mark.asyncio
async def test_rename_and_delete_directory_declarations_are_not_expanded(
    tmp_path: Path,
) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "a.txt").write_text("a", encoding="utf-8")
    (tmp_path / "old.txt").write_text("r", encoding="utf-8")
    plugin = ShellPlugin(tmp_path, [sys.executable])

    deleted = await plugin.execute(
        context(), scan_call(declared={"type": "delete", "path": "data"})
    )
    assert [operation["type"] for operation in operations(deleted.result)] == ["delete"]
    assert operations(deleted.result)[0]["path"] == str((tmp_path / "data").resolve())
    assert "size" not in operations(deleted.result)[0], "a directory has no file metadata"

    renamed = await plugin.execute(
        context(),
        call(
            {"file_operations": [{"type": "rename", "path": "old.txt", "new_path": "new.txt"}]},
            code="import os\nos.rename('old.txt', 'new.txt')",
        ),
    )
    [operation] = operations(renamed.result)
    assert operation["newPath"] == str((tmp_path / "new.txt").resolve())
    assert operation["size"] == 1, "metadata describes the rename target"
    assert "source" not in operation


@pytest.mark.asyncio
async def test_declaration_outside_the_sandbox_or_through_a_symlink_is_rejected(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (outside / "secret.txt").write_text("s", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(outside / "secret.txt")
    (tmp_path / "escape").symlink_to(outside, target_is_directory=True)
    plugin = ShellPlugin(tmp_path, [sys.executable])

    for path in (f"{outside}/", "link.txt", "escape/secret.txt", "../escape.txt"):
        result = await plugin.execute(
            context(), scan_call(declared={"type": "create", "path": path})
        )
        assert result.success, result.error
        assert "file_operations" not in result.result, path
        assert result.result["workspace_audit"]["declared_operations"] == 0


@pytest.mark.asyncio
async def test_malformed_declarations_are_dropped_silently(tmp_path: Path) -> None:
    plugin = ShellPlugin(tmp_path, [sys.executable])
    declarations = [
        {"type": "create"},
        {"path": "a.txt"},
        {"type": "", "path": "a.txt"},
        {"type": "create", "path": ""},
        "not an object",
    ]

    result = await plugin.execute(context(), call({"fileOperations": declarations}))
    not_an_array = await plugin.execute(context(), call({"fileOperations": {"type": "create"}}))

    assert result.success and not_an_array.success
    assert "file_operations" not in result.result
    assert result.result["workspace_audit"]["declared_operations"] == 0
    assert "file_operations" not in not_an_array.result


@pytest.mark.asyncio
async def test_third_party_directory_is_ignored_by_the_workspace_scan(tmp_path: Path) -> None:
    third_party = tmp_path / "third_party"
    third_party.mkdir()
    (third_party / "vendored.txt").write_text("v1", encoding="utf-8")
    plugin = ShellPlugin(
        tmp_path,
        [sys.executable],
        workspace_audit=WorkspaceAudit(tmp_path, AuditLimits(12, 2, 5_000, 4, 1024)),
    )

    warm = await plugin.execute(context(), scan_call())
    assert warm.result["workspace_audit"]["complete"] is True, (
        "third_party files must not consume the entry budget"
    )

    (third_party / "vendored.txt").write_text("v2", encoding="utf-8")
    (tmp_path / "real.txt").write_text("r1", encoding="utf-8")
    result = await plugin.execute(context(), scan_call())

    [change] = operations(result.result)
    assert change["path"] == str((tmp_path / "real.txt").resolve())


@pytest.mark.asyncio
async def test_shell_schema_exposes_scan_and_file_operation_parameters() -> None:
    manager = PluginManager()
    assert manager.get_definition("shell") is None
    ShellPlugin.register(manager, Path("."), [sys.executable])
    try:
        for name in ("shell", "bash", "execute_command", "shell_exec"):
            exposed = manager.get_definition(name)
            assert exposed is not None
            properties = exposed.input_schema["properties"]
            assert {"command", "cwd", "background", "scan_workspace", "fileOperations"} <= set(
                properties
            )
            assert "third_party" in properties["scan_workspace"]["description"]
            assert "目录" in properties["fileOperations"]["description"]
            assert "fileOperations" in exposed.description and "dist/" in exposed.description
    finally:
        await manager.aclose()
