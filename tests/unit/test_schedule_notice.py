"""Phase 25.7: notice / voice_broadcast schedules (Java 17b8921 ScheduleTools S-14)
and the ScheduleRoute source principal."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from taiyiagent.models import ToolCall
from taiyiagent.plugins.runtime import ScheduleRoute, ScheduleTools

from .test_schedule_tools import SCHEDULES, call, context, create_call, rest_client, route

NOTICE: dict[str, Any] = {
    "text": "  日报已生成  ",
    "target_principal_id": " principal-b ",
    "title": "日报",
    "channel": "desktop_ws",
    "intent": "report",
    "ttl_seconds": 3600,
    "deliver_when_offline": False,
    "dedup_key": "daily-report",
    "unexpected_key": "dropped",
}


def notice_call(**extra: Any) -> ToolCall:
    arguments: dict[str, Any] = {
        "name": "daily-notice",
        "schedule_type": "cron",
        "cron_expr": "0 9 * * *",
        "action_kind": "notice",
        "notice_payload": dict(NOTICE),
    }
    arguments.update(extra)
    return call("schedule_create", **arguments)


@pytest.mark.asyncio
@respx.mock
async def test_create_notice_normalizes_the_payload_and_fills_the_prompt(tmp_path: Path) -> None:
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.create(context(tmp_path), notice_call())
    assert result.success
    payload = json.loads(create.calls[0].request.content)
    assert payload["action_kind"] == "notice"
    assert payload["notice_payload"] == {
        "text": "日报已生成",
        "target_principal_id": "principal-b",
        "title": "日报",
        "channel": "desktop_ws",
        "intent": "report",
        "ttl_seconds": 3600,
        "deliver_when_offline": False,
        "dedup_key": "daily-report",
    }
    # The backend requires a non-blank prompt even for a notice task.
    assert payload["prompt"] == "日报已生成"


@pytest.mark.asyncio
@respx.mock
async def test_create_notice_keeps_an_explicit_prompt_and_accepts_voice_broadcast(
    tmp_path: Path,
) -> None:
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.create(
        context(tmp_path), notice_call(action_kind="voice_broadcast", prompt="p")
    )
    assert result.success
    payload = json.loads(create.calls[0].request.content)
    assert payload["action_kind"] == "voice_broadcast"
    assert payload["prompt"] == "p"


@pytest.mark.asyncio
@respx.mock
async def test_agent_prompt_schedule_drops_notice_payload_and_action_kind(tmp_path: Path) -> None:
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.create(
        context(tmp_path),
        create_call(notice_payload={"text": "ignored"}, action_kind="agent_prompt"),
    )
    assert result.success
    payload = json.loads(create.calls[0].request.content)
    assert "notice_payload" not in payload
    assert payload["action_kind"] == "agent_prompt"  # the backend default, sent as given


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("notice_payload", "message"),
    [
        (None, "notice_payload object is required"),
        ("text", "notice_payload object is required"),
        ({}, "notice_payload.text is required"),
        ({"text": "ok", "channel": "sms"}, "notice_payload.channel must be"),
        ({"text": "ok", "intent": "urgent"}, "notice_payload.intent must be"),
        ({"text": "ok", "ttl_seconds": 0}, "ttl_seconds must be between 1 and 31536000"),
        ({"text": "ok", "ttl_seconds": True}, "ttl_seconds must be between 1 and 31536000"),
        ({"text": "ok", "ttl_seconds": 31536001}, "ttl_seconds must be between 1 and 31536000"),
        ({"text": "ok", "deliver_when_offline": "yes"}, "deliver_when_offline must be a boolean"),
        ({"text": "ok", "title": " "}, "notice_payload.title must be a non-empty string"),
    ],
)
async def test_create_rejects_invalid_notice_payloads(
    tmp_path: Path, notice_payload: object, message: str
) -> None:
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.create(context(tmp_path), notice_call(notice_payload=notice_payload))
    assert not result.success
    assert message in str(result.error)
    assert not create.called


@pytest.mark.asyncio
@respx.mock
async def test_create_rejects_an_unknown_action_kind(tmp_path: Path) -> None:
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.create(context(tmp_path), create_call(action_kind="sms"))
    assert not result.success
    assert "action_kind must be agent_prompt, notice, or voice_broadcast" in str(result.error)
    assert not create.called


def saved_task(**overrides: Any) -> dict[str, Any]:
    task: dict[str, Any] = {
        "id": "s1",
        "prompt": "saved prompt",
        "action_kind": "agent_prompt",
        "notice_payload": None,
    }
    task.update(overrides)
    return task


@pytest.mark.asyncio
@respx.mock
async def test_update_to_notice_uses_the_argument_payload(tmp_path: Path) -> None:
    get = respx.get(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json=saved_task()))
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.update(
        context(tmp_path),
        call(
            "schedule_update", schedule_id="s1", action_kind="notice", notice_payload={"text": "go"}
        ),
    )
    assert result.success
    payload = json.loads(patch.calls[0].request.content)
    assert payload["action_kind"] == "notice"
    assert payload["notice_payload"] == {"text": "go"}
    assert "prompt" not in payload  # the saved prompt stays
    assert not get.called  # both fields supplied: the saved task is not read


@pytest.mark.asyncio
@respx.mock
async def test_update_notice_text_reuses_the_saved_action_and_payload(tmp_path: Path) -> None:
    """Only notice_payload changes: the saved notice task keeps its action_kind."""
    respx.get(SCHEDULES + "/s1").mock(
        return_value=httpx.Response(
            200, json=saved_task(action_kind="notice", notice_payload={"text": "old", "title": "T"})
        )
    )
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.update(
        context(tmp_path),
        call("schedule_update", schedule_id="s1", notice_payload={"text": "new "}),
    )
    assert result.success
    payload = json.loads(patch.calls[0].request.content)
    assert payload == {
        "notice_payload": {"text": "new"},
        "action_kind": "notice",
        "flow_id": "business-flow",
        "client_type": "cli",
        "client_id": "client-1",
        "device_id": "device-1",
    }


@pytest.mark.asyncio
@respx.mock
async def test_update_action_kind_without_payload_renormalizes_the_saved_notice(
    tmp_path: Path,
) -> None:
    saved = {
        "action_kind": "notice",
        "notice_payload": {"text": "saved notice", "channel": "inbox", "rogue": 1},
    }
    respx.get(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json=saved_task(**saved)))
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.update(
        context(tmp_path), call("schedule_update", schedule_id="s1", action_kind="voice_broadcast")
    )
    assert result.success
    payload = json.loads(patch.calls[0].request.content)
    assert payload["action_kind"] == "voice_broadcast"
    assert payload["notice_payload"] == {"text": "saved notice", "channel": "inbox"}


@pytest.mark.asyncio
@respx.mock
async def test_update_to_notice_without_any_payload_fails(tmp_path: Path) -> None:
    get = respx.get(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json=saved_task()))
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.update(
        context(tmp_path), call("schedule_update", schedule_id="s1", action_kind="notice")
    )
    assert not result.success
    assert "notice_payload object is required" in str(result.error)
    assert not patch.called
    assert get.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_update_switching_back_to_agent_prompt_clears_the_notice(tmp_path: Path) -> None:
    saved = {"action_kind": "notice", "notice_payload": {"text": "saved notice"}}
    respx.get(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json=saved_task(**saved)))
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.update(
        context(tmp_path), call("schedule_update", schedule_id="s1", action_kind="agent_prompt")
    )
    assert result.success
    payload = json.loads(patch.calls[0].request.content)
    assert payload["notice_payload"] is None
    assert payload["action_kind"] == "agent_prompt"
    # The notice text was filling the prompt column: restore the saved prompt.
    assert payload["prompt"] == "saved prompt"


@pytest.mark.asyncio
@respx.mock
async def test_update_to_agent_prompt_with_an_explicit_prompt_keeps_it(tmp_path: Path) -> None:
    respx.get(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json=saved_task()))
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.update(
        context(tmp_path),
        call("schedule_update", schedule_id="s1", action_kind="agent_prompt", prompt="new prompt"),
    )
    assert result.success
    assert json.loads(patch.calls[0].request.content)["prompt"] == "new prompt"


@pytest.mark.asyncio
@respx.mock
async def test_update_to_agent_prompt_rejects_a_notice_payload(tmp_path: Path) -> None:
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.update(
        context(tmp_path),
        call(
            "schedule_update",
            schedule_id="s1",
            action_kind="agent_prompt",
            notice_payload={"text": "x"},
        ),
    )
    assert not result.success
    assert "notice_payload is only valid for notice/voice_broadcast schedules" in str(result.error)
    assert not patch.called


@pytest.mark.asyncio
@respx.mock
async def test_update_to_agent_prompt_without_any_prompt_fails(tmp_path: Path) -> None:
    respx.get(SCHEDULES + "/s1").mock(
        return_value=httpx.Response(
            200, json=saved_task(prompt="  ", action_kind="notice", notice_payload={"text": "n"})
        )
    )
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    tools = ScheduleTools(rest_client(), route())
    result = await tools.update(
        context(tmp_path), call("schedule_update", schedule_id="s1", action_kind="agent_prompt")
    )
    assert not result.success
    assert "prompt is required when switching a schedule to agent_prompt" in str(result.error)
    assert not patch.called


@pytest.mark.asyncio
@respx.mock
async def test_route_principal_id_is_stamped_and_cannot_be_forged(tmp_path: Path) -> None:
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    principal_route = ScheduleRoute("cli", "client-1", "device-1", "  principal-source  ")
    assert ScheduleRoute("cli", "client-1", "device-1", "  ").principal_id is None
    tools = ScheduleTools(rest_client(), principal_route)
    await tools.create(
        context(tmp_path),
        create_call(action_kind="notice", notice_payload={"text": "hi"}, principal_id="forged"),
    )
    payload = json.loads(create.calls[0].request.content)
    assert payload["principal_id"] == "principal-source"
    # Without a configured principal the LLM-supplied value never reaches the backend.
    plain = ScheduleTools(rest_client(), route())
    await plain.create(context(tmp_path), create_call(principal_id="forged"))
    assert "principal_id" not in json.loads(create.calls[1].request.content)
