"""联调 #7：首帧新默认值字段在真实 Flow 上生效；项目指令注入（计划 7.2）。

对应 Phase 11 AH。
前置条件：TAIYIFLOW_BASE_URL、TAIYIFLOW_API_KEY、TAIYIFLOW_FLOW_ID；后端 /api/v1/run/{flow}/stream
接受 SSE。脚本强制 SSE 协议，以便截获首帧 JSON 请求体逐字段核对。
预期：首帧携带 input_type/output_type=chat、agent_auto_loop_enabled=false 等默认值，平台不返回
前置条件：TAIYIFLOW_BASE_URL、TAIYIFLOW_API_KEY、TAIYIFLOW_FLOW_ID；后端 SSE 端点
/api/v1/run/{flow}/stream 可用。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from taiyiagent import ImageGeneration, RequestDefaults, SessionState, StreamEvent
from tests.integration.conftest import IntegrationSettings
from tests.integration.support import (
    build_agent,
    capture_stream_requests,
    consume,
    error_events,
    optional,
    text_of,
)

pytestmark = pytest.mark.integration

MARKER = "IT-INSTRUCTION-MARKER-7391"
NO_FIRST_FRAME = "未截获到 SSE 首帧请求体"


async def _chat_capturing_first_frame(
    settings: IntegrationSettings,
    workspace: Path,
    budget: float,
    **options: object,
) -> tuple[dict[str, object], list[StreamEvent], SessionState]:
    client, bodies = capture_stream_requests()
    async with client:
        async with build_agent(
            settings, workspace, stream_protocol="sse", http_client=client, **options
        ) as agent:
            session = agent.session()
            events = await consume(session.chat("只回复 OK"), budget)
    if not bodies:
        pytest.fail(NO_FIRST_FRAME)
    assert not error_events(events), "首帧被平台拒绝或返回 error 事件"
    assert text_of(events).strip(), "平台没有返回任何文本"
    return bodies[0], events, session.state


async def test_first_frame_default_fields_are_accepted(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    body, _, state = await _chat_capturing_first_frame(
        settings,
        workspace,
        time_budget,
        request_defaults=RequestDefaults(reasoning=False, image_generation=ImageGeneration.ON),
    )
    assert body["input_type"] == "chat"
    assert body["output_type"] == "chat"
    assert body["agent_auto_loop_enabled"] is False
    assert body["image_generation_enabled"] is True
    assert body["reasoning"] is False
    assert body["client_type"] == (optional("TAIYIFLOW_IT_CLIENT_TYPE") or "device")
    assert state is SessionState.DONE


async def test_auto_image_generation_leaves_the_field_unset(
    settings: IntegrationSettings, workspace: Path, time_budget: float
) -> None:
    body, _, _ = await _chat_capturing_first_frame(settings, workspace, time_budget)
    assert "image_generation_enabled" not in body, "AUTO 模式不应显式下发 image_generation_enabled"


async def test_project_instructions_reach_the_first_frame(
    settings: IntegrationSettings, workspace: Path, time_budget: float, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "AGENTS.md").write_text(f"# 项目约定\n\n{MARKER}\n", encoding="utf-8")

    body, _, _ = await _chat_capturing_first_frame(
        settings, workspace, time_budget, instruction_directories=[project]
    )
    serialized = json.dumps(body.get("client_instructions"), ensure_ascii=False)
    assert MARKER in serialized, "项目指令未进入首帧 client_instructions"
    assert "AGENTS.md" in serialized
    assert str(project) not in serialized, "client_instructions 不得泄露本机绝对路径"
