from __future__ import annotations

from pathlib import Path

import httpx
import pytest
import respx

from taiyiagent import ApiError, NotificationClient, TaiyiAgent
from taiyiagent.transport import RestClient

BASE = "https://example.test"
RECENT_PATH = f"{BASE}/api/v1/agents/client/notifications/recent"


def delivery_node() -> dict[str, object]:
    return {
        "notification_id": "n-1",
        "delivery_id": "d-1",
        "sender_principal_id": "agent-1",
        "target_principal_id": "user-1",
        "intent": "notice",
        "channel_hint": "desktop_ws",
        "category": "approval",
        "level": "info",
        "title": "审批提醒",
        "created_at": "2026-11-21T10:00:00+00:00",
        "content": {"text": "请审批"},
        "payload": {"task_id": "task-1"},
        "delivery": {
            "status": "delivered",
            "attempt_count": 2,
            "ack_at": None,
            "read_at": None,
        },
    }


@respx.mock
async def test_recent_parses_delivery_payloads_with_limit_contract() -> None:
    route = respx.get(RECENT_PATH).mock(
        return_value=httpx.Response(200, json={"notifications": [delivery_node()]})
    )
    client = NotificationClient(RestClient(BASE, api_key="key"))

    deliveries = await client.recent(20)

    assert route.calls[0].request.url.params["limit"] == "20"
    assert len(deliveries) == 1
    delivery = deliveries[0]
    assert delivery.notification_id == "n-1"
    assert delivery.delivery_id == "d-1"
    assert delivery.sender_principal_id == "agent-1"
    assert delivery.target_principal_id == "user-1"
    assert delivery.intent == "notice"
    assert delivery.channel_hint == "desktop_ws"
    assert delivery.category == "approval"
    assert delivery.level == "info"
    assert delivery.title == "审批提醒"
    assert delivery.content == {"text": "请审批"}
    assert delivery.payload == {"task_id": "task-1"}
    assert delivery.created_at == "2026-11-21T10:00:00+00:00"
    assert delivery.delivery_status == "delivered"
    assert delivery.attempt_count == 2
    assert not delivery.acknowledged
    assert not delivery.read
    assert delivery.expires_at is None
    assert delivery.raw["delivery_id"] == "d-1"

    await client.recent()
    assert route.calls[1].request.url.params["limit"] == "100"
    with pytest.raises(ValueError):
        await client.recent(0)
    with pytest.raises(ValueError):
        await client.recent(101)


@respx.mock
async def test_recent_tolerates_missing_and_invalid_items() -> None:
    respx.get(RECENT_PATH).mock(
        side_effect=[
            httpx.Response(200, json={}),
            httpx.Response(200, json={"notifications": ["bad", delivery_node()]}),
        ]
    )
    client = NotificationClient(RestClient(BASE, api_key="key"))
    assert await client.recent() == []
    deliveries = await client.recent()
    assert len(deliveries) == 1
    assert deliveries[0].delivery_id == "d-1"


@respx.mock
async def test_mark_read_posts_notification_id_and_surfaces_missing() -> None:
    route = respx.post(f"{BASE}/api/v1/agents/client/notifications/n-1/read").mock(
        return_value=httpx.Response(
            200,
            json={"notification_id": "n-1", "read_at": "2026-11-21T11:00:00+00:00"},
        )
    )
    empty = respx.post(f"{BASE}/api/v1/agents/client/notifications/n-2/read").mock(
        return_value=httpx.Response(200, json={})
    )
    missing = respx.post(f"{BASE}/api/v1/agents/client/notifications/missing/read").mock(
        return_value=httpx.Response(404, json={"detail": "客户端通知不存在或已过期"})
    )
    client = NotificationClient(RestClient(BASE, api_key="key"))

    result = await client.mark_read("n-1")

    assert route.call_count == 1
    assert route.calls[0].request.method == "POST"
    assert result.notification_id == "n-1"
    assert result.read_at == "2026-11-21T11:00:00+00:00"

    fallback = await client.mark_read("n-2")
    assert empty.call_count == 1
    assert fallback.notification_id == "n-2"
    assert fallback.read_at is None

    with pytest.raises(ApiError) as excinfo:
        await client.mark_read("missing")
    assert excinfo.value.status_code == 404
    assert excinfo.value.detail == "客户端通知不存在或已过期"
    assert missing.call_count == 1
    with pytest.raises(ValueError):
        await client.mark_read(" ")


async def test_agent_exposes_notification_client(tmp_path: Path) -> None:
    agent = TaiyiAgent(
        base_url=BASE,
        flow_id="flow-1",
        api_key="secret",
        stream_protocol="sse",
        identity_path=tmp_path / "client-id",
        enable_builtin_tools=False,
        permission_policy="auto",
    )
    assert isinstance(agent.notifications, NotificationClient)
    await agent.aclose()
