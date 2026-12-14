from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from taiyiagent import TaiyiAgent
from taiyiagent.errors import ApiError, ConfigurationError
from taiyiagent.models import StreamProtocol
from taiyiagent.transport import (
    AgentAppClient,
    AgentPluginClient,
    ClientDirectoryClient,
    IntentionClient,
    PlatformProbeClient,
    QuotaCreditClient,
    RestClient,
)

BASE = "https://example.test"


def rest() -> RestClient:
    return RestClient(BASE, "secret")


@respx.mock
async def test_intention_for_run_and_message() -> None:
    run_route = respx.get(BASE + "/api/v1/agents/flows/flow-1/runs/run-1/intention").mock(
        return_value=httpx.Response(200, json={"relation_questions": ["q"]})
    )
    message_route = respx.get(BASE + "/api/v1/agents/flows/flow-1/messages/msg-1/intention").mock(
        return_value=httpx.Response(200, json={"relation_questions": []})
    )
    client = IntentionClient(rest())
    assert (await client.for_run("flow-1", "run-1")) == {"relation_questions": ["q"]}
    assert (await client.for_message("flow-1", "msg-1")) == {"relation_questions": []}
    assert run_route.call_count == 1
    assert message_route.call_count == 1


@respx.mock
async def test_intention_404_returns_none() -> None:
    respx.get(BASE + "/api/v1/agents/flows/flow-1/runs/run-1/intention").mock(
        return_value=httpx.Response(404)
    )
    client = IntentionClient(rest())
    assert await client.for_run("flow-1", "run-1") is None


@respx.mock
async def test_intention_403_raises() -> None:
    respx.get(BASE + "/api/v1/agents/flows/flow-1/runs/run-1/intention").mock(
        return_value=httpx.Response(403, json={"detail": "forbidden"})
    )
    client = IntentionClient(rest())
    with pytest.raises(ApiError) as exc:
        await client.for_run("flow-1", "run-1")
    assert exc.value.status_code == 403


@respx.mock
async def test_client_directory() -> None:
    respx.get(BASE + "/api/v1/agents/client/online-desktops").mock(
        return_value=httpx.Response(200, json={"online": True, "connections": []})
    )
    respx.get(BASE + "/api/v1/agents/client/principals").mock(
        return_value=httpx.Response(200, json={"data": [], "total": 0})
    )
    client = ClientDirectoryClient(rest())
    assert (await client.online_desktops())["online"] is True
    assert (await client.principals())["total"] == 0


@respx.mock
async def test_quota_current_usage_and_check() -> None:
    respx.get(BASE + "/api/v1/quotas/usage/current").mock(
        return_value=httpx.Response(200, json={"quota_type": "credit"})
    )
    captured: dict[str, Any] = {}

    def check_handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"passed": True})

    respx.post(BASE + "/api/v1/quotas/check").mock(side_effect=check_handler)
    client = QuotaCreditClient(rest())
    assert (await client.current_usage())["quota_type"] == "credit"
    assert (await client.check_quota(5))["passed"] is True
    assert captured == {"required_credits": 5}


async def test_quota_check_requires_positive_credits() -> None:
    client = QuotaCreditClient(rest())
    with pytest.raises(ConfigurationError, match="required_credits must be >= 1"):
        await client.check_quota(0)


@respx.mock
async def test_credit_balance_owner_scope() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"total_balance": 10})

    respx.get(BASE + "/api/v1/credits/balance").mock(side_effect=handler)
    client = QuotaCreditClient(rest())
    await client.balance()
    await client.balance("app-1")
    assert "owner_appid" not in str(captured[0].url)
    assert "owner_appid=app-1" in str(captured[1].url)


@respx.mock
async def test_credit_check_body_defaults_and_overrides() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"pass": True})

    respx.post(BASE + "/api/v1/credits/check").mock(side_effect=handler)
    client = QuotaCreditClient(rest())
    await client.check_credits("model-a")
    await client.check_credits(
        "model-a",
        model_feature="embedding",
        estimated_input_tokens=10,
        estimated_output_tokens=20,
        owner_appid="app-1",
    )
    assert captured[0] == {"model_key": "model-a"}
    assert captured[1] == {
        "model_key": "model-a",
        "model_feature": "embedding",
        "estimated_input_tokens": 10,
        "estimated_output_tokens": 20,
        "owner_appid": "app-1",
    }


