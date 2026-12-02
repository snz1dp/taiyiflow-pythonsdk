"""Phase 20.1/20.2: ScheduleTools create/update alignment (Java a78c9c8 S-1~S-6).

Behavioral port of Java ScheduleToolsTest (25 cases) plus Electron
schedule-tool-handle.js semantics: metadata_payload convergence, reasoning/model
snapshot, read-merge-write update, trusted route injection, final-state existing
validation, timeout rounding, type rejection, working_directory fallback and
mutually-exclusive scheduling param cleanup.
"""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from taiyiagent.models import ToolCall
from taiyiagent.plugins.manager import ToolExecutionContext
from taiyiagent.plugins.runtime import ScheduleRoute, ScheduleTools
from taiyiagent.transport.rest import RestClient

BASE = "https://example.test"
SCHEDULES = BASE + "/api/v1/agents/client/schedules"


def context(tmp_path: Path, **kwargs: Any) -> ToolExecutionContext:
    values: dict[str, Any] = {
        "session_id": "session-1",
        "flow_id": "business-flow",
        "run_id": "run-1",
        "workspace": tmp_path,
    }
    values.update(kwargs)
    return ToolExecutionContext(**values)


def call(tool_name: str, **arguments: Any) -> ToolCall:
    return ToolCall(id="call-1", name=tool_name, arguments=arguments)


def rest_client() -> RestClient:
    return RestClient(BASE, "secret")


def route() -> ScheduleRoute:
    return ScheduleRoute("cli", "client-1", "device-1")


def create_call(**extra: Any) -> ToolCall:
    arguments: dict[str, Any] = {
        "name": "nightly",
        "schedule_type": "cron",
        "cron_expr": "0 0 * * *",
        "prompt": "run",
    }
    arguments.update(extra)
    return call("schedule_create", **arguments)


@pytest.mark.asyncio
@respx.mock
async def test_create_converges_options_into_metadata_payload(tmp_path: Path) -> None:
    """S-1: extension options never reach the top level; empty values clear."""
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        result = await tools.create(
            context(tmp_path),
            create_call(
                session_mode="new_once",
                timeout_seconds=120,
                mcp_server_ids=["mcp-a"],
                skill_names=["skill-a"],
            ),
        )
        empty = await tools.create(
            context(tmp_path),
            create_call(session_mode="", timeout_seconds=None, mcp_server_ids=[], skill_names=[]),
        )
    finally:
        await rest.aclose()
    assert result.success and empty.success
    payload = json.loads(create.calls[0].request.content)
    for key in ("session_mode", "timeout_seconds", "mcp_server_ids", "skill_names"):
        assert key not in payload
    assert payload["metadata_payload"]["session_mode"] == "new_once"
    assert payload["metadata_payload"]["timeout_seconds"] == 120
    assert payload["metadata_payload"]["mcp_server_ids"] == ["mcp-a"]
    assert payload["metadata_payload"]["skill_names"] == ["skill-a"]
    empty_payload = json.loads(create.calls[1].request.content)
    for key in ("session_mode", "timeout_seconds", "mcp_server_ids", "skill_names"):
        assert key not in empty_payload["metadata_payload"]


@pytest.mark.asyncio
@respx.mock
async def test_create_persists_reasoning_and_model_snapshot(tmp_path: Path) -> None:
    """S-2: defaults come from the capability snapshot; explicit args win."""
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        snapshot = await tools.create(
            context(tmp_path, capabilities={"reasoning": True, "model": "model-a"}),
            create_call(),
        )
        override = await tools.create(
            context(tmp_path, capabilities={"reasoning": True, "model": "model-a"}),
            create_call(reasoning=False, model="model-b"),
        )
        default = await tools.create(context(tmp_path), create_call())
    finally:
        await rest.aclose()
    assert snapshot.success and override.success and default.success
    first = json.loads(create.calls[0].request.content)["metadata_payload"]
    assert first["reasoning"] is True and first["model"] == "model-a"
    second = json.loads(create.calls[1].request.content)["metadata_payload"]
    assert second["reasoning"] is False and second["model"] == "model-b"
    third = json.loads(create.calls[2].request.content)["metadata_payload"]
    assert third["reasoning"] is False and "model" not in third


