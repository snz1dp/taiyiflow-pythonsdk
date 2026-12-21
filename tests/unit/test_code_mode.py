import asyncio
import json
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from taiyiagent import (
    RUN_CODE_TOOL_NAME,
    ChatRequest,
    CodeModeError,
    CodeModeToolClient,
    PermissionDecision,
    PermissionPolicy,
    PermissionResult,
    PluginManager,
    TaiyiAgent,
    ToolCall,
    ToolDefinition,
    ToolDispatcher,
    ToolExecutionContext,
    ToolResult,
    resolve_code_mode_enabled,
)
from taiyiagent.models import EventType, StreamEvent, StreamProtocol
from taiyiagent.plugins.code_mode import CodeModePlugin
from taiyiagent.tools.code_mode import (
    CODE_MODE_MAX_CALLS,
    CODE_MODE_MAX_RESULT_BYTES,
    append_code_mode_instructions,
    build_code_mode_instructions,
    build_script_client_tool_name,
    code_mode_available_tools,
    compute_code_mode_script_timeout_ms,
    filter_code_mode_direct_tools,
    normalize_code_mode_result,
    run_code_tool_definition,
    summarize_code_mode_report_args,
)

BASE = "https://example.test"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="code mode needs node")


def test_definitions_and_supply_filtering() -> None:
    definition = run_code_tool_definition()
    assert definition["name"] == RUN_CODE_TOOL_NAME
    assert definition["waiting_for_response"] is True
    assert definition["input_schema"]["required"] == ["code"]
    servers = {
        "local": [
            {"name": "run_code"},
            {"name": "ask_user"},
            {"name": "shell_exec"},
            {"name": "schedule_list"},
        ],
        "docs": [
            {"name": "search", "description": "搜索", "parameters": {"q": {"type": "string"}}}
        ],
    }
    assert filter_code_mode_direct_tools(servers) == {
        "local": [{"name": "run_code"}, {"name": "ask_user"}, {"name": "schedule_list"}]
    }
    assert filter_code_mode_direct_tools({"docs": []}) == {}
    assert code_mode_available_tools(servers) == [
        "c_docs_search",
        "c_local_run_code",
        "c_local_ask_user",
        "c_local_shell_exec",
        "c_local_schedule_list",
    ]
    assert build_script_client_tool_name("my-docs", "search") == "c_my-docs_search"
    assert resolve_code_mode_enabled(False, "on") is True
    assert resolve_code_mode_enabled(True, "off") is False
    assert resolve_code_mode_enabled(True, None) is True


def test_instructions_layer() -> None:
    content = build_code_mode_instructions(
        [
            {
                "name": "p_search",
                "description": "服务端搜索",
                "parameters": {"q": {"type": "string"}},
            }
        ],
        {"local": [{"name": "run_code"}, {"name": "read_file", "description": "读文件"}]},
    )
    assert content.startswith("## 代码模式\n")
    assert (
        '### 可调的服务端工具\n- p_search：服务端搜索（参数：{"q":{"type":"string"}}）' in content
    )
    assert "- c_local_read_file：读文件" in content
    assert "run_code：" not in content
    assert "当前没有可调的服务端工具。" in build_code_mode_instructions([], {})
    assert "定时任务等对话控制工具" in build_code_mode_instructions([], {}, subtask=True)

    package = append_code_mode_instructions("base", content)
    assert (
        package["merged"]
        == f"base\n\n[Instructions from code-mode (code_mode, priority 14)]\n{content}"
    )
    assert package["layers"] == [
        {"scope": "code_mode", "file_path": "code-mode", "content": content, "priority": 14}
    ]
    twice = append_code_mode_instructions(package, content)
    assert len(twice["layers"]) == 2
    assert twice["merged"].count("[Instructions from code-mode") == 2
    assert append_code_mode_instructions(None, content)["merged"].startswith(
        "[Instructions from code-mode (code_mode, priority 14)]\n## 代码模式"
    )