@respx.mock
async def test_probes_all_require_auth() -> None:
    captured: dict[str, httpx.Request] = {}

    def handler(name: str) -> Any:
        def inner(request: httpx.Request) -> httpx.Response:
            captured[name] = request
            return httpx.Response(200, json={"status": "ok"})

        return inner

    respx.get(BASE + "/health").mock(side_effect=handler("health"))
    respx.get(BASE + "/api/health_check").mock(side_effect=handler("health_check"))
    respx.get(BASE + "/api/v1/version").mock(side_effect=handler("version"))
    client = PlatformProbeClient(rest())
    await client.health()
    await client.health_check()
    await client.version()
    # All endpoints now require auth (gateway intercepts anonymous access)
    assert captured["health"].headers["authorization"] == "Bearer secret"
    assert captured["health_check"].headers["authorization"] == "Bearer secret"
    assert captured["version"].headers["authorization"] == "Bearer secret"


@respx.mock
async def test_agent_app_list_defaults_and_filters() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=[])

    respx.get(BASE + "/api/v1/agents/agent-apps").mock(side_effect=handler)
    client = AgentAppClient(rest())
    await client.list()
    await client.list(installed_only=True, offset=5, limit=10)
    assert "installed_only" not in str(captured[0].url)
    assert "offset=0" in str(captured[0].url)
    assert "limit=100" in str(captured[0].url)
    assert "installed_only=true" in str(captured[1].url)
    assert "offset=5" in str(captured[1].url)


@respx.mock
async def test_agent_app_get_download_icon() -> None:
    respx.get(BASE + "/api/v1/agents/agent-apps/app-1").mock(
        return_value=httpx.Response(200, json={"id": "app-1"})
    )
    respx.get(BASE + "/api/v1/agents/agent-apps/app-1/download").mock(
        return_value=httpx.Response(200, content=b"zip-bytes")
    )
    respx.get(BASE + "/api/v1/agents/agent-apps/app-1/icon").mock(
        return_value=httpx.Response(200, content=b"png-bytes")
    )
    client = AgentAppClient(rest())
    assert (await client.get("app-1"))["id"] == "app-1"
    assert await client.download("app-1") == b"zip-bytes"
    assert await client.icon("app-1") == b"png-bytes"


@respx.mock
async def test_agent_plugin_list_and_download() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=[])

    respx.get(BASE + "/api/v1/agents/plugins").mock(side_effect=handler)
    respx.get(BASE + "/api/v1/agents/plugins/plugin-1/download").mock(
        return_value=httpx.Response(200, content=b"pkg")
    )
    client = AgentPluginClient(rest())
    await client.list()
    await client.list(installed_only=False, agent_app_id="app-1", terminal_type="cli")
    assert "terminal_type" not in str(captured[0].url)
    assert "agent_app_id=app-1" in str(captured[1].url)
    assert "terminal_type=cli" in str(captured[1].url)
    assert "installed_only=false" in str(captured[1].url)
    assert await client.download("plugin-1") == b"pkg"


def test_agent_exposes_ecosystem_facades(tmp_path: Path) -> None:
    agent = TaiyiAgent(
        base_url=BASE,
        flow_id="flow-id",
        api_key="secret",
        stream_protocol=StreamProtocol.SSE,
        identity_path=tmp_path / "client-id",
    )
    assert isinstance(agent.intentions, IntentionClient)
    assert isinstance(agent.client_directory, ClientDirectoryClient)
    assert isinstance(agent.quota_credits, QuotaCreditClient)
    assert isinstance(agent.probes, PlatformProbeClient)
    assert isinstance(agent.agent_apps, AgentAppClient)
    assert isinstance(agent.agent_plugins, AgentPluginClient)