@pytest.mark.asyncio
@respx.mock
async def test_create_rejects_wrong_typed_reasoning_and_model(tmp_path: Path) -> None:
    """Java review #5: present-but-wrong-typed values are parameter errors."""
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        bad_reasoning = await tools.create(context(tmp_path), create_call(reasoning="yes"))
        bad_model = await tools.create(context(tmp_path), create_call(model=42))
        bad_mode = await tools.create(context(tmp_path), create_call(session_mode=7))
        bad_array = await tools.create(context(tmp_path), create_call(skill_names="skill-a"))
        bad_timeout = await tools.create(context(tmp_path), create_call(timeout_seconds="abc"))
    finally:
        await rest.aclose()
    for result in (bad_reasoning, bad_model, bad_mode, bad_array, bad_timeout):
        assert not result.success
    assert not create.called


@pytest.mark.asyncio
@respx.mock
async def test_create_timeout_rounds_and_accepts_numeric_strings(tmp_path: Path) -> None:
    """Java review #3: Math.round semantics; non-positive clears."""
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        rounded = await tools.create(context(tmp_path), create_call(timeout_seconds=30.6))
        numeric_string = await tools.create(context(tmp_path), create_call(timeout_seconds="30"))
        cleared = await tools.create(context(tmp_path), create_call(timeout_seconds=0))
    finally:
        await rest.aclose()
    assert rounded.success and numeric_string.success and cleared.success
    assert json.loads(create.calls[0].request.content)["metadata_payload"]["timeout_seconds"] == 31
    assert json.loads(create.calls[1].request.content)["metadata_payload"]["timeout_seconds"] == 30
    assert "timeout_seconds" not in json.loads(create.calls[2].request.content)["metadata_payload"]


@pytest.mark.asyncio
@respx.mock
async def test_update_merges_saved_metadata_before_patch(tmp_path: Path) -> None:
    """S-3: read-merge-write keeps untouched options and reasoning/model."""
    saved = {
        "id": "s1",
        "session_id": "session-9",
        "metadata_payload": {
            "reasoning": True,
            "model": "model-a",
            "session_mode": "existing",
            "timeout_seconds": 90,
            "skill_names": ["skill-a"],
        },
    }
    get = respx.get(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json=saved))
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        result = await tools.update(
            context(tmp_path),
            call("schedule_update", schedule_id="s1", timeout_seconds=120),
        )
    finally:
        await rest.aclose()
    assert result.success
    assert get.called
    payload = json.loads(patch.calls[0].request.content)
    metadata = payload["metadata_payload"]
    assert metadata["timeout_seconds"] == 120
    assert metadata["reasoning"] is True
    assert metadata["model"] == "model-a"
    assert metadata["session_mode"] == "existing"
    assert metadata["skill_names"] == ["skill-a"]


