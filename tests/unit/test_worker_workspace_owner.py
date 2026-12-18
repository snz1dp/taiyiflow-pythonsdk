"""Per-source-user session workspaces (D10) and the workspace AGENTS.md (D11)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from taiyiagent import ChatRequest, StreamEvent, TaiyiAgent
from taiyiagent.collaboration import TaskDispatch
from taiyiagent.models import StreamProtocol
from taiyiagent.worker.auth import WorkerAuth
from taiyiagent.worker.identity import WorkerIdentity
from taiyiagent.worker.session_tasks import AgentSessionTaskHandler
from taiyiagent.worker.worker import (
    AGENTS_MD_FILENAME,
    WORKER_OWNED_SESSION_OWNER,
    DigitalWorker,
    install_workspace_instructions,
    session_workspace_owner,
)


def _task(**changes: str) -> TaskDispatch:
    fields: dict[str, str] = {
        "task_id": "task-1",
        "task_kind": "remote_task",
        "task_type": "task",
        "flow_id": "flow-1",
        "input_value": "hello",
        "session_id": "session-1",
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
    }
    fields.update(changes)
    return TaskDispatch(**fields, payload={})  # type: ignore[arg-type]  # noqa: PGH003


def test_sessions_of_one_source_user_share_one_workspace(tmp_path: Path) -> None:
    agent = TaiyiAgent(
        base_url="https://example.test",
        flow_id="flow-1",
        api_key="secret",
        stream_protocol=StreamProtocol.SSE,
        identity_path=tmp_path / "client-id",
        workspace=tmp_path / "workspace",
    )
    agent.bind_session_owner("flow-1", "session-1", "user\0user-a")
    agent.bind_session_owner("flow-1", "session-2", "user\0user-a")
    agent.bind_session_owner("flow-1", "session-3", "user\0user-b")

    first = agent.workspace_for("flow-1", "session-1")
    (first / "report.md").write_text("draft", encoding="utf-8")

    assert agent.workspace_for("flow-1", "session-2") == first
    assert (agent.workspace_for("flow-1", "session-2") / "report.md").read_text() == "draft"
    other = agent.workspace_for("flow-1", "session-3")
    assert other != first and not (other / "report.md").exists()
    # 目录名不出现来源标识，仍是现有的 UUID 形式
    for path in (first, other):
        assert "user-a" not in path.name and len(path.name) == 36


def test_unbound_sessions_and_other_flows_stay_isolated(tmp_path: Path) -> None:
    agent = TaiyiAgent(
        base_url="https://example.test",
        flow_id="flow-1",
        api_key="secret",
        stream_protocol=StreamProtocol.SSE,
        identity_path=tmp_path / "client-id",
        workspace=tmp_path / "workspace",
    )
    agent.bind_session_owner("flow-1", "session-1", "user\0user-a")

    per_session = [agent.workspace_for("flow-1", name) for name in ("s-a", "s-b", "s-c")]
    assert len(set(per_session)) == 3
    # 归属只作用于同一流程下的会话
    assert agent.workspace_for("flow-2", "session-1") not in {
        agent.workspace_for("flow-1", "session-1"),
        *per_session,
    }
    agent.bind_session_owner("flow-1", "blank", "")
    assert agent.workspace_for("flow-1", "blank") not in per_session


@pytest.mark.parametrize(
    ("kind", "identity", "owner"),
    [
        ("user", "user-a", "user\0user-a"),
        ("agent", "principal-1", "agent\0principal-1"),
        ("worker", "worker-1", WORKER_OWNED_SESSION_OWNER),
        ("", "user-a", WORKER_OWNED_SESSION_OWNER),
        ("user", "", WORKER_OWNED_SESSION_OWNER),
    ],
)
def test_session_workspace_owner_keys_by_source_principal(
    kind: str, identity: str, owner: str
) -> None:
    task = _task(source_principal_type=kind, source_principal_id=identity)
    assert session_workspace_owner(task) == owner


@pytest.mark.asyncio
async def test_handler_binds_every_task_session_to_its_source_user() -> None:
    owners: dict[str, str] = {}

    class FakeSession:
        session_id = "session-1"
        state = "done"
        run_context = SimpleNamespace(run_id="run-1")

    class FakeAgent:
        def bind_session_owner(self, flow_id: str, session_id: str, owner: str) -> None:
            owners[f"{flow_id}\0{session_id}"] = owner

        def session(self, session_id: str | None = None, **hooks: object) -> FakeSession:
            self_session = FakeSession()
            self_session.session_id = session_id or "generated"
            return self_session

        async def aclose(self) -> None:
            return None

    handler = AgentSessionTaskHandler(
        lambda flow_id: FakeAgent(), session_owner=session_workspace_owner
    )  # type: ignore[arg-type,return-value]
    run_calls: list[str] = []

    async def fake_run(execution: object, task: TaskDispatch, **options: object) -> str:
        run_calls.append(task.session_id)
        return "ok"

    handler._run = fake_run  # type: ignore[method-assign]

    await handler.execute(_task(source_principal_type="user", source_principal_id="user-a"), None)
    await handler.execute(
        _task(
            task_id="task-2",
            session_id="session-2",
            source_principal_type="user",
            source_principal_id="user-a",
        ),
        None,
    )
    await handler.execute(
        _task(
            task_id="task-3",
            task_kind="todo",
            child_session_id="child-1",
            source_principal_type="user",
            source_principal_id="user-b",
        ),
        None,
    )
    await handler.execute(
        _task(task_id="task-4", session_id="schedule-1", task_type="schedule"), None
    )

    assert run_calls == ["session-1", "session-2", "child-1", "schedule-1"]
    assert owners == {
        "flow-1\0session-1": "user\0user-a",
        "flow-1\0session-2": "user\0user-a",
        "flow-1\0child-1": "user\0user-b",
        "flow-1\0schedule-1": WORKER_OWNED_SESSION_OWNER,
    }
    await handler.aclose()


@pytest.mark.asyncio
async def test_handler_without_an_owner_keeps_one_workspace_per_session() -> None:
    owners: list[str] = []

    class FakeAgent:
        def bind_session_owner(self, flow_id: str, session_id: str, owner: str) -> None:
            owners.append(owner)

    handler = AgentSessionTaskHandler(lambda flow_id: FakeAgent())  # type: ignore[arg-type,return-value]
    handler._bind_session_owner(FakeAgent(), _task(), "session-1")  # type: ignore[arg-type]
    handler._session_owner = session_workspace_owner
    handler._bind_session_owner(FakeAgent(), _task(), "session-1")  # type: ignore[arg-type]
    assert owners == [WORKER_OWNED_SESSION_OWNER]


@pytest.mark.asyncio
@respx.mock
async def test_worker_reads_only_the_workspace_root_agents_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    configured = tmp_path / "configured"
    configured.mkdir()
    (workspace / AGENTS_MD_FILENAME).write_text("workspace agents", encoding="utf-8")
    (workspace / "CLAUDE.md").write_text("workspace claude", encoding="utf-8")
    (workspace / "AGENTS.local.md").write_text("workspace local", encoding="utf-8")
    (configured / "CLAUDE.md").write_text("configured claude", encoding="utf-8")
    worker = DigitalWorker(
        base_url="https://example.test",
        auth=WorkerAuth.api_key("secret"),
        workspace=workspace,
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=lambda *args: None,
        instruction_directories=(configured,),
    )
    respx.get("https://example.test/api/v1/run/flow-1/metadata").mock(
        return_value=httpx.Response(200, json={"id": "flow-1", "features": []})
    )
    requests: list[ChatRequest] = []

    async def events(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield StreamEvent(event="message", chunk="ok", run_id="run-1")
        yield StreamEvent(event="close", run_finished=True)

    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        # 真实的 _open_stream 先装配工具与项目指令，再解析协议并建立网络流；只省略后两步
        await agent._prepare_tool_supply(agent.sessions.get(request.session_id), request)
        requests.append(request.model_copy(deep=True))
        return events(request)

    try:
        agent = worker._session_handler.agent_for("flow-1")
        monkeypatch.setattr(agent, "_open_stream", open_stream)
        # 真实的请求装配路径：工作区层与配置目录一起随首帧发送
        async for _ in agent.session("session-1").chat("hello"):
            pass

        # 配置的指令目录原样保留；主工作区只以单个文件的形式加入
        assert agent.instruction_directories == (configured,)
        assert agent.instruction_files == (workspace.resolve() / AGENTS_MD_FILENAME,)
        package = requests[0].client_instructions
        assert isinstance(package, dict)
        assert [(layer["filePath"], layer["content"]) for layer in package["layers"]] == [
            (AGENTS_MD_FILENAME, "workspace agents"),
            ("CLAUDE.md", "configured claude"),
        ]
        assert package["merged"].startswith(
            f"[Instructions from {AGENTS_MD_FILENAME} (project, priority 20)]\nworkspace agents"
        )
        # 主工作区根下的 CLAUDE.md、AGENTS.local.md 不会进入任何层
        assert "workspace claude" not in package["merged"]
        assert "workspace local" not in package["merged"]

        # 没有主工作区 AGENTS.md 时不加入文件；主工作区本身已配置为指令目录时不重复读取
        (workspace / AGENTS_MD_FILENAME).unlink()
        assert worker._new_agent("flow-2").instruction_files == ()
        (workspace / AGENTS_MD_FILENAME).write_text("workspace agents", encoding="utf-8")
        worker.instruction_directories = (workspace, configured)
        assert worker._new_agent("flow-3").instruction_files == ()
    finally:
        worker.instruction_directories = ()
        await worker.aclose()


def test_install_workspace_instructions_follows_the_shipped_copy(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    # 没有随配置提供的 AGENTS.md：主工作区保持原样
    assert install_workspace_instructions(config_dir, workspace) is False
    assert not workspace.exists()
    (workspace / AGENTS_MD_FILENAME).parent.mkdir(parents=True)
    (workspace / AGENTS_MD_FILENAME).write_text("old", encoding="utf-8")
    assert install_workspace_instructions(config_dir, workspace) is False
    assert (workspace / AGENTS_MD_FILENAME).read_text() == "old"
    assert install_workspace_instructions(None, workspace) is False

    (config_dir / AGENTS_MD_FILENAME).write_bytes("新指令\n".encode())
    assert install_workspace_instructions(config_dir, workspace) is True

    # 主工作区已有的同名文件以随配置提供的内容为准
    assert (workspace / AGENTS_MD_FILENAME).read_bytes() == "新指令\n".encode()
    assert sorted(path.name for path in workspace.iterdir()) == [AGENTS_MD_FILENAME]