def test_result_caps_and_timeouts() -> None:
    assert normalize_code_mode_result({"a": 1}) == {"a": 1}
    assert normalize_code_mode_result(None) is None
    capped = normalize_code_mode_result("x" * 70_000)
    assert capped == {
        "text": "x" * CODE_MODE_MAX_RESULT_BYTES,
        "truncated": True,
        "max_bytes": 65_536,
    }
    wide = normalize_code_mode_result("中" * 30_000)
    assert wide["truncated"] is True
    assert len(wide["text"].encode("utf-8")) <= CODE_MODE_MAX_RESULT_BYTES
    with pytest.raises(CodeModeError):
        normalize_code_mode_result({"bad": object()})
    assert compute_code_mode_script_timeout_ms(120, 600_000) == 90_000
    assert compute_code_mode_script_timeout_ms(None, 30_000) == 30_000
    assert compute_code_mode_script_timeout_ms(10, 600_000) == 1000
    assert summarize_code_mode_report_args({"a": 1}) == {"a": 1}
    assert len(summarize_code_mode_report_args({"code": "y" * 5000})["_truncated"]) == 2000


def test_tool_call_keeps_the_server_run_timeout() -> None:
    event = StreamEvent(
        event=EventType.CLIENT_TOOL,
        data={
            "function": {"id": "call-9", "name": "run_code", "arguments": {}},
            "timeout_seconds": 120,
        },
    )
    call = ToolCall.from_event(event, default_flow_id="flow-1", default_session_id="session-1")
    assert call.timeout_seconds == 120
    plain = StreamEvent(event=EventType.CLIENT_TOOL, data={"function": {"id": "c", "name": "x"}})
    assert (
        ToolCall.from_event(plain, default_flow_id="f", default_session_id="s").timeout_seconds
        is None
    )


class RecordingClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reports: list[dict[str, Any]] = []
        self.tool_result: Any = {}

    async def list_tools(self, **_request: Any) -> list[dict[str, Any]]:
        return []

    async def call(self, **request: Any) -> Any:
        self.calls.append(request)
        return self.tool_result

    async def report_sub_calls(self, report: Mapping[str, Any]) -> None:
        self.reports.append(dict(report))


class Harness:
    def __init__(
        self,
        *,
        client: RecordingClient | None = None,
        groups: dict[str, list[dict[str, Any]]] | None = None,
        policy: PermissionPolicy = PermissionPolicy.AUTO,
        permission_hook: Any = None,
        cancelled: bool = False,
        node_command: str | None = "node",
        register: Any = None,
    ) -> None:
        self.client = client or RecordingClient()
        self.groups = groups or {}
        self.plugins = PluginManager()
        self.dispatched: list[ToolCall] = []
        self.dispatcher = ToolDispatcher(
            self.plugins, permission_policy=policy, permission_hook=permission_hook
        )
        self.cancelled = cancelled
        self.context = ToolExecutionContext(
            session_id="session-1",
            run_id="run-1",
            flow_id="flow-1",
            cancellation_requested=lambda: self.cancelled,
            dispatch_script_call=self._dispatch_script_call,
        )
        CodeModePlugin.register(
            self.plugins,
            client=self.client,  # type: ignore[arg-type]
            client_tool_groups=lambda: self.groups,
            node_command=node_command,
        )
        if register is not None:
            register(self.plugins)

    def _dispatch_script_call(self, call: ToolCall) -> Any:
        self.dispatched.append(call)
        return self.dispatcher.dispatch(
            self.context, call, tool_hooks=[], permission_hooks=[], pre_approved=True
        )


def run_code(code: str, timeout: int | None = None, **wire: Any) -> ToolCall:
    arguments: dict[str, Any] = {"code": code}
    if timeout is not None:
        arguments["timeout"] = timeout
    return ToolCall(id="call-1", name=RUN_CODE_TOOL_NAME, arguments=arguments, **wire)


async def run(h: Harness, call: ToolCall) -> ToolResult:
    return await h.dispatcher.dispatch(h.context, call)


