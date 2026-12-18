from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from taiyiagent import (
    ChatRequest,
    ResumableCheckpoint,
    ResumeRequest,
    SessionConflictError,
    SessionState,
    StreamEvent,
    TaiyiAgent,
    TransportError,
)
from taiyiagent.collaboration import TaskDispatch
from taiyiagent.worker import DigitalWorker, WorkerAuth, WorkerIdentity, WorkerState
from taiyiagent.worker.session_owners import SESSION_OWNERS_FILENAME, SessionOwnerStore
from taiyiagent.worker.session_tasks import AgentSessionTaskHandler, _new_execution

BASE = "https://example.test"
RESUMABLE_PATH = f"{BASE}/api/v1/run/checkpoints/resumable"
KEY = "flow-1\0session-1"


def event(name: str, **data: object) -> StreamEvent:
    return StreamEvent(event=name, data=data)


def make_agent(tmp_path: Path, **kwargs: object) -> TaiyiAgent:
    options: dict[str, object] = {
        "base_url": BASE,
        "flow_id": "flow-1",
        "api_key": "secret",
        "stream_protocol": "sse",
        "identity_path": tmp_path / "client-id",
        "enable_builtin_tools": False,
        "permission_policy": "auto",
        "recovery_min_backoff": 0,
        "recovery_max_backoff": 0,
        "recovery_max_attempts": 1,
    }
    options.update(kwargs)
    return TaiyiAgent(**options)  # type: ignore[arg-type]


def patch_stream(
    monkeypatch: pytest.MonkeyPatch,
    agent: TaiyiAgent,
    factory: Callable[[ChatRequest], AsyncIterator[StreamEvent]],
    requests: list[ChatRequest],
) -> None:
    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        requests.append(request.model_copy(deep=True))
        return factory(request)

    monkeypatch.setattr(agent, "_open_stream", open_stream)


async def complete(request: ChatRequest) -> AsyncIterator[StreamEvent]:
    yield event("message", chunk="a", run_id="run-1")
    yield event("message", chunk="b", run_id="run-1")
    yield event("close", run_finished=True)


async def initial_hold(request: ChatRequest) -> AsyncIterator[StreamEvent]:
    yield event("message", chunk="working", run_id="run-1")
    await asyncio.Event().wait()


def checkpoint(status: str = "ready", **overrides: object) -> ResumableCheckpoint:
    # /run/checkpoints/resumable 只返回 paused/ready（Phase 17.4）。
    values: dict[str, object] = {
        "id": "checkpoint-1",
        "flow_id": "flow-1",
        "session_id": "session-1",
        "run_id": "run-1",
        "status": status,
        "version": 3,
    }
    values.update(overrides)
    return ResumableCheckpoint(**values)  # type: ignore[arg-type]


def resume_request(**overrides: object) -> ResumeRequest:
    values: dict[str, object] = {
        "notification_id": "checkpoint-1:3",
        "checkpoint_id": "checkpoint-1",
        "checkpoint_version": 3,
        "session_id": "session-1",
        "run_id": "run-1",
        "flow_id": "flow-1",
        "resume_stage": "tool_results",
        "reason": "tool_results_ready",
        "expires_at": None,
        "payload": {},
    }
    values.update(overrides)
    return ResumeRequest(**values)  # type: ignore[arg-type]


def mock_resumable(*checkpoints: ResumableCheckpoint) -> respx.Route:
    return respx.get(RESUMABLE_PATH).mock(
        return_value=httpx.Response(
            200, json=[item.model_dump(mode="json") for item in checkpoints]
        )
    )


async def wait_until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(1):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.005)


@respx.mock
async def test_resume_adopts_idle_session_and_acks_accepted_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = mock_resumable(checkpoint())
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, complete, requests)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    acks: list[str] = []

    async def ack(result: str) -> None:
        acks.append(result)

    await handler.resume_agent_loop(resume_request(), ack)
    execution = handler._sessions[KEY]
    assert execution.resume_task is not None
    await execution.resume_task
    assert acks == ["accepted"]
    assert route.call_count == 1
    assert requests[0].execution_mode == "resume"
    assert requests[0].checkpoint_id == "checkpoint-1"
    assert requests[0].checkpoint_version == 3
    assert execution.session.state is SessionState.DONE
    await handler.aclose()