@pytest.mark.asyncio
@respx.mock
async def test_update_without_options_does_not_touch_metadata(tmp_path: Path) -> None:
    """S-3: a plain field update neither GETs nor writes metadata_payload."""
    get = respx.get(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        result = await tools.update(
            context(tmp_path), call("schedule_update", schedule_id="s1", name="renamed")
        )
    finally:
        await rest.aclose()
    assert result.success
    assert not get.called
    payload = json.loads(patch.calls[0].request.content)
    assert "metadata_payload" not in payload
    assert payload["name"] == "renamed"


@pytest.mark.asyncio
@respx.mock
async def test_update_options_only_payload_is_valid(tmp_path: Path) -> None:
    """S-3: an update carrying only extension options is not 'no fields'."""
    respx.get(SCHEDULES + "/s1").mock(
        return_value=httpx.Response(200, json={"id": "s1", "metadata_payload": {}})
    )
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        result = await tools.update(
            context(tmp_path), call("schedule_update", schedule_id="s1", skill_names=["skill-b"])
        )
        empty = await tools.update(context(tmp_path), call("schedule_update", schedule_id="s1"))
    finally:
        await rest.aclose()
    assert result.success
    assert not empty.success
    payload = json.loads(patch.calls[0].request.content)
    assert payload["metadata_payload"]["skill_names"] == ["skill-b"]


@pytest.mark.asyncio
@respx.mock
async def test_update_blank_model_clears_saved_model(tmp_path: Path) -> None:
    respx.get(SCHEDULES + "/s1").mock(
        return_value=httpx.Response(
            200, json={"id": "s1", "metadata_payload": {"model": "model-a", "reasoning": True}}
        )
    )
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        result = await tools.update(
            context(tmp_path), call("schedule_update", schedule_id="s1", model="")
        )
    finally:
        await rest.aclose()
    assert result.success
    metadata = json.loads(patch.calls[0].request.content)["metadata_payload"]
    assert "model" not in metadata
    assert metadata["reasoning"] is True


@pytest.mark.asyncio
@respx.mock
async def test_update_final_state_existing_validation(tmp_path: Path) -> None:
    """Java review #1: saved existing + cleared session_id is rejected pre-PATCH."""
    saved = {
        "id": "s1",
        "session_id": "session-9",
        "metadata_payload": {"session_mode": "existing"},
    }
    respx.get(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json=saved))
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        # Clearing session_id while saved mode stays existing -> reject.
        cleared = await tools.update(
            context(tmp_path), call("schedule_update", schedule_id="s1", session_id=None)
        )
        # Clearing session_id together with a mode change -> allowed.
        mode_changed = await tools.update(
            context(tmp_path),
            call("schedule_update", schedule_id="s1", session_id=None, session_mode="always_new"),
        )
        # Supplying a fresh session_id under saved existing mode -> allowed.
        replaced = await tools.update(
            context(tmp_path), call("schedule_update", schedule_id="s1", session_id="session-new")
        )
    finally:
        await rest.aclose()
    assert not cleared.success
    assert "existing" in (cleared.error or "")
    assert mode_changed.success and replaced.success
    assert patch.call_count == 2


@pytest.mark.asyncio
@respx.mock
async def test_create_existing_mode_requires_session_id(tmp_path: Path) -> None:
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        missing = await tools.create(context(tmp_path), create_call(session_mode="existing"))
        present = await tools.create(
            context(tmp_path), create_call(session_mode="existing", session_id="session-9")
        )
    finally:
        await rest.aclose()
    assert not missing.success
    assert present.success
    payload = json.loads(create.calls[0].request.content)
    assert payload["session_id"] == "session-9"
    assert payload["metadata_payload"]["session_mode"] == "existing"


@pytest.mark.asyncio
@respx.mock
async def test_route_is_injected_and_cannot_be_forged(tmp_path: Path) -> None:
    """S-4: trusted identity wins over LLM-supplied routing fields."""
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    listing = respx.get(SCHEDULES).mock(return_value=httpx.Response(200, json=[]))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        created = await tools.create(
            context(tmp_path),
            create_call(client_type="desktop", client_id="evil", device_id="evil"),
        )
        updated = await tools.update(
            context(tmp_path),
            call("schedule_update", schedule_id="s1", name="x", client_id="evil"),
        )
        listed = await tools.list(context(tmp_path), call("schedule_list"))
    finally:
        await rest.aclose()
    assert created.success and updated.success and listed.success
    for request in (create.calls[0].request,):
        payload = json.loads(request.content)
        assert payload["client_type"] == "cli"
        assert payload["client_id"] == "client-1"
        assert payload["device_id"] == "device-1"
    assert listing.calls[0].request.url.params["client_id"] == "client-1"
    assert listing.calls[0].request.url.params["device_id"] == "device-1"