def register_shell(plugins: PluginManager) -> None:
    async def shell(_context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        command = str(call.arguments_dict["command"])
        return ToolResult.ok(call.id, {"output": command, "exitCode": 2 if "bad" in command else 0})

    plugins.register("shell_exec", shell)


@pytest.mark.asyncio
async def test_run_code_runs_helpers_and_reports_sub_calls_first() -> None:
    order: list[str] = []
    client = RecordingClient()
    client.tool_result = {"hits": 2}

    async def report_sub_calls(report: Mapping[str, Any]) -> None:
        order.append("report")
        client.reports.append(dict(report))

    client.report_sub_calls = report_sub_calls  # type: ignore[method-assign]

    async def shell(_context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        order.append(f"shell:{call.arguments_dict['command']}")
        return ToolResult.ok(call.id, {"output": "ok", "exitCode": 0})

    async def read_file(_context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        order.append(f"read:{call.arguments_dict['path']}")
        return ToolResult.ok(call.id, {"content": "hello"})

    h = Harness(client=client, register=lambda plugins: plugins.register("shell_exec", shell))
    h.plugins.register("read_file", read_file)
    result = await run(
        h,
        run_code(
            'const file = await read("/tmp/a.txt");'
            "const out = await $`echo ${file.content}`.text();"
            'const direct = await call("c_local_read_file", { path: "/tmp/b.txt" });'
            "return { file, out, direct };"
        ),
    )
    assert result.success is True
    assert result.result == {
        "file": {"content": "hello"},
        "out": "ok",
        "direct": {"content": "hello"},
    }
    assert order == ["read:/tmp/a.txt", "shell:echo 'hello'", "read:/tmp/b.txt", "report"]
    assert client.reports[0]["sub_calls"][1]["arguments"] == {"command": "echo 'hello'"}
    assert [sub["name"] for sub in client.reports[0]["sub_calls"]] == [
        "read_file",
        "shell_exec",
        "c_local_read_file",
    ]
    assert [sub["sub_call_id"] for sub in client.reports[0]["sub_calls"]] == ["1", "2", "3"]
    assert client.reports[0]["call_id"] == "call-1"


@pytest.mark.asyncio
async def test_run_code_rejects_missing_oversized_and_forbidden_scripts() -> None:
    h = Harness()
    assert (await run(h, ToolCall(id="c", name=RUN_CODE_TOOL_NAME, arguments={}))).error == (
        "run_code 缺少 code"
    )
    oversized = await run(h, run_code("x" * (128 * 1024 + 1)))
    assert oversized.error == "run_code 脚本超过 131072 字节限制"
    invalid = await run(h, run_code("return {"))
    assert invalid.error is not None and invalid.error.startswith("代码模式脚本执行失败：")
    for name in ["run_code", "ask_user", "run_subtask", "schedule_list", "c_local_schedule_list"]:
        refused = await run(h, run_code(f'return await call("{name}", {{}});'))
        assert refused.error == f"代码模式脚本执行失败： 代码模式脚本禁止调用对话控制工具: {name}"
    assert h.dispatched == []
    missing = await run(h, run_code('return await call("", {});'))
    assert missing.error == "代码模式脚本执行失败： call 缺少工具名"
    invalid_name = await run(h, run_code('return await call("bad-name", {});'))
    assert invalid_name.error == "代码模式脚本执行失败： 本机工具名无效: bad-name"
    unknown = await run(h, run_code('return await call("c_docs_missing", {});'))
    assert unknown.error == "代码模式脚本执行失败： 未知的代码模式客户端工具: c_docs_missing"


@pytest.mark.asyncio
async def test_run_code_records_rejected_calls_and_caps_the_call_count() -> None:
    h = Harness()

    def register(plugins: PluginManager) -> None:
        async def read_file(_context: ToolExecutionContext, call: ToolCall) -> ToolResult:
            return ToolResult.ok(call.id, {"path": call.arguments_dict["path"]})

        async def write_file(_context: ToolExecutionContext, call: ToolCall) -> ToolResult:
            return ToolResult.fail(call.id, "denied by policy")

        plugins.register("read_file", read_file)
        plugins.register("write_file", write_file)

    register(h.plugins)
    rejected = await run(h, run_code('await write("/tmp/a.txt", "x"); return "never";'))
    assert rejected.success is False
    assert rejected.error == "代码模式脚本执行失败： denied by policy"
    assert h.client.reports[0]["sub_calls"][0]["status"] == "error"
    assert h.client.reports[0]["sub_calls"][0]["error"] == "denied by policy"

    over = await run(
        h,
        run_code(
            'for (let i = 0; i < 201; i++) { await read("/" + i); } return 1;',
            timeout=60,
        ),
    )
    assert (
        over.error
        == f"代码模式脚本执行失败： 代码模式脚本工具调用超过 {CODE_MODE_MAX_CALLS} 次限制"
    )


@pytest.mark.asyncio
async def test_run_code_shell_helper_surfaces_non_zero_exits() -> None:
    h = Harness(register=register_shell)
    result = await run(
        h,
        run_code(
            "const good = await $`echo hi`.text();"
            'let failed = "";'
            "try { await $`bad cmd`.text(); } catch (error) { failed = error.message; }"
            "const ignored = await $`bad cmd`.nothrow();"
            "const lines = await $`a b`.lines();"
            "return { good, failed, ignored, lines };"
        ),
    )
    assert result.result == {
        "good": "echo hi",
        "failed": "命令退出码 2：bad cmd",
        "ignored": "bad cmd",
        "lines": ["a b"],
    }


@pytest.mark.asyncio
async def test_run_code_calls_server_tools_outside_the_report() -> None:
    client = RecordingClient()
    client.tool_result = {"answer": 42}
    h = Harness(client=client)
    result = await run(h, run_code('return await call("p_search", { q: "x" });'))
    assert result.result == {"answer": 42}
    assert len(client.calls) == 1
    assert client.calls[0]["name"] == "p_search"
    assert client.calls[0]["call_id"] == "call-1"
    assert client.calls[0]["sub_call_id"].count("-") == 4
    assert client.reports == []


@pytest.mark.asyncio
async def test_run_code_times_out_and_cancels() -> None:
    timed_out = await run(Harness(), run_code("await new Promise(() => {}); return 1;", timeout=1))
    assert timed_out.error == "代码模式脚本执行超时"
    cancelled = await run(
        Harness(cancelled=True), run_code("await new Promise(() => {}); return 1;")
    )
    assert cancelled.error == "代码模式脚本已取消"


@pytest.mark.asyncio
async def test_run_code_without_node_fails_clearly() -> None:
    h = Harness(node_command="/nonexistent/node")
    result = await run(h, run_code("return 1;"))
    assert result.success is False
    assert result.error is not None and "node" in result.error


@pytest.mark.asyncio
async def test_script_calls_skip_the_user_prompt_but_keep_deny() -> None:
    seen: list[str] = []

    class Hook:
        async def evaluate(self, _session_id: str, call: ToolCall) -> dict[str, Any]:
            seen.append(call.name)
            decision = (
                PermissionDecision.DENY if call.name == "write_file" else PermissionDecision.ASK
            )
            return PermissionResult(decision)

    plugins = PluginManager()

    async def read_file(_context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        return ToolResult.ok(call.id, "read")

    async def write_file(_context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        return ToolResult.ok(call.id, "written")

    plugins.register("read_file", read_file)
    plugins.register("write_file", write_file)
    dispatcher = ToolDispatcher(plugins, permission_hook=Hook())
    context = ToolExecutionContext(session_id="session-1")
    read = await dispatcher.dispatch(
        context, ToolCall(id="read-1", name="read_file"), pre_approved=True
    )
    assert read.success is True
    denied = await dispatcher.dispatch(
        context,
        ToolCall(id="write-1", name="write_file"),
        pre_approved=True,
    )
    assert seen == ["read_file", "write_file"]
    assert denied.error is not None
    # Without pre-approval the ASK decision waits for the user instead of running.
    waiting = asyncio.create_task(
        dispatcher.dispatch(context, ToolCall(id="read-2", name="read_file"))
    )
    await asyncio.sleep(0.05)
    assert dispatcher.approvals.has_pending("session-1") is True
    assert dispatcher.approvals.deny("read-2", "user said no") is True
    assert (await waiting).error == "user said no"


def make_agent(tmp_path: Path, **kwargs: Any) -> TaiyiAgent:
    options: dict[str, Any] = {
        "base_url": BASE,
        "api_key": "secret",
        "stream_protocol": StreamProtocol.SSE,
        "identity_path": tmp_path / "client-id",
        "enable_builtin_tools": False,
        "permission_policy": PermissionPolicy.AUTO,
    }
    options.update(kwargs)
    return TaiyiAgent(**options)


def request(**overrides: Any) -> ChatRequest:
    wire: dict[str, Any] = {
        "input_value": "hello",
        "session_id": "session-1",
        "execution_mode": "start",
        "request_type": "agent",
        "knowledge_scopes": ["kb-1"],
        "client_instructions": "base",
    }
    wire.update(overrides)
    return ChatRequest.from_wire(wire)


@pytest.mark.asyncio
@respx.mock
async def test_agent_code_mode_supply(tmp_path: Path) -> None:
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"default_flow_id": "default-flow"})
    )
    discovery = respx.get(BASE + "/api/v1/agents/client/tool/list").mock(
        return_value=httpx.Response(
            200,
            json={
                "code": 0,
                "tools": [{"name": "p_search", "description": "服务端搜索", "parameters": {}}],
            },
        )
    )
    agent = make_agent(tmp_path, code_mode_enabled=True)
    try:
        session = agent.session("session-1")
        chat = request()
        session.run_context.begin(chat)
        await agent._prepare_tool_supply(session, chat)
        servers = chat.client_mcp_servers
        assert [tool["name"] for tool in servers["local"]] == ["run_code"]
        assert servers["local"][0]["waiting_for_response"] is True
        assert "c_local_run_code" in chat.available_tools
        layers = chat.client_instructions["layers"]
        assert len(layers) == 1
        assert layers[0]["scope"] == "code_mode"
        assert "p_search：服务端搜索" in layers[0]["content"]
        assert chat.client_instructions["merged"].startswith("base\n\n[Instructions from code-mode")
        params = discovery.calls[0].request.url.params
        assert params["flow_id"] == (agent.flow_id or "")
        assert params["session_id"] == "session-1"
        assert params["client_type"] == "device"
        assert params["knowledge_scopes"] == "kb-1"
        assert "c_local_run_code" in params.get_list("client_tools")

        session.code_mode_override = "off"
        disabled = request()
        await agent._prepare_tool_supply(session, disabled)
        assert disabled.client_mcp_servers is None or "run_code" not in json.dumps(
            disabled.client_mcp_servers
        )
        assert disabled.client_instructions == "base"
        with pytest.raises(ValueError):
            session.code_mode_override = "maybe"  # type: ignore[assignment]
    finally:
        await agent.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_agent_code_mode_off_by_default_and_tolerates_discovery_failure(
    tmp_path: Path,
) -> None:
    respx.get(BASE + "/api/v1/config").mock(
        return_value=httpx.Response(200, json={"default_flow_id": "default-flow"})
    )
    discovery = respx.get(BASE + "/api/v1/agents/client/tool/list").mock(
        side_effect=httpx.ConnectError("offline")
    )
    agent = make_agent(tmp_path)
    try:
        session = agent.session("session-1")
        chat = request()
        session.run_context.begin(chat)
        await agent._prepare_tool_supply(session, chat)
        assert chat.client_instructions == "base"
        assert discovery.call_count == 0

        session.code_mode_override = "on"
        enabled = request()
        await agent._prepare_tool_supply(session, enabled)
        content = enabled.client_instructions["layers"][0]["content"]
        assert "当前没有可调的服务端工具。" in content
        assert discovery.call_count == 1

        ask = request(request_type="ask")
        await agent._prepare_tool_supply(session, ask)
        assert ask.client_instructions == "base"
        assert discovery.call_count == 1
    finally:
        await agent.aclose()


def test_tool_definition_extras_join_the_wire() -> None:
    definition = ToolDefinition(
        "x",
        "d",
        {"type": "object"},
        None,
        {"waiting_for_response": True},
    )
    assert definition.to_json()["waiting_for_response"] is True


def test_code_mode_tool_client_reports_sub_calls() -> None:
    class Rest:
        def __init__(self) -> None:
            self.posts: list[tuple[str, Any]] = []

        async def post(self, path: str, body: Any) -> Any:
            self.posts.append((path, body))
            return {"code": 0}

    rest = Rest()

    async def scenario() -> None:
        await CodeModeToolClient(rest).report_sub_calls(
            {
                "flow_id": "f",
                "session_id": "s",
                "run_id": "r",
                "call_id": "c",
                "sub_calls": [{"sub_call_id": "1", "name": "read_file", "arguments": {}}],
            }
        )

    asyncio.run(scenario())
    assert rest.posts[0][0] == "/api/v1/agents/client/tool/sub-calls"
    assert rest.posts[0][1]["call_id"] == "c"
