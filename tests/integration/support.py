"""联调脚本的公共辅助，不含用例。"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from taiyiagent import (
    AgentSession,
    StreamEvent,
    TaiyiAgent,
    ToolCall,
    ToolExecutionHook,
    ToolResult,
)
from taiyiagent.tools import ReportOutcome, ReportStatus, ToolResultReporter


@dataclass(frozen=True)
class IntegrationSettings:
    base_url: str
    api_key: str
    flow_id: str


def optional(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def direct_credential_headers() -> dict[str, str] | None:
    """直连后端（不经 SSO 网关）联调时提供身份头。

    直连场景下后端 `get_websocket_loginuser` 只读凭证头（docs/deployment.md），
    `TAIYIFLOW_IT_CREDENTIAL_HEADERS` 形如 `X-Credential-Username=root;X-Credential-Userid=100000`。
    未配置时返回 None，走网关令牌链路，行为不变。
    """
    raw = optional("TAIYIFLOW_IT_CREDENTIAL_HEADERS")
    if raw is None:
        return None
    headers: dict[str, str] = {}
    for item in raw.split(";"):
        item = item.strip()
        if not item or "=" not in item:
            continue
        key, _, value = item.partition("=")
        key, value = key.strip(), value.strip()
        if key and value:
            headers[key] = value
    return headers or None


def principal_credential_headers() -> dict[str, str] | None:
    """tyac- 接入凭证头（联调项 #22，协同 Worker 链路必需）。

    `TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL` 提供 tyac- 明文时返回
    `X-Taiyi-Principal-Credential` 头；未配置时返回 None，行为不变。
    凭证只经该请求头发送，不进入 URL 与日志。
    """
    credential = optional("TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL")
    if credential is None:
        return None
    if not credential.startswith("tyac-"):
        raise RuntimeError("TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL must start with 'tyac-'")
    return {"X-Taiyi-Principal-Credential": credential}


def merged_credential_headers() -> dict[str, str] | None:
    """合并直连身份头与 tyac- 接入凭证头；两者都未配置时返回 None。"""
    merged = dict(direct_credential_headers() or {})
    merged.update(principal_credential_headers() or {})
    return merged or None


def build_agent(settings: IntegrationSettings, workspace: Path, **options: Any) -> TaiyiAgent:
    # 平台可按 Agent 配置限制 supported_client_types；默认 device 被拒时以
    # TAIYIFLOW_IT_CLIENT_TYPE 覆盖（如 desktop/web/cli），不改平台配置。
    client_type = optional("TAIYIFLOW_IT_CLIENT_TYPE")
    if client_type is not None:
        options.setdefault("client_type", client_type)
    # SSE 分块间隔可能超过默认 30s 读超时（长回答/慢模型），联调可用
    # TAIYIFLOW_IT_HTTP_TIMEOUT 放宽 HTTP 读超时；流级空闲仍由 watchdog 兜底。
    http_timeout = optional("TAIYIFLOW_IT_HTTP_TIMEOUT")
    if http_timeout is not None:
        options.setdefault("timeout", float(http_timeout))
    # SSO 令牌时效短：TAIYIFLOW_IT_TOKEN_FILE 指向可热更新的令牌文件时，
    # 用动态供应器按请求读取最新令牌（外部进程负责刷新文件内容）。
    token_file = optional("TAIYIFLOW_IT_TOKEN_FILE")
    if token_file is not None:
        path = Path(token_file)

        def _read_token() -> str:
            try:
                return path.read_text(encoding="utf-8").strip()
            except OSError:
                return settings.api_key

        options.setdefault("access_token", _read_token)
    # tyac- 接入凭证只用于协同 WS 握手，不应用于普通 REST 调用。
    # 后端对 /api/v1/client/* 等端点，携带 X-Taiyi-Principal-Credential 头会返回 403
    # （"接入凭证仅可用于执行协同任务，无权调用该接口"）。
    # 因此这里不设置 credential_headers，让 CollaborationPlugin 单独处理。
    # credential_headers = merged_credential_headers()
    # if credential_headers is not None:
    #     options.setdefault("credential_headers", credential_headers)
    return TaiyiAgent(
        base_url=settings.base_url,
        api_key=settings.api_key,
        flow_id=settings.flow_id,
        workspace=workspace,
        identity_path=workspace.parent / "identity" / "client-id",
        recovery_policy="manual",
        **options,
    )


async def start_collaboration(agent: TaiyiAgent, settings: IntegrationSettings) -> Any:
    """启动协同长连接并等待在线注册（对齐 Java enableCollaboration()）。

    平台 client_tool 派发依赖协同 WS 在线注册；需要平台下发客户端工具的
    联调用例（如工具挂起）必须先建立该连接。返回插件实例，调用方负责 aclose()。
    """
    from taiyiagent.collaboration.client import (
        ROLE_COLLABORATION_WORKER,
        CollaborationPlugin,
    )

    token_file = optional("TAIYIFLOW_IT_TOKEN_FILE")

    def _collab_token() -> str:
        if token_file is not None:
            try:
                return Path(token_file).read_text(encoding="utf-8").strip()
            except OSError:
                pass
        return settings.api_key

    plugin = CollaborationPlugin(
        settings.base_url,
        access_token=_collab_token,
        role=ROLE_COLLABORATION_WORKER,
        client_id=agent.client_id,
        device_id=agent.device_id,
        credential_headers=merged_credential_headers(),
    )
    await plugin.start()
    if not await wait_until(lambda: plugin.is_connected, 20.0):
        await plugin.aclose()
        pytest.fail("协同长连接在 20 秒内未建立（client_tool 派发前置条件）")
    return plugin


async def consume(
    stream: Any,
    budget: float,
    on_event: Callable[[StreamEvent], Awaitable[None]] | None = None,
) -> list[StreamEvent]:
    events: list[StreamEvent] = []
    async with asyncio.timeout(budget):
        async for event in stream:
            events.append(event)
            if on_event is not None:
                await on_event(event)
    return events


def text_of(events: list[StreamEvent]) -> str:
    return "".join(event.message_text or "" for event in events)


def tool_calls(events: Iterable[StreamEvent], *tool_names: str) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for event in events:
        if not event.is_tool or not isinstance(event.data, dict):
            continue
        function = event.data.get("function") or event.data.get("command")
        if not isinstance(function, dict):
            continue
        context = event.data.get("context")
        if not isinstance(context, dict):
            context = {}
        call = ToolCall(
            id=str(function.get("id") or ""),
            name=str(function.get("name") or "shell_exec"),
            arguments=function.get("arguments"),
            run_id=_text(context.get("run_id")),
            message_id=_text(context.get("message_id")),
        )
        if not tool_names or call.name in tool_names:
            calls.append(call)
    return calls


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def require_tool_call(events: Iterable[StreamEvent], *tool_names: str) -> ToolCall:
    calls = tool_calls(events, *tool_names)
    if not calls:
        pytest.fail(
            f"平台未下发 {'/'.join(tool_names)} 工具调用；"
            "请确认 Flow 向客户端供应该工具且能按指令触发"
        )
    return calls[0]


async def wait_until(condition: Callable[[], bool], budget: float) -> bool:
    """轮询同步谓词直到成立或预算耗尽；谓词没有可等待的事件源。"""
    deadline = asyncio.get_running_loop().time() + budget
    while not condition():  # noqa: ASYNC110
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


async def settle_approval(
    session: AgentSession, call_id: str, decide: Callable[[str], bool], budget: float
) -> None:
    """裁决入口在工具事件入队之后才登记，轮询到回执被接受为止。"""
    if not await wait_until(lambda: decide(call_id), budget):
        pytest.fail(f"审批入口在 {budget:g} 秒内未接受 call_id={call_id} 的裁决")


def error_events(events: Iterable[StreamEvent]) -> list[StreamEvent]:
    return [event for event in events if event.is_error]


def capture_stream_requests() -> tuple[httpx.AsyncClient, list[dict[str, Any]]]:
    """创建记录对话流端点 JSON 请求体的 HTTP 客户端，调用方负责关闭。"""
    bodies: list[dict[str, Any]] = []

    async def record(request: httpx.Request) -> None:
        if not request.url.path.endswith("/stream") or request.method != "POST":
            return
        body = json.loads(await request.aread())
        if isinstance(body, dict):
            bodies.append(body)

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(120.0, connect=10.0),
        follow_redirects=False,
        event_hooks={"request": [record]},
    )
    return client, bodies


class ReportingSpy:
    """记录每次提交给 REST 工具结果回报的 payload 及其回报状态。"""

    def __init__(self, reporter: ToolResultReporter) -> None:
        self._inner = reporter
        self.submissions: list[tuple[dict[str, Any], ReportOutcome]] = []

    async def report_payload(self, payload: dict[str, Any]) -> ReportOutcome:
        outcome = await self._inner.report_payload(payload)
        self.submissions.append((payload, outcome))
        return outcome

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def reported(self, call_id: str) -> dict[str, Any] | None:
        for payload, outcome in self.submissions:
            if payload.get("call_id") == call_id and outcome.status is ReportStatus.REPORTED:
                return payload
        return None


def spy_reporter(agent: TaiyiAgent) -> ReportingSpy:
    spy = ReportingSpy(agent.tool_reporter)
    agent.tool_reporter = spy  # type: ignore[assignment]
    return spy


class ExecutionRecorder(ToolExecutionHook):
    """记录进入执行链的工具调用及其结果；被权限拒绝的调用不会出现在这里。"""

    def __init__(self) -> None:
        self.executed: list[str] = []
        self.results: dict[str, ToolResult] = {}

    async def before(self, session_id: str, tool_call: ToolCall) -> ToolCall:
        self.executed.append(tool_call.id)
        return tool_call

    async def after(self, session_id: str, tool_call: ToolCall, result: ToolResult) -> ToolResult:
        self.results[tool_call.id] = result
        return result

    def duplicated(self) -> set[str]:
        return {call_id for call_id in self.executed if self.executed.count(call_id) > 1}


def only_reported_call(spy: ReportingSpy, hint: str) -> str:
    call_ids = [
        str(payload["call_id"])
        for payload, outcome in spy.submissions
        if outcome.status is ReportStatus.REPORTED
    ]
    if not call_ids:
        pytest.fail(hint)
    return call_ids[0]