@respx.mock
async def test_plain_resume_from_idle_still_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = make_agent(tmp_path)
    session = agent.session("session-1")
    with pytest.raises(SessionConflictError):
        await session.resume()
    await agent.aclose()


@respx.mock
async def test_resume_already_running_skips_platform_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    route = mock_resumable(checkpoint())
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, initial_hold, requests)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    execution = _new_execution(agent, "session-1")
    handler._sessions[KEY] = execution
    stream = execution.session.chat("hello")
    await stream.__anext__()
    assert execution.session.state is SessionState.STREAMING
    acks: list[str] = []

    async def ack(result: str) -> None:
        acks.append(result)

    await handler.resume_agent_loop(resume_request(), ack)
    assert acks == ["already_running"]
    assert not route.called
    await stream.aclose()
    await handler.aclose()


@respx.mock
async def test_resume_ignored_stale_when_no_exact_match(tmp_path: Path) -> None:
    route = mock_resumable(checkpoint(version=2), checkpoint(id="checkpoint-other"))
    agent = make_agent(tmp_path)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    acks: list[str] = []

    async def ack(result: str) -> None:
        acks.append(result)

    await handler.resume_agent_loop(resume_request(), ack)
    assert acks == ["ignored_stale"]
    assert route.call_count == 1
    assert not handler._sessions
    await handler.aclose()


@respx.mock
async def test_resume_adopt_rejects_different_run(tmp_path: Path) -> None:
    mock_resumable(checkpoint())
    agent = make_agent(tmp_path)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    execution = _new_execution(agent, "session-1")
    execution.session.run_context.run_id = "run-9"
    handler._sessions[KEY] = execution
    acks: list[str] = []

    async def ack(result: str) -> None:
        acks.append(result)

    await handler.resume_agent_loop(resume_request(), ack)
    assert acks == ["ignored_stale"]
    assert handler._sessions[KEY] is execution
    assert execution.session.state is SessionState.IDLE
    await handler.aclose()


@respx.mock
async def test_resume_replaces_finished_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_resumable(checkpoint())
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, complete, requests)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    execution = _new_execution(agent, "session-1")
    handler._sessions[KEY] = execution
    stream = execution.session.chat("hello")
    async for _ in stream:
        pass
    assert execution.session.state is SessionState.DONE
    acks: list[str] = []

    async def ack(result: str) -> None:
        acks.append(result)

    await handler.resume_agent_loop(resume_request(), ack)
    replacement = handler._sessions[KEY]
    assert replacement is not execution
    assert replacement.resume_task is not None
    await replacement.resume_task
    assert acks == ["accepted"]
    await handler.aclose()


@respx.mock
async def test_concurrent_resumes_serialize_per_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow_resumable(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.02)
        return httpx.Response(200, json=[checkpoint().model_dump(mode="json")])

    respx.get(RESUMABLE_PATH).mock(side_effect=slow_resumable)
    agent = make_agent(tmp_path)
    requests: list[ChatRequest] = []
    patch_stream(monkeypatch, agent, initial_hold, requests)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    acks: list[str] = []

    async def ack(result: str) -> None:
        acks.append(result)

    first = asyncio.create_task(handler.resume_agent_loop(resume_request(), ack))
    second = asyncio.create_task(
        handler.resume_agent_loop(resume_request(notification_id="checkpoint-1:3#2"), ack)
    )
    await asyncio.gather(first, second)
    await wait_until(lambda: len(acks) == 2)
    assert sorted(acks) == ["accepted", "already_running"]
    assert len(requests) == 1
    await handler.aclose()


@respx.mock
async def test_resume_failure_propagates_for_redelivery(tmp_path: Path) -> None:
    respx.get(RESUMABLE_PATH).mock(side_effect=httpx.ConnectError("platform down"))
    agent = make_agent(tmp_path)
    handler = AgentSessionTaskHandler(lambda flow_id: agent)
    acks: list[str] = []

    async def ack(result: str) -> None:
        acks.append(result)

    with pytest.raises(TransportError):
        await handler.resume_agent_loop(resume_request(), ack)
    assert not acks
    await handler.aclose()


