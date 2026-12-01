"""Phase 17.6 (Q16=A): external-system backfill client + credential supplier."""

import json

import httpx
import pytest
import respx

from taiyiagent import (
    ApiError,
    ConfigurationError,
    ExternalToolResultClient,
    SuspendedToolResultItem,
    TaiyiAgent,
)

BASE = "https://gateway.test/taiyi/backend"
SUBMIT_URL = f"{BASE}/api/v1/external/agent-loop/tool-results"
RESULT_TOKEN_HEADER = "X-Taiyi-Result-Token"


def submit_response(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "checkpoint_id": "checkpoint-1",
        "run_id": "run-1",
        "session_id": "session-1",
        "status": "ready",
        "changed": True,
        "ready": True,
        "waiting_call_ids": [],
        "uncertain_call_ids": [],
    }
    body.update(overrides)
    return body


def items() -> list[SuspendedToolResultItem]:
    return [SuspendedToolResultItem(correlation_id="corr-1", success=True, result={"ok": True})]


def make_client(credential: str = "gateway-jwt") -> ExternalToolResultClient:
    return ExternalToolResultClient(BASE, lambda: credential)


@pytest.mark.asyncio
@respx.mock
async def test_submit_with_result_token_sends_header_and_bearer() -> None:
    route = respx.post(SUBMIT_URL).mock(return_value=httpx.Response(200, json=submit_response()))
    client = make_client()
    try:
        result = await client.submit_with_result_token(
            items(),
            submission_id="submit-1",
            result_token="one-shot-token",
            correlation_id="corr-1",
        )
        assert result.ready
        request = route.calls.last.request
        assert request.headers[RESULT_TOKEN_HEADER] == "one-shot-token"
        assert request.headers["Authorization"] == "Bearer gateway-jwt"
        payload = json.loads(request.read())
        assert payload["submission_id"] == "submit-1"
        assert payload["correlation_id"] == "corr-1"
        assert payload["tool_results"] == [
            {"correlation_id": "corr-1", "success": True, "result": {"ok": True}}
        ]
        assert "run_id" not in payload
    finally:
        await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_submit_as_service_account_omits_token_header() -> None:
    route = respx.post(SUBMIT_URL).mock(return_value=httpx.Response(200, json=submit_response()))
    client = make_client("service-account-bearer")
    try:
        result = await client.submit_as_service_account(
            [SuspendedToolResultItem(call_id="call-1", run_id="run-1", error="审批超时")],
            submission_id="submit-2",
            run_id="run-1",
        )
        assert result.ready
        request = route.calls.last.request
        assert RESULT_TOKEN_HEADER not in request.headers
        assert request.headers["Authorization"] == "Bearer service-account-bearer"
        payload = json.loads(request.read())
        assert payload["run_id"] == "run-1"
        assert payload["tool_results"] == [
            {"call_id": "call-1", "run_id": "run-1", "error": "审批超时"}
        ]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_missing_credential_fails_fast_without_network() -> None:
    anonymous = ExternalToolResultClient(BASE, None)
    blank = ExternalToolResultClient(BASE, lambda: "   ")
    with pytest.raises(ConfigurationError, match="Gateway JWT"):
        await anonymous.submit_with_result_token(items(), submission_id="s", result_token="t")
    with pytest.raises(ConfigurationError, match="Service-account"):
        await blank.submit_as_service_account(items(), submission_id="s")
    await anonymous.aclose()
    await blank.aclose()


