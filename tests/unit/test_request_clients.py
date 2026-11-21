from __future__ import annotations

import json

import httpx
import pytest
import respx

from taiyiagent.transport import ModelsClient, RestClient, SessionGroupClient

BASE = "https://example.test"


@pytest.mark.asyncio
@respx.mock
async def test_models_client_lists_flow_models() -> None:
    route = respx.get(BASE + "/api/v1/agents/flows/flow/models").mock(
        return_value=httpx.Response(200, json=[{"key": "model-a"}])
    )
    client = ModelsClient(RestClient(BASE, "secret"))
    try:
        assert await client.list("flow") == [{"key": "model-a"}]
        await client.list("flow", client_type="device")
    finally:
        await client._rest.aclose()
    assert "client_type" not in route.calls[0].request.url.params
    assert route.calls[1].request.url.params["client_type"] == "device"


@pytest.mark.asyncio
@respx.mock
async def test_session_group_client_routes() -> None:
    list_route = respx.get(BASE + "/api/v1/agents/session-groups").mock(
        return_value=httpx.Response(200, json=[])
    )
    create_route = respx.post(BASE + "/api/v1/agents/session-groups").mock(
        return_value=httpx.Response(200, json={"id": "group-1"})
    )
    get_route = respx.get(BASE + "/api/v1/agents/session-groups/group-1").mock(
        return_value=httpx.Response(200, json={"id": "group-1"})
    )
    update_route = respx.post(BASE + "/api/v1/agents/session-groups/group-1/update").mock(
        return_value=httpx.Response(200, json={})
    )
    delete_route = respx.delete(BASE + "/api/v1/agents/session-groups/group-1").mock(
        return_value=httpx.Response(200, json={})
    )
    move_route = respx.post(BASE + "/api/v1/agents/session-groups/sessions").mock(
        return_value=httpx.Response(200, json={})
    )
    client = SessionGroupClient(RestClient(BASE, "secret"))
    try:
        await client.list("flow")
        await client.list("flow", client_id="client", keyword="kw", order_by="updated_at")
        await client.create({"flow_id": "flow", "name": "group"})
        await client.get("group-1")
        await client.update("group-1", {"name": "renamed"})
        await client.delete("group-1")
        await client.move_sessions(["s-1", "s-2"], "group-1")
        await client.move_sessions(["s-1"], None)
    finally:
        await client._rest.aclose()

    assert dict(list_route.calls[0].request.url.params) == {
        "flow_id": "flow",
        "limit": "100",
        "offset": "0",
    }
    assert dict(list_route.calls[1].request.url.params) == {
        "flow_id": "flow",
        "client_id": "client",
        "keyword": "kw",
        "order_by": "updated_at",
        "limit": "100",
        "offset": "0",
    }
    assert json.loads(create_route.calls[0].request.content) == {
        "flow_id": "flow",
        "name": "group",
    }
    assert get_route.called
    assert json.loads(update_route.calls[0].request.content) == {"name": "renamed"}
    assert delete_route.called
    assert json.loads(move_route.calls[0].request.content) == {
        "session_ids": ["s-1", "s-2"],
        "group_id": "group-1",
    }
    assert json.loads(move_route.calls[1].request.content) == {
        "session_ids": ["s-1"],
        "group_id": None,
    }