async def test_worker_paused_or_offline_acks_ignored_stopped(tmp_path: Path) -> None:
    sent: list[tuple[str, str, int, str | None]] = []

    async def send_resume_notification_ack(
        notification_id: str, checkpoint_id: str, checkpoint_version: int, result: str | None = None
    ) -> bool:
        sent.append((notification_id, checkpoint_id, checkpoint_version, result))
        return True

    worker = DigitalWorker(
        base_url=BASE,
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path / "workspace",
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=SimpleNamespace(validate=lambda *args: None),
    )

    async def aclose() -> None:
        return None

    worker._collaboration = SimpleNamespace(  # type: ignore[assignment]
        send_resume_notification_ack=send_resume_notification_ack,
        aclose=aclose,
    )
    assert worker.state is WorkerState.OFFLINE
    await worker._resume_agent_loop(resume_request())
    assert sent == [("checkpoint-1:3", "checkpoint-1", 3, "ignored_stopped")]

    worker._runtime.pause()
    await worker._resume_agent_loop(resume_request())
    assert len(sent) == 2
    assert sent[1][3] == "ignored_stopped"
    await worker.aclose()


# --- session workspace owner survives a worker restart (D10) ---------------------


def source_user_task(task_id: str, session_id: str, user: str) -> TaskDispatch:
    fields: dict[str, str] = {
        "task_id": task_id,
        "task_kind": "remote_task",
        "task_type": "task",
        "flow_id": "flow-1",
        "input_value": "hello",
        "session_id": session_id,
        "instance_id": "",
        "request_mode": "agent",
        "version": "1",
        "child_session_id": "",
        "child_run_id": "",
        "source_session_id": "",
        "source_run_id": "",
        "source_message_id": "",
        "schedule_id": "",
        "run_record_id": "",
        "source_principal_type": "user",
        "source_principal_id": user,
    }
    return TaskDispatch(**fields, payload={})  # type: ignore[arg-type]  # noqa: PGH003


def make_worker(tmp_path: Path, *, state: bool = True) -> DigitalWorker:
    return DigitalWorker(
        base_url=BASE,
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path / "workspace",
        state_dir=tmp_path / "state" if state else None,
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=SimpleNamespace(validate=lambda *args: None),
    )


@respx.mock
async def test_resumed_session_keeps_its_source_user_workspace_after_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mock_resumable(checkpoint())
    worker = make_worker(tmp_path)
    before = worker._session_handler.agent_for("flow-1")
    patch_stream(monkeypatch, before, complete, [])
    await worker.execute(source_user_task("task-1", "session-1", "user-a"), None)
    await worker.execute(source_user_task("task-2", "session-2", "user-a"), None)
    await worker.execute(source_user_task("task-3", "session-3", "user-b"), None)
    shared = before.workspace_for("flow-1", "session-1")
    assert before.workspace_for("flow-1", "session-2") == shared
    user_b = before.workspace_for("flow-1", "session-3")
    assert user_b != shared
    state_file = tmp_path / "state" / SESSION_OWNERS_FILENAME
    assert json.loads(state_file.read_text(encoding="utf-8")) == {
        "flow-1\0session-1": "user\0user-a",
        "flow-1\0session-2": "user\0user-a",
        "flow-1\0session-3": "user\0user-b",
    }
    await worker.aclose()

    # 重启：全新的进程内状态，同一个 state 目录与工作区
    restarted = make_worker(tmp_path)
    after = restarted._session_handler.agent_for("flow-1")
    resumed: list[ChatRequest] = []
    patch_stream(monkeypatch, after, complete, resumed)
    acks: list[str] = []

    async def ack(result: str) -> None:
        acks.append(result)

    await restarted._session_handler.resume_agent_loop(resume_request(), ack)
    execution = restarted._session_handler._sessions[KEY]
    assert execution.resume_task is not None
    await execution.resume_task

    assert acks == ["accepted"]
    assert resumed[0].execution_mode == "resume"
    assert resumed[0].session_id == "session-1"
    # 恢复的会话落在来源用户 A 重启前共用的工作区，而不是按会话新建的目录
    assert after.workspace_for("flow-1", "session-1") == shared
    assert after.workspace_for("flow-1", "session-2") == shared
    # 其他来源用户的会话仍然隔离
    assert after.workspace_for("flow-1", "session-3") == user_b
    assert after.workspace_for("flow-1", "session-4") not in {shared, user_b}
    await restarted.aclose()