@pytest.mark.asyncio
async def test_submit_validates_request_before_network() -> None:
    client = make_client()
    try:
        with pytest.raises(ConfigurationError, match="result_token"):
            await client.submit_with_result_token(items(), submission_id="s", result_token=" ")
        with pytest.raises(ConfigurationError, match="submission_id"):
            await client.submit_with_result_token(items(), submission_id=" ", result_token="t")
        with pytest.raises(ConfigurationError, match="64"):
            await client.submit_as_service_account(items(), submission_id="x" * 65)
        with pytest.raises(ConfigurationError, match="empty"):
            await client.submit_as_service_account([], submission_id="s")
        with pytest.raises(ConfigurationError, match="exactly one"):
            await client.submit_as_service_account(
                [SuspendedToolResultItem(success=True)], submission_id="s"
            )
        with pytest.raises(ConfigurationError, match="exactly one"):
            await client.submit_as_service_account(
                [SuspendedToolResultItem(call_id="c", correlation_id="x", success=True)],
                submission_id="s",
            )
        with pytest.raises(ConfigurationError, match="error is required"):
            await client.submit_as_service_account(
                [SuspendedToolResultItem(call_id="c", success=False)], submission_id="s"
            )
    finally:
        await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_wrong_token_surfaces_structured_code_without_leaking_token() -> None:
    respx.post(SUBMIT_URL).mock(
        return_value=httpx.Response(
            401, json={"detail": {"code": "result_token_invalid", "message": "结果令牌无效"}}
        )
    )
    client = make_client()
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.submit_with_result_token(
                items(), submission_id="s", result_token="secret-token-value"
            )
        assert excinfo.value.status_code == 401
        assert excinfo.value.detail_code == "result_token_invalid"
        assert "secret-token-value" not in str(excinfo.value)
        assert "gateway-jwt" not in str(excinfo.value)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_same_submission_different_content_conflict() -> None:
    respx.post(SUBMIT_URL).mock(
        return_value=httpx.Response(
            409,
            json={"detail": {"code": "agent_loop_submit_rejected", "message": "同标识不同内容"}},
        )
    )
    client = make_client()
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.submit_as_service_account(items(), submission_id="submit-1")
        assert excinfo.value.status_code == 409
        assert excinfo.value.detail_code == "agent_loop_submit_rejected"
    finally:
        await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_credential_supplier_consulted_per_call() -> None:
    route = respx.post(SUBMIT_URL).mock(return_value=httpx.Response(200, json=submit_response()))
    # The supplier is consulted per request (RestClient.headers); the lazy
    # construction guard may consult it once more, so use a mutable snapshot.
    current = {"token": "jwt-1"}
    client = ExternalToolResultClient(BASE, lambda: current["token"])
    try:
        await client.submit_as_service_account(items(), submission_id="s1")
        current["token"] = "jwt-2"
        await client.submit_as_service_account(items(), submission_id="s2")
        assert route.calls[0].request.headers["Authorization"] == "Bearer jwt-1"
        assert route.calls[1].request.headers["Authorization"] == "Bearer jwt-2"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_repr_never_exposes_credentials() -> None:
    client = make_client("super-secret-jwt")
    assert "super-secret-jwt" not in repr(client)
    await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_agent_facade_uses_dedicated_external_credential(tmp_path) -> None:
    route = respx.post(SUBMIT_URL).mock(return_value=httpx.Response(200, json=submit_response()))
    agent = TaiyiAgent(
        base_url=BASE,
        flow_id="flow-1",
        api_key="sso-token",
        external_credential=lambda: "gateway-jwt",
        workspace=tmp_path,
        enable_builtin_tools=False,
    )
    try:
        await agent.external_tool_results.submit_with_result_token(
            items(), submission_id="s", result_token="t"
        )
        assert route.calls.last.request.headers["Authorization"] == "Bearer gateway-jwt"
    finally:
        await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_agent_facade_external_base_url_override(tmp_path) -> None:
    """外部通道走不同网关路由时，external_base_url 覆盖 agent 自身 base_url。"""
    agent_base = "https://gateway.test/taiyi/composer"
    route = respx.post(SUBMIT_URL).mock(return_value=httpx.Response(200, json=submit_response()))
    agent = TaiyiAgent(
        base_url=agent_base,
        flow_id="flow-1",
        api_key="sso-token",
        external_base_url=BASE,
        external_credential=lambda: "gateway-jwt",
        workspace=tmp_path,
        enable_builtin_tools=False,
    )
    try:
        result = await agent.external_tool_results.submit_with_result_token(
            items(), submission_id="s", result_token="t"
        )
        assert result.ready
        assert route.calls.last.request.headers["Authorization"] == "Bearer gateway-jwt"
    finally:
        await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_agent_facade_defaults_to_agent_credential(tmp_path) -> None:
    route = respx.post(SUBMIT_URL).mock(return_value=httpx.Response(200, json=submit_response()))
    agent = TaiyiAgent(
        base_url=BASE,
        flow_id="flow-1",
        api_key="agent-token",
        workspace=tmp_path,
        enable_builtin_tools=False,
    )
    try:
        await agent.external_tool_results.submit_as_service_account(items(), submission_id="s")
        assert route.calls.last.request.headers["Authorization"] == "Bearer agent-token"
    finally:
        await agent.aclose()
