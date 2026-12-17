"""Task output delivery (D6): file ledger, deliver_file tool and result files."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from taiyiagent.models import ToolCall, ToolResult
from taiyiagent.plugins import DELIVER_PROMPT_HINT, FileDelivery, ToolExecutionContext
from taiyiagent.plugins.manager import PluginManager

from .test_schedule_execution import ScriptedSession, event
from .test_todo_routing import agent_for, run, todo


class Recorder:
    def __init__(self, fail_names: set[str] | None = None) -> None:
        self.uploaded: list[tuple[str, str, str]] = []
        self.fail_names = fail_names or set()

    async def __call__(self, flow_id: str, session_id: str, path: Path) -> Any:
        if path.name in self.fail_names:
            raise RuntimeError(f"upload failed for {path.name}")
        self.uploaded.append((flow_id, session_id, str(path)))
        return type("Uploaded", (), {"file_path": f"/remote/{path.name}"})()


def context(
    session_id: str = "session-1", flow_id: str = "flow-1", **kwargs: Any
) -> ToolExecutionContext:
    values: dict[str, Any] = {"session_id": session_id, "flow_id": flow_id}
    values.update(kwargs)
    return ToolExecutionContext(**values)


def call(name: str, arguments: dict[str, Any], call_id: str = "call-1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments)


@pytest.mark.asyncio
async def test_ledger_collects_written_files_screenshots_and_uploads(tmp_path: Path) -> None:
    (tmp_path / "report.md").write_text("done", encoding="utf-8")
    shot_dir = tmp_path / ".snz1dp" / "browser"
    shot_dir.mkdir(parents=True)
    shot = shot_dir / "shot.png"
    shot.write_bytes(b"png")
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    uploads = Recorder()
    delivery = FileDelivery(uploads)
    delivery.begin("session-1", "flow-1", tmp_path)

    async def collect(name: str, data: dict[str, Any]) -> None:
        await delivery.after("session-1", call(name, {}), ToolResult.ok("call-1", data))

    await collect("c_local_write_file", {"path": str(tmp_path / "report.md"), "written": True})
    await collect("c_local_write_file", {"path": str(outside), "written": True})
    await collect("c_local_write_file", {"path": str(tmp_path / "report.md"), "written": False})
    await collect(
        "c_local_file_edit",
        {"path": str(tmp_path / "report.md"), "status": "applied", "changed": True},
    )
    await collect("c_local_taiyiflow-in-chrome__screenshot", {"path": ".snz1dp/browser/shot.png"})
    await collect("c_local_read_file", {"path": str(tmp_path / "report.md")})

    files = await delivery.flush("session-1")
    assert files == [
        {"file_path": "/remote/report.md", "name": "report.md", "size": 4},
        {"file_path": "/remote/shot.png", "name": "shot.png", "size": 3},
    ]
    assert uploads.uploaded == [
        ("flow-1", "session-1", str(tmp_path / "report.md")),
        ("flow-1", "session-1", str(shot)),
    ]
    assert await delivery.flush("session-1") == []


@pytest.mark.asyncio
async def test_media_upload_reuses_the_remote_path(tmp_path: Path) -> None:
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"video")
    uploads = Recorder()
    delivery = FileDelivery(uploads)
    delivery.begin("session-1", "flow-1", tmp_path)
    result = {"uploaded_files": [{"local_path": str(media), "remote_path": "/remote/clip.mp4"}]}
    await delivery.after(
        "session-1", call("c_local_video_understanding", {}), ToolResult.ok("c", result)
    )
    files = await delivery.flush("session-1")
    assert files == [{"file_path": "/remote/clip.mp4", "name": "clip.mp4", "size": 5}]
    assert uploads.uploaded == []


@pytest.mark.asyncio
async def test_ledger_caps_the_delivered_files(tmp_path: Path) -> None:
    uploads = Recorder()
    delivery = FileDelivery(uploads)
    delivery.begin("session-1", "flow-1", tmp_path)
    for index in range(12):
        path = tmp_path / f"file-{index}.txt"
        path.write_text("x", encoding="utf-8")
        await delivery.after(
            "session-1",
            call("c_local_write_file", {}),
            ToolResult.ok("c", {"path": str(path), "written": True}),
        )
    assert len(await delivery.flush("session-1")) == 10
    assert len(uploads.uploaded) == 10


@pytest.mark.asyncio
async def test_flush_drops_a_failed_upload_and_keeps_the_rest(tmp_path: Path) -> None:
    (tmp_path / "ok.txt").write_text("ok", encoding="utf-8")
    (tmp_path / "bad.txt").write_text("bad", encoding="utf-8")
    delivery = FileDelivery(Recorder(fail_names={"bad.txt"}))
    delivery.begin("session-1", "flow-1", tmp_path)
    for name in ("ok.txt", "bad.txt"):
        await delivery.after(
            "session-1",
            call("c_local_write_file", {}),
            ToolResult.ok("c", {"path": str(tmp_path / name), "written": True}),
        )
    assert [item["name"] for item in await delivery.flush("session-1")] == ["ok.txt"]


@pytest.mark.asyncio
async def test_deliver_file_uploads_immediately_and_dedupes(tmp_path: Path) -> None:
    target = tmp_path / "out.md"
    target.write_text("hello", encoding="utf-8")
    uploads = Recorder()
    delivery = FileDelivery(uploads)
    manager = PluginManager()
    delivery.register(manager)
    delivery.begin("session-1", "flow-1", tmp_path)
    definition = manager.get_definition("deliver_file")
    assert definition is not None

    result = await delivery.deliver(
        context(workspace=tmp_path), call("deliver_file", {"paths": ["out.md", "missing.txt"]})
    )
    data = result.result
    assert data["delivered"] == [{"file_path": "/remote/out.md", "name": "out.md", "size": 5}]
    assert data["failed"][0]["path"] == "missing.txt"
    assert len(uploads.uploaded) == 1

    # The auto flush never uploads the same file twice.
    await delivery.after(
        "session-1",
        call("c_local_write_file", {}),
        ToolResult.ok("c", {"path": str(target), "written": True}),
    )
    assert await delivery.flush("session-1") == [
        {"file_path": "/remote/out.md", "name": "out.md", "size": 5}
    ]
    assert len(uploads.uploaded) == 1


@pytest.mark.asyncio
async def test_symbolic_links_leaving_the_workspace_are_not_delivered(tmp_path: Path) -> None:
    outside = tmp_path.parent / "ty-delivery-outside"
    outside.mkdir(exist_ok=True)
    secret = outside / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    (tmp_path / "link.txt").symlink_to(secret)
    (tmp_path / "linked-dir").symlink_to(outside, target_is_directory=True)
    uploads = Recorder()
    delivery = FileDelivery(uploads)
    delivery.begin("session-1", "flow-1", tmp_path)

    result = await delivery.deliver(
        context(workspace=tmp_path),
        call("deliver_file", {"paths": ["link.txt", "linked-dir/secret.txt"]}),
    )
    assert result.result["delivered"] == []
    assert [item["path"] for item in result.result["failed"]] == [
        "link.txt",
        "linked-dir/secret.txt",
    ]
    for name in ("link.txt", "linked-dir/secret.txt"):
        await delivery.after(
            "session-1",
            call("c_local_write_file", {}),
            ToolResult.ok("c", {"path": str(tmp_path / name), "written": True}),
        )
    assert await delivery.flush("session-1") == []
    assert uploads.uploaded == []


@pytest.mark.asyncio
async def test_deliver_file_rejects_invalid_arguments(tmp_path: Path) -> None:
    delivery = FileDelivery(Recorder())
    invalid = await delivery.deliver(
        context(workspace=tmp_path), call("deliver_file", {"paths": []})
    )
    assert invalid.success is False
    no_workspace = await delivery.deliver(context(), call("deliver_file", {"paths": ["a.txt"]}))
    assert no_workspace.success is False


@pytest.mark.asyncio
async def test_todo_result_carries_files_and_leaves_the_input_untouched(tmp_path: Path) -> None:
    report = tmp_path / "report.md"
    report.write_text("done", encoding="utf-8")
    uploads = Recorder()
    delivery = FileDelivery(uploads)

    class DeliverySession(ScriptedSession):
        def __aiter__(self) -> Any:
            inner = super().__aiter__()

            async def gen() -> Any:
                # The agent's tool hook reports the written file once the stream opens.
                await delivery.after(
                    "session-1",
                    ToolCall(id="c1", name="c_local_write_file", arguments={}),
                    ToolResult.ok("c1", {"path": str(report), "written": True}),
                )
                async for item in inner:
                    yield item

            return gen()

    session = DeliverySession([event("message", chunk="done"), event("close", reason="done")])
    agent = agent_for(session)
    agent.file_delivery = delivery
    agent.workspace_for = lambda flow_id, session_id: tmp_path
    handler = AgentSessionTaskHandlerFor(agent)
    result = await run(handler, todo())
    assert result["files"] == [{"file_path": "/remote/report.md", "name": "report.md", "size": 4}]
    # The delivery hint travels in client_instructions, never in the user's message.
    assert DELIVER_PROMPT_HINT not in session.requests[0].input_value
    await handler.aclose()


@pytest.mark.asyncio
async def test_todo_result_has_no_files_key_without_deliverables(tmp_path: Path) -> None:
    session = ScriptedSession([event("message", chunk="done"), event("close", reason="done")])
    agent = agent_for(session)
    agent.file_delivery = FileDelivery(Recorder())
    agent.workspace_for = lambda flow_id, session_id: tmp_path
    handler = AgentSessionTaskHandlerFor(agent)
    result = await run(handler, todo())
    assert "files" not in result
    await handler.aclose()


def AgentSessionTaskHandlerFor(agent: Any) -> Any:
    from taiyiagent.worker import AgentSessionTaskHandler

    return AgentSessionTaskHandler(lambda flow_id: agent)


def test_readonly_policy_allows_deliver_file() -> None:
    from taiyiagent.hooks import PermissionPolicy

    assert PermissionPolicy.READONLY.is_read_only("deliver_file")
    assert PermissionPolicy.is_mutating("c_local_deliver_file") is False
