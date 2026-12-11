"""Phase 25.2–25.6: DigitalWorker principal wiring (Java 17b8921 DigitalWorker).

Handshake client-type by auth form, session principal resolution, notification
fan-out with task_result reconciliation, kicked-with-credential handling, and
the /agents/client/principals todo / notice / policy entry points.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from taiyiagent.collaboration import TaskDispatch
from taiyiagent.errors import AuthenticationError, ConfigurationError
from taiyiagent.transport import NoticeCreate, NotificationPolicy, TodoCreate
from taiyiagent.worker import (
    DigitalWorker,
    TaskExecutionState,
    WorkerAuth,
    WorkerHook,
    WorkerIdentity,
)

from .test_worker_auth import MemoryCredentialStore
from .test_worker_runtime import FakeCollaboration, IdentityValidator

BASE = "https://example.test"
PRINCIPALS = BASE + "/api/v1/agents/client/principals"
TASK = BASE + "/api/v1/agents/client/collaborations/task-1"


class Recorder(WorkerHook):
    def __init__(self) -> None:
        self.notifications: list[dict[str, Any]] = []
        self.errors: list[tuple[str, BaseException]] = []

    async def on_notification(self, delivery: dict[str, Any]) -> None:
        self.notifications.append(delivery)

    async def on_error(self, stage: str, error: BaseException) -> None:
        self.errors.append((stage, error))


def build(
    tmp_path: Path,
    auth: WorkerAuth,
    collaboration: FakeCollaboration | None = None,
    **kwargs: Any,
) -> DigitalWorker:
    values: dict[str, Any] = {
        "base_url": BASE,
        "auth": auth,
        "workspace": tmp_path / "workspace",
        "identity": WorkerIdentity("worker-1", "Worker"),
        "identity_validator": IdentityValidator(),
        "collaboration": collaboration or FakeCollaboration(),
    }
    values.update(kwargs)
    return DigitalWorker(**values)  # type: ignore[arg-type]


def human_auth() -> WorkerAuth:
    return WorkerAuth.persistent_token("pt-1", "device-1", MemoryCredentialStore())


def test_handshake_client_type_follows_the_auth_form() -> None:
    workspace = Path.cwd() / "unused-workspace"
    assert (
        build(workspace, WorkerAuth.api_key("k"))._resolve_collaboration_client_type() == "agentbot"
    )
    assert build(workspace, WorkerAuth.jwt("j"))._resolve_collaboration_client_type() == "agentbot"
    assert build(workspace, human_auth())._resolve_collaboration_client_type() == "text"
    with_credential = WorkerAuth.api_key("k").with_principal_credential("tyac-abc")
    assert build(workspace, with_credential)._resolve_collaboration_client_type() == "assistant"
    configured = build(workspace, WorkerAuth.api_key("k"), collaboration_client_type="text")
    assert configured._resolve_collaboration_client_type() == "text"


def test_human_account_cannot_self_report_assistant_or_agentbot() -> None:
    for client_type in ("assistant", "agentbot"):
        worker = build(Path.cwd(), human_auth(), collaboration_client_type=client_type)
        with pytest.raises(ConfigurationError, match="human account"):
            worker._resolve_collaboration_client_type()


@pytest.mark.asyncio
@respx.mock
async def test_human_account_self_report_fails_before_any_request(tmp_path: Path) -> None:
    worker = build(tmp_path, human_auth(), collaboration_client_type="assistant")
    with pytest.raises(ConfigurationError, match="human account"):
        await worker.start()
    assert not any(route.called for route in respx.routes)  # type: ignore[attr-defined]


def test_session_principal_id_resolution() -> None:
    workspace = Path.cwd() / "unused-workspace"

    def worker(auth: WorkerAuth, **kwargs: Any) -> DigitalWorker:
        built = build(workspace, auth, **kwargs)
        collaboration = built._collaboration
        assert isinstance(collaboration, FakeCollaboration)
        collaboration.principal_id = "principal-ready"
        return built

    # Explicit identity.principal_id always wins.
    assert (
        worker(WorkerAuth.api_key("k"), principal_id="p-config")._session_principal_id()
        == "p-config"
    )
    # Service forms use the principal announced by connection.ready.
    assert worker(WorkerAuth.api_key("k"))._session_principal_id() == "principal-ready"
    assert worker(WorkerAuth.api_key("k"))._session_principal_id() != "stale"
    # The human form keeps the platform default: nothing is injected.
    assert worker(human_auth())._session_principal_id() is None
    # ... unless a tyac- credential turns it into a principal connection.
    overlaid = human_auth().with_principal_credential("tyac-abc")
    assert worker(overlaid)._session_principal_id() == "principal-ready"
    # Read per request: a late ready frame is picked up without a restart.
    late = build(workspace, WorkerAuth.api_key("k"))
    assert late.principal_id is None
    assert isinstance(late._collaboration, FakeCollaboration)
    late._collaboration.principal_id = "principal-late"
    assert late._session_principal_id() == "principal-late"


@pytest.mark.asyncio
async def test_ready_requests_recent_notifications_once(tmp_path: Path) -> None:
    collaboration = FakeCollaboration()
    worker = build(tmp_path, WorkerAuth.api_key("k"), collaboration)
    await worker.start()
    assert collaboration.fetched_notifications == [50]
    await worker.aclose()


@pytest.mark.asyncio
async def test_notification_reaches_hooks_and_a_broken_hook_is_isolated(tmp_path: Path) -> None:
    class Broken(WorkerHook):
        async def on_notification(self, delivery: dict[str, Any]) -> None:
            raise RuntimeError("hook down")

    broken, recorder = Broken(), Recorder()
    worker = build(tmp_path, WorkerAuth.api_key("k"), worker_hooks=(broken, recorder))
    delivery = {"intent": "notice", "delivery_id": "d-1", "payload": {"text": "hi"}}
    await worker._on_notification(delivery)
    assert recorder.notifications == [delivery]
    assert [stage for stage, _ in recorder.errors] == ["notification"]
    assert isinstance(recorder.errors[0][1], RuntimeError)
    await worker.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_task_result_reconciles_in_a_background_task(tmp_path: Path) -> None:
    """The REST lookup never runs on the collaboration read loop."""
    lookup = respx.get(TASK).mock(return_value=httpx.Response(200, json={"status": "success"}))
    recorder = Recorder()
    worker = build(tmp_path, WorkerAuth.api_key("k"), worker_hooks=(recorder,))
    worker._reconciler._local_state = lambda task_id: TaskExecutionState.FAILED  # type: ignore[method-assign]
    await worker._on_notification(
        {"intent": "task_result", "payload": {"task_id": "task-1", "status": "success"}}
    )
    assert not lookup.called
    await asyncio.gather(*worker._reconcile_tasks)
    assert lookup.call_count == 1
    assert [stage for stage, _ in recorder.errors] == ["task-result-reconcile"]
    assert "read-only" in str(recorder.errors[0][1])
    await worker.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_dispatched_todo_status_tracks_the_platform_result(tmp_path: Path) -> None:
    created = respx.post(PRINCIPALS + "/todos").mock(
        return_value=httpx.Response(200, json={"id": "todo-9", "status": "pending"})
    )
    lookup = respx.get(TASK.replace("task-1", "todo-9")).mock(
        return_value=httpx.Response(200, json={"status": "success"})
    )
    worker = build(tmp_path, WorkerAuth.api_key("k"))
    task = await worker.dispatch_todo(
        TodoCreate("principal-b", "summarise the report", files=("a.txt",), flow_id="flow-1")
    )
    assert task == {"id": "todo-9", "status": "pending"}
    body = json.loads(created.calls[0].request.content)
    assert body == {
        "target_principal_id": "principal-b",
        "prompt": "summarise the report",
        "flow_id": "flow-1",
        "files": ["a.txt"],
    }
    assert worker.dispatched_todo_status("todo-9") == ""
    await worker._on_notification(
        {"intent": "task_result", "payload": {"task_id": "todo-9", "status": "success"}}
    )
    await asyncio.gather(*worker._reconcile_tasks)
    assert worker.dispatched_todo_status("todo-9") == "success"
    assert not lookup.called  # a dispatched todo is tracked, never reconciled by lookup
    assert worker.dispatched_todo_status("unknown") is None
    await worker.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_notice_and_notification_policy_calls(tmp_path: Path) -> None:
    notice = respx.post(PRINCIPALS + "/notices").mock(
        return_value=httpx.Response(200, json={"id": "n-1"})
    )
    respx.get(PRINCIPALS + "/principal-b/notification-policy").mock(
        return_value=httpx.Response(200, json={"channels": ["desktop_ws"]})
    )
    updated = respx.put(PRINCIPALS + "/principal-b/notification-policy").mock(
        return_value=httpx.Response(200, json={"ok": True})
    )
    worker = build(tmp_path, WorkerAuth.api_key("k"))
    assert await worker.send_notice(
        NoticeCreate("principal-b", "build done", intent="task_result")
    ) == {"id": "n-1"}
    assert json.loads(notice.calls[0].request.content) == {
        "target_principal_id": "principal-b",
        "text": "build done",
        "intent": "task_result",
    }
    assert await worker.notification_policy("principal-b") == {"channels": ["desktop_ws"]}
    assert await worker.update_notification_policy(
        "principal-b", NotificationPolicy(("desktop_ws",), quiet_hours="22:00-08:00")
    ) == {"ok": True}
    body = json.loads(updated.calls[0].request.content)
    assert body["channels"] == ["desktop_ws"]
    assert body["quiet_hours"] == "22:00-08:00"
    assert worker.dispatched_todo_status("n-1") is None  # a notice has no task lifecycle
    await worker.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_principal_credential_cannot_call_the_principals_api(tmp_path: Path) -> None:
    """tyac- is outside the backend REST whitelist: rejected locally, no HTTP."""
    routes = [
        respx.post(PRINCIPALS + "/todos").mock(return_value=httpx.Response(200, json={})),
        respx.post(PRINCIPALS + "/notices").mock(return_value=httpx.Response(200, json={})),
        respx.get(PRINCIPALS + "/p/notification-policy").mock(
            return_value=httpx.Response(200, json={})
        ),
        respx.put(PRINCIPALS + "/p/notification-policy").mock(
            return_value=httpx.Response(200, json={})
        ),
    ]
    worker = build(tmp_path, WorkerAuth.api_key("k").with_principal_credential("tyac-abc"))
    calls = [
        worker.dispatch_todo(TodoCreate("principal-b", "hi")),
        worker.send_notice(NoticeCreate("principal-b", "hi")),
        worker.notification_policy("p"),
        worker.update_notification_policy("p", NotificationPolicy(("inbox",))),
    ]
    for call in calls:
        with pytest.raises(ConfigurationError, match="tyac-"):
            await call
    assert not any(route.called for route in routes)


@pytest.mark.asyncio
async def test_kicked_for_an_invalid_principal_credential_needs_an_operator(tmp_path: Path) -> None:
    recorder = Recorder()
    worker = build(
        tmp_path,
        WorkerAuth.api_key("k").with_principal_credential("tyac-abc"),
        worker_hooks=(recorder,),
    )
    await worker._kicked("接入凭证无效，请更换凭证后重连")
    assert [stage for stage, _ in recorder.errors] == ["credential"]
    assert isinstance(recorder.errors[0][1], AuthenticationError)
    assert "tyac-abc" not in str(recorder.errors[0][1])
    assert worker.state.value == "offline"

    # Any other kick reason, or an account without a principal credential, is a plain disconnect.
    plain = Recorder()
    account = build(tmp_path, WorkerAuth.api_key("k"), worker_hooks=(plain,))
    await account._kicked("凭证无效")
    await worker._kicked("同一 worker 重复上线")
    assert plain.errors == []
    assert len(recorder.errors) == 1


@pytest.mark.asyncio
@respx.mock
async def test_principal_credential_header_merges_with_explicit_headers(tmp_path: Path) -> None:
    captured: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={})

    respx.get(PRINCIPALS + "/principal-b/notification-policy").mock(side_effect=record)
    auth = WorkerAuth.api_key("k").with_principal_credential("tyac-abc")
    worker = build(tmp_path, auth, credential_headers={"X-Tenant": "t-1"})
    await worker._rest.get(PRINCIPALS + "/principal-b/notification-policy")
    headers = captured[0].headers
    assert headers["X-Taiyi-Principal-Credential"] == "tyac-abc"
    assert headers["X-Tenant"] == "t-1"
    assert headers["Authorization"] == "Bearer k"
    await worker.aclose()


def probe_task() -> TaskDispatch:
    return TaskDispatch.from_payload(
        {
            "task_id": "todo-1",
            "task_kind": "todo",
            "version": 1,
            "flow_id": "flow-1",
            "prompt": "hi",
            "source_principal_type": "agent",
            "source_principal_id": "principal-source",
        },
        "task",
    )


@pytest.mark.asyncio
@respx.mock
async def test_same_owner_probe_requires_both_proofs(tmp_path: Path) -> None:
    """The task record anchors the account, the task list proves the platform
    assigned the source principal to that same account."""
    worker = build(tmp_path, WorkerAuth.api_key("k"))
    record = respx.get(TASK.replace("task-1", "todo-1")).mock(
        return_value=httpx.Response(
            200,
            json={
                "owner_user_id": "user-1",
                "source_principal_id": "principal-source",
                "source_principal_type": "agent",
            },
        )
    )
    listing = respx.get(BASE + "/api/v1/agents/client/collaborations").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": [
                    {"principal_id": "principal-other", "owner_user_id": "user-1"},
                    {"principal_id": "principal-source", "owner_user_id": "user-1"},
                ]
            },
        )
    )
    assert await worker._same_owner_probe(probe_task()) is True
    assert b"limit=100" in listing.calls[0].request.url.query

    # Same principal under another account is not a proof.
    listing.mock(
        return_value=httpx.Response(
            200, json={"data": [{"principal_id": "principal-source", "owner_user_id": "user-2"}]}
        )
    )
    assert await worker._same_owner_probe(probe_task()) is None

    # The task record must name the source principal of this dispatch.
    record.mock(
        return_value=httpx.Response(
            200, json={"owner_user_id": "user-1", "source_principal_id": "someone-else"}
        )
    )
    assert await worker._same_owner_probe(probe_task()) is None

    # An unreachable platform answers None: the todo still runs, un-forwarded.
    record.side_effect = ConnectionError("gateway down")
    assert await worker._same_owner_probe(probe_task()) is None
    await worker.aclose()


class SilentCollaboration(FakeCollaboration):
    """Accepts start() but never signals connection.ready."""

    async def start(self) -> None:
        self.is_connected = True


@pytest.mark.asyncio
async def test_start_timeout_message_names_the_last_connection_error(tmp_path: Path) -> None:
    collaboration = SilentCollaboration()
    collaboration.last_connection_error = "InvalidStatus (HTTP 401)"
    worker = build(tmp_path, WorkerAuth.api_key("k"), collaboration, connect_timeout=0.05)
    with pytest.raises(TimeoutError) as excinfo:
        await worker.start()
    assert str(excinfo.value) == (
        "Collaboration connection was not ready before timeout "
        "(last connection error: InvalidStatus (HTTP 401); check worker credentials)"
    )
    assert worker.state.value == "offline"


@pytest.mark.asyncio
async def test_start_timeout_message_stays_generic_without_a_connection_error(
    tmp_path: Path,
) -> None:
    worker = build(tmp_path, WorkerAuth.api_key("k"), SilentCollaboration(), connect_timeout=0.05)
    with pytest.raises(TimeoutError) as excinfo:
        await worker.start()
    assert str(excinfo.value) == "Collaboration connection was not ready before timeout"