@respx.mock
async def test_session_owner_bindings_stay_in_memory_without_a_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = make_worker(tmp_path, state=False)
    agent = worker._session_handler.agent_for("flow-1")
    patch_stream(monkeypatch, agent, complete, [])
    await worker.execute(source_user_task("task-1", "session-1", "user-a"), None)
    await worker.execute(source_user_task("task-2", "session-2", "user-a"), None)
    await worker.execute(source_user_task("task-3", "session-3", "user-b"), None)

    shared = agent.workspace_for("flow-1", "session-1")
    assert agent.workspace_for("flow-1", "session-2") == shared
    assert agent.workspace_for("flow-1", "session-3") != shared
    assert worker.state_dir is None
    written = {name for _, _, files in os.walk(tmp_path) for name in files}
    assert SESSION_OWNERS_FILENAME not in written
    await worker.aclose()


def _restored(store: SessionOwnerStore, flow_id: str = "flow-1") -> list[tuple[str, str, str]]:
    bound: list[tuple[str, str, str]] = []
    store.restore(SimpleNamespace(bind_session_owner=lambda *args: bound.append(args)), flow_id)
    return bound


def _warnings(caplog: pytest.LogCaptureFixture, text: str) -> int:
    return sum(text in record.getMessage() for record in caplog.records)


def test_session_owner_store_ignores_an_unreadable_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state_dir = tmp_path / "state"
    state_file = state_dir / SESSION_OWNERS_FILENAME
    state_dir.mkdir()
    for content in ("not json", "{"):
        state_file.write_text(content, encoding="utf-8")
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="taiyiagent.worker.session_owners"):
            assert _restored(SessionOwnerStore(state_dir)) == []
            assert _warnings(caplog, "Unable to read") == 1

    # 合法的 JSON 但条目不合法时静默忽略
    for content in ('["flow-1"]', '{"flow-1\\0session-1": 7, 5: "user\\0user-a"}'):
        state_file.write_text(content, encoding="utf-8")
        assert _restored(SessionOwnerStore(state_dir)) == []

    # 损坏的文件不影响之后的写入：下一次绑定会整体替换成合法内容
    store = SessionOwnerStore(state_dir)
    store.bind("flow-1", "session-1", "user\0user-a")
    assert json.loads(state_file.read_text(encoding="utf-8")) == {
        "flow-1\0session-1": "user\0user-a"
    }
    assert _restored(SessionOwnerStore(state_dir)) == [("flow-1", "session-1", "user\0user-a")]
    # 其他 flow 的绑定不会被恢复到当前 flow
    store.bind("flow-2", "session-1", "user\0user-b")
    assert _restored(SessionOwnerStore(state_dir)) == [("flow-1", "session-1", "user\0user-a")]


def test_session_owner_store_keeps_the_binding_when_the_write_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # 占住状态目录路径的文件让 mkdir 失败
    state_dir = tmp_path / "state"
    state_dir.write_text("", encoding="utf-8")
    store = SessionOwnerStore(state_dir)
    with caplog.at_level(logging.WARNING, logger="taiyiagent.worker.session_owners"):
        store.bind("flow-1", "session-1", "user\0user-a")
        store.bind("flow-1", "session-2", "user\0user-b")
    assert _warnings(caplog, "Unable to persist") == 2
    # 写入失败不影响本次运行内的共享
    assert _restored(store) == [
        ("flow-1", "session-1", "user\0user-a"),
        ("flow-1", "session-2", "user\0user-b"),
    ]
    assert [item.name for item in tmp_path.iterdir()] == ["state"]


def test_session_owner_store_skips_blank_session_ids_without_creating_the_directory(
    tmp_path: Path,
) -> None:
    store = SessionOwnerStore(tmp_path / "state")
    store.bind("flow-1", "", "user\0user-a")
    store.bind("flow-1", "session-1", "user\0user-a")
    store.bind("flow-1", "session-1", "user\0user-a")
    assert json.loads(
        (tmp_path / "state" / SESSION_OWNERS_FILENAME).read_text(encoding="utf-8")
    ) == {"flow-1\0session-1": "user\0user-a"}