@pytest.mark.asyncio
@respx.mock
async def test_missing_or_incomplete_route_rejects_create_update(tmp_path: Path) -> None:
    """S-4/D2: no silent desktop fallback; read-only stays available."""
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    respx.get(SCHEDULES).mock(return_value=httpx.Response(200, json=[]))
    rest = rest_client()
    try:
        no_route = ScheduleTools(rest)
        partial = ScheduleTools(rest, ScheduleRoute("cli", None, None))
        rejected = await no_route.create(context(tmp_path), create_call())
        rejected_update = await no_route.update(
            context(tmp_path), call("schedule_update", schedule_id="s1", name="x")
        )
        incomplete = await partial.create(context(tmp_path), create_call())
        listed = await no_route.list(context(tmp_path), call("schedule_list"))
    finally:
        await rest.aclose()
    assert not rejected.success and not rejected_update.success and not incomplete.success
    assert listed.success
    assert not create.called


@pytest.mark.asyncio
@respx.mock
async def test_toggle_carries_route_query(tmp_path: Path) -> None:
    disable = respx.post(SCHEDULES + "/s1/disable").mock(
        return_value=httpx.Response(200, json={"id": "s1", "disabled": True})
    )
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        result = await tools.toggle(
            context(tmp_path), call("schedule_toggle", schedule_id="s1", disabled=True)
        )
    finally:
        await rest.aclose()
    assert result.success
    assert disable.calls[0].request.url.params["client_id"] == "client-1"
    assert disable.calls[0].request.url.params["device_id"] == "device-1"


@pytest.mark.asyncio
@respx.mock
async def test_create_defaults_working_directory_to_workspace(tmp_path: Path) -> None:
    """S-5: an omitted working_directory falls back to the session workspace."""
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        defaulted = await tools.create(context(tmp_path), create_call())
        explicit = await tools.create(
            context(tmp_path), create_call(working_directory="/explicit/dir")
        )
    finally:
        await rest.aclose()
    assert defaulted.success and explicit.success
    assert json.loads(create.calls[0].request.content)["working_directory"] == str(tmp_path)
    assert json.loads(create.calls[1].request.content)["working_directory"] == "/explicit/dir"


@pytest.mark.asyncio
@respx.mock
async def test_create_and_type_change_clean_exclusive_params(tmp_path: Path) -> None:
    """S-6: unrelated scheduling params are nulled, not passed through to 422."""
    create = respx.post(SCHEDULES).mock(return_value=httpx.Response(200, json={"id": "s1"}))
    respx.get(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    patch = respx.patch(SCHEDULES + "/s1").mock(return_value=httpx.Response(200, json={"id": "s1"}))
    rest = rest_client()
    tools = ScheduleTools(rest, route())
    try:
        created = await tools.create(
            context(tmp_path), create_call(interval_seconds=120, run_at="2026-12-03T00:00:00+08:00")
        )
        changed = await tools.update(
            context(tmp_path),
            call(
                "schedule_update",
                schedule_id="s1",
                schedule_type="interval",
                interval_seconds=300,
                cron_expr="0 0 * * *",
            ),
        )
    finally:
        await rest.aclose()
    assert created.success and changed.success
    create_payload = json.loads(create.calls[0].request.content)
    assert create_payload["cron_expr"] == "0 0 * * *"
    assert create_payload["interval_seconds"] is None
    assert create_payload["run_at"] is None
    update_payload = json.loads(patch.calls[0].request.content)
    assert update_payload["interval_seconds"] == 300
    assert update_payload["run_at"] is None
    assert update_payload["cron_expr"] is None


def test_schedule_route_normalizes_blank_and_worker_factory() -> None:
    assert ScheduleRoute("  ", " ", None) == ScheduleRoute(None, None, None)
    assert not ScheduleRoute("cli", None, None).is_complete
    assert ScheduleRoute("cli", "c", None).is_complete
    assert ScheduleRoute(None, None, "d").is_complete is False
    worker = ScheduleRoute.worker("client-1", "device-1")
    assert worker.client_type == "cli"
    assert worker.query() == {"client_id": "client-1", "device_id": "device-1"}
