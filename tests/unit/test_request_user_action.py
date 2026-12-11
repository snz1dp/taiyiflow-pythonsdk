"""27.1 AT-A: request_user_action suspension, validation and gating."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from taiyiagent import ChatRequest, SessionState, StreamEvent, TaiyiAgent
from taiyiagent.agent import SERVICE_CONFIG_NEGATIVE_CACHE_SECONDS
from taiyiagent.hooks import READONLY_TOOLS, PermissionDecision, PermissionPolicy
from taiyiagent.models import ToolCall
from taiyiagent.plugins import PluginManager, RequestUserActionPlugin, ToolExecutionContext
from taiyiagent.plugins.manager import _visible
from taiyiagent.transport import ServiceConfig
from taiyiagent.worker import DigitalWorker, WorkerAuth, WorkerIdentity

NAME = "request_user_action"


def context(task_id: str | None = None) -> ToolExecutionContext:
    return ToolExecutionContext(session_id="s", task_id=task_id)


def arguments(**overrides: Any) -> dict[str, Any]:
    return {"title": "登录示例平台", "reason": "需要你本人扫码", **overrides}


class Gate:
    def __init__(self, supported: bool = True, error: Exception | None = None) -> None:
        self.supported = supported
        self.error = error
        self.calls = 0

    async def __call__(self) -> bool:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.supported


async def execute(arguments_: dict[str, Any], gate: Gate, task_id: str | None = None) -> Any:
    manager = PluginManager()
    RequestUserActionPlugin.register(manager, gate)
    return await manager.execute(context(task_id), ToolCall(name=NAME, arguments=arguments_))


def test_registration_requires_the_suspend_gate() -> None:
    with pytest.raises(ValueError, match="support_suspend supplier"):
        RequestUserActionPlugin.register(PluginManager(), None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_valid_arguments_suspend_with_attention_and_deadline() -> None:
    gate = Gate()
    before = datetime.now(UTC)
    result = await execute(arguments(url="https://sso.example.com/login", timeout_seconds=90), gate)
    after = datetime.now(UTC)

    assert result.is_suspend
    assert result.suspend is not None
    assert result.suspend.result == {
        "attention": {"kind": "login", "url": "https://sso.example.com/login"}
    }
    assert result.suspend.response == "登录示例平台\n需要你本人扫码"
    deadline = datetime.fromisoformat(result.suspend.deadline.replace("Z", "+00:00"))
    # The deadline is truncated to milliseconds, hence the one-second tolerance.
    assert before + timedelta(seconds=89) <= deadline <= after + timedelta(seconds=90)
    assert result.suspend.deadline.endswith("Z")
    assert "result_token" not in result.suspend.result
    assert gate.calls == 1


@pytest.mark.asyncio
async def test_optional_url_is_omitted_and_the_default_timeout_is_thirty_minutes() -> None:
    result = await execute({"title": "T", "reason": "R", "url": "  "}, Gate())
    assert result.suspend is not None
    assert result.suspend.result == {"attention": {"kind": "login"}}
    deadline = datetime.fromisoformat(result.suspend.deadline.replace("Z", "+00:00"))
    assert timedelta(seconds=1795) < deadline - datetime.now(UTC) <= timedelta(seconds=1800)


@pytest.mark.asyncio
async def test_task_id_is_an_optional_audit_correlation() -> None:
    linked = await execute(arguments(), Gate(), task_id="task-1")
    blank = await execute(arguments(), Gate(), task_id="   ")
    assert linked.suspend is not None and blank.suspend is not None
    assert linked.suspend.result["correlation_id"] == "task-1"
    assert "correlation_id" not in blank.suspend.result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"title": "  "}, "title不能为空"),
        ({"title": None}, "title不能为空"),
        ({"title": "长" * 41}, "title 不能超过 40 字"),
        ({"reason": ""}, "reason不能为空"),
        ({"url": "ftp://example.com/login"}, "url 必须是完整的 http 或 https 地址"),
        ({"url": "example.com/login"}, "url 必须是完整的 http 或 https 地址"),
        ({"url": "https:///login"}, "url 必须是完整的 http 或 https 地址"),
        ({"timeout_seconds": 0}, "timeout_seconds 须为 1 到 86400 之间的秒数"),
        ({"timeout_seconds": 86401}, "timeout_seconds 须为 1 到 86400 之间的秒数"),
        ({"timeout_seconds": "60"}, "timeout_seconds 须为 1 到 86400 之间的秒数"),
        ({"timeout_seconds": True}, "timeout_seconds 须为 1 到 86400 之间的秒数"),
    ],
)
async def test_invalid_arguments_are_returned_to_the_model_before_the_gate(
    overrides: dict[str, Any], message: str
) -> None:
    gate = Gate()
    result = await execute(arguments(**overrides), gate)
    assert not result.success
    assert result.error == message
    assert not result.is_suspend
    assert gate.calls == 0


@pytest.mark.asyncio
async def test_fractional_timeout_is_floored_and_numeric_text_is_coerced() -> None:
    gate = Gate()
    result = await execute({"title": 12, "reason": True, "timeout_seconds": 30.9}, gate)
    assert result.is_suspend
    assert result.suspend is not None
    assert result.suspend.response == "12\ntrue"
    deadline = datetime.fromisoformat(result.suspend.deadline.replace("Z", "+00:00"))
    assert timedelta(seconds=29) < deadline - datetime.now(UTC) <= timedelta(seconds=30)


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", [Gate(supported=False), Gate(error=RuntimeError("config down"))])
async def test_unsupported_or_unresolvable_suspend_degrades_instead_of_freezing(gate: Gate) -> None:
    result = await execute(arguments(), gate)
    assert not result.success
    assert not result.is_suspend
    assert result.error == (
        "当前服务未开启挂起等待功能，无法等待用户完成操作。"
        "请改为告知用户需要其本人完成登录或授权，待用户回复已完成后再继续。"
    )


def test_tool_is_a_confirming_write_operation() -> None:
    assert PermissionPolicy.is_mutating(NAME)
    assert NAME not in READONLY_TOOLS
    assert (
        PermissionPolicy.CONFIRM.decide(ToolCall(name=NAME, arguments={})) == PermissionDecision.ASK
    )
    assert (
        PermissionPolicy.READONLY.decide(ToolCall(name=NAME, arguments={}))
        is PermissionDecision.DENY
    )


def test_service_config_reads_suspend_and_sso_login_url() -> None:
    assert not ServiceConfig({}).support_suspend()
    assert not ServiceConfig({"feature_flags": {"support_suspend": "true"}}).support_suspend()
    assert not ServiceConfig({"feature_flags": ["true"]}).support_suspend()
    assert ServiceConfig({"feature_flags": {"support_suspend": True}}).support_suspend()
    assert ServiceConfig({}).sso_login_url() is None
    assert ServiceConfig({"xeai_sso_login_url": "  "}).sso_login_url() is None
    assert ServiceConfig({"xeai_sso_login_url": " /xeai/login "}).sso_login_url() == "/xeai/login"
    assert ServiceConfig({"xeai_sso_login_url": 7}).sso_login_url() is None


@pytest.mark.asyncio
async def test_tool_definition_and_visibility() -> None:
    manager = PluginManager()
    RequestUserActionPlugin.register(manager, Gate())
    try:
        definition = manager.get_definition(NAME)
        assert definition is not None
        assert definition.input_schema["required"] == ["title", "reason"]
        assert definition.input_schema["additionalProperties"] is False
        assert set(definition.input_schema["properties"]) == {
            "title",
            "reason",
            "url",
            "timeout_seconds",
        }
        assert "ask_user" in definition.description and "「已完成，继续」" in definition.description
        for mode in ("ask", "plan"):
            assert not _visible(definition, None, mode, None, PermissionPolicy.CONFIRM)
        assert _visible(definition, None, None, None, PermissionPolicy.CONFIRM)
    finally:
        await manager.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_agent_opt_in_gates_on_the_cached_service_config() -> None:
    respx.get("https://example.test/api/v1/config").mock(
        return_value=httpx.Response(
            200, json={"feature_flags": {"support_suspend": True}, "xeai_sso_login_url": "/sso"}
        )
    )
    agent = TaiyiAgent(
        base_url="https://example.test", api_key="k", enable_request_user_action=True
    )
    plain = TaiyiAgent(base_url="https://example.test", api_key="k")
    try:
        assert agent.plugins.get_definition(NAME) is not None
        assert plain.plugins.get_definition(NAME) is None
        assert await agent.support_suspend() is True
    finally:
        await agent.aclose()
        await plain.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_unavailable_config_reads_as_unsupported_with_a_negative_cache() -> None:
    route = respx.get("https://example.test/api/v1/config").mock(
        side_effect=httpx.ConnectError("down")
    )
    agent = TaiyiAgent(base_url="https://example.test", api_key="k")
    try:
        assert await agent.support_suspend() is False
        assert await agent.support_suspend() is False
        assert route.call_count == 1
        agent._service_config_failure = (
            agent._service_config_failure[0] - SERVICE_CONFIG_NEGATIVE_CACHE_SECONDS - 1,
            agent._service_config_failure[1],
        )
        assert await agent.support_suspend() is False
        assert route.call_count == 2
    finally:
        await agent.aclose()


@pytest.mark.asyncio
async def test_worker_opt_in_registers_the_tool_on_its_flow_agents(tmp_path: Path) -> None:
    worker = DigitalWorker(
        base_url="https://example.test",
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path,
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=lambda *args: None,
        enable_request_user_action=True,
    )
    plain = DigitalWorker(
        base_url="https://example.test",
        auth=WorkerAuth.api_key("secret"),
        workspace=tmp_path,
        identity=WorkerIdentity("worker-1", "Worker"),
        identity_validator=lambda *args: None,
    )
    try:
        assert worker._new_agent("flow-a").plugins.get_definition(NAME) is not None
        assert plain._new_agent("flow-a").plugins.get_definition(NAME) is None
    finally:
        await worker.aclose()
        await plain.aclose()


def platform(monkeypatch: pytest.MonkeyPatch, agent: TaiyiAgent, frozen: bool) -> None:
    async def run(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        yield StreamEvent(
            event="client_tool",
            data={
                "function": {
                    "id": "call-1",
                    "name": NAME,
                    "arguments": {"title": "登录示例平台", "reason": "需要你本人扫码"},
                },
                "context": {"session_id": "session-1", "run_id": "run-1"},
            },
        )
        if frozen:
            yield _waiting_checkpoint()
        yield StreamEvent(event="close", data={"run_finished": True})

    async def open_stream(request: ChatRequest) -> AsyncIterator[StreamEvent]:
        return run(request)

    monkeypatch.setattr(agent, "_open_stream", open_stream)


def _waiting_checkpoint() -> StreamEvent:
    return StreamEvent(
        event="message",
        data={
            "name": "agent_loop_checkpoint_created",
            "run_id": "run-1",
            "checkpoint_id": "checkpoint-1",
            "checkpoint_status": "waiting",
            "pause_reason": "tool_suspend",
            "requires_user_resume": False,
        },
    )


def suspending_agent(tmp_path: Path) -> TaiyiAgent:
    return TaiyiAgent(
        base_url="https://example.test",
        flow_id="flow-1",
        api_key="secret",
        stream_protocol="sse",
        identity_path=tmp_path / "client-id",
        enable_builtin_tools=False,
        enable_request_user_action=True,
        permission_policy="auto",
    )


@pytest.mark.asyncio
@respx.mock
async def test_tool_call_through_a_session_reports_the_suspension(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = respx.get("https://example.test/api/v1/config").mock(
        return_value=httpx.Response(200, json={"feature_flags": {"support_suspend": True}})
    )
    route = respx.post("https://example.test/api/v1/agents/client/call/result").mock(
        return_value=httpx.Response(
            200,
            json={
                "suspend": {
                    "correlation_id": "corr-1",
                    "deadline": "2026-12-12T10:00:00+08:00",
                    "notify": False,
                }
            },
        )
    )
    agent = suspending_agent(tmp_path)
    platform(monkeypatch, agent, True)
    try:
        session = agent.session("session-1")
        received = [item async for item in session.chat("hello")]

        assert received[0].event == "client_tool"
        assert session.state is SessionState.SUSPENDED
        assert config.call_count == 1
        assert route.call_count == 1
        payload = json.loads(route.calls[0].request.content)
        assert payload["call_id"] == "call-1"
        assert payload["suspend"]["result"] == {
            "attention": {"kind": "login"},
            # A session tool call has no platform task; the call id is the audit link
            # (Java AgentSessionImpl passes taskId(call.getId()) the same way).
            "correlation_id": "call-1",
        }
        assert payload["suspend"]["response"] == "登录示例平台\n需要你本人扫码"
        assert "success" not in payload
    finally:
        await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_unsupported_platform_reports_the_degradation_to_the_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    respx.get("https://example.test/api/v1/config").mock(
        return_value=httpx.Response(200, json={"feature_flags": {"support_suspend": False}})
    )
    route = respx.post("https://example.test/api/v1/agents/client/call/result").mock(
        return_value=httpx.Response(200, json={})
    )
    agent = suspending_agent(tmp_path)
    platform(monkeypatch, agent, False)
    try:
        session = agent.session("session-1")
        _ = [item async for item in session.chat("hello")]

        assert session.state is SessionState.DONE
        assert route.call_count == 1
        payload = json.loads(route.calls[0].request.content)
        assert payload["success"] is False
        assert payload["error_message"] == (
            "当前服务未开启挂起等待功能，无法等待用户完成操作。请改为告知用户需要其本人完成登录或授权，"
            "待用户回复已完成后再继续。"
        )
    finally:
        await agent.aclose()
