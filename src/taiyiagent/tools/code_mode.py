"""Code mode (代码编排): the ``run_code`` tool contract and its server routes.

The script itself runs in a Node subprocess (see ``code_mode_runner.js``); this module
holds the wire-level pieces shared with the other SDKs: the tool definition, the supply
filtering, the instruction layer, the result caps and the three server routes.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from ..models import ToolCall

RUN_CODE_TOOL_NAME = "run_code"
LOCAL_TOOL_SERVER = "local"
CODE_MODE_MAX_CALLS = 200
CODE_MODE_MAX_PARALLEL_CALLS = 3
CODE_MODE_DEFAULT_TIMEOUT_SECONDS = 600
CODE_MODE_MAX_SCRIPT_BYTES = 128 * 1024
CODE_MODE_MAX_RESULT_BYTES = 64 * 1024
CODE_MODE_REPORT_ARGS_LIMIT = 4000
CODE_MODE_REPORT_ERROR_LIMIT = 2000

_CODE_MODE_CONTROL_TOOLS = frozenset(
    {"run_code", "ask_user", "run_subtask", "switch_to_agent", "request_user_action"}
)
_CODE_MODE_HEADER = "[Instructions from code-mode (code_mode, priority 14)]\n"

RUN_CODE_DESCRIPTION = (
    "执行一段 JavaScript 脚本编排客户端与服务端工具。脚本内使用 await call(name, args)，"
    "可用 Promise.all 并行；文件助手 read/glob/grep/write/edit 与 Shell 助手 $ 均为异步。"
    "最多 200 次调用、同时最多 3 个工具调用，默认 10 分钟超时。"
)
RUN_CODE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "code": {"type": "string", "description": "脚本函数体，使用 return 返回必要结果。"},
        "timeout": {
            "type": "integer",
            "minimum": 1,
            "maximum": 600,
            "description": "可选超时秒数，默认 600。",
        },
    },
    "required": ["code"],
    "additionalProperties": False,
}

CodeModeOverride = Literal["on", "off"] | None


class CodeModeError(Exception):
    """A code mode protocol failure (discovery, server tool call, unserializable value)."""


class ScriptCallDispatcher(Protocol):
    def __call__(self, call: ToolCall) -> Any:  # Awaitable[ToolResult]
        ...


def resolve_code_mode_enabled(default_enabled: bool, override: CodeModeOverride) -> bool:
    """Resolves a session override (``"on"``/``"off"``) against the agent-level default."""
    if override == "on":
        return True
    if override == "off":
        return False
    return default_enabled


def validate_code_mode_override(value: Any) -> CodeModeOverride:
    if value is None or value == "on" or value == "off":
        return value
    raise ValueError('code_mode_override must be "on", "off" or None')


def run_code_tool_definition() -> dict[str, Any]:
    return {
        "name": RUN_CODE_TOOL_NAME,
        "description": RUN_CODE_DESCRIPTION,
        "waiting_for_response": True,
        "input_schema": json.loads(json.dumps(RUN_CODE_INPUT_SCHEMA)),
    }


def is_code_mode_direct_tool_name(name: str) -> bool:
    return name in _CODE_MODE_CONTROL_TOOLS or name.startswith("schedule_")


is_code_mode_script_forbidden_tool = is_code_mode_direct_tool_name


def tool_definition_schema(definition: Mapping[str, Any]) -> Any:
    return definition.get(
        "input_schema", definition.get("inputSchema", definition.get("parameters"))
    )


def code_mode_tool_definitions(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, Mapping)]


def filter_code_mode_direct_tools(servers: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    local = [
        definition
        for definition in code_mode_tool_definitions(servers.get(LOCAL_TOOL_SERVER))
        if is_code_mode_direct_tool_name(_tool_name(definition))
    ]
    return {LOCAL_TOOL_SERVER: local} if local else {}


def build_script_client_tool_name(server_name: str, tool_name: str) -> str:
    if server_name == LOCAL_TOOL_SERVER:
        return f"c_local_{tool_name}"
    return f"c_{server_name}_{tool_name}"


def code_mode_available_tools(servers: Mapping[str, Any]) -> list[str]:
    """Every script-callable tool name of the supply, server names in lexical order."""
    result: list[str] = []
    for server_name in sorted(servers):
        for definition in code_mode_tool_definitions(servers[server_name]):
            name = _tool_name(definition)
            if name:
                result.append(build_script_client_tool_name(server_name, name))
    return result


def build_code_mode_instructions(
    server_tools: Sequence[Mapping[str, Any]],
    client_tools: Mapping[str, Any],
    subtask: bool = False,
) -> str:
    control_rule = (
        "- 目标达成即 return；当前可用的定时任务等对话控制工具不能在脚本里调用，需要时直接调用。"
        if subtask
        else "- 目标达成即 return；ask_user、run_subtask、switch_to_agent 等对话控制工具"
        "不能在脚本里调用，需要时直接调用。"
    )
    lines = [
        "## 代码模式",
        "本会话已启用代码模式。执行类工具必须通过 run_code 编写 JavaScript 脚本调用；"
        "模型直调目录仅保留 run_code 与当前可用的对话控制工具。",
        "- 脚本内通过 call(name, args) 调用工具，客户端工具使用下方目录的完整名，"
        "本机工具也可以使用原名。",
        "- 所有工具与文件助手（call、read、glob、grep、write、edit）都是异步的，"
        "必须 await 才能拿到结果；不 await 得到的是 Promise 对象。",
        "- 服务端工具同样用 call 调用（p_ 开头为服务端内置工具，s_ 开头为服务端 MCP 工具），"
        "它们不在直接调用的工具列表里，清单见下。",
        "- 用 return 返回完成任务所需的内容（字符串或对象），"
        "不要把整份文件内容或大段原始输出作为结果。",
        "- 执行 shell 命令用 $ 模板字符串：await $`ls -la`.text()，$ 后面直接跟反引号，"
        "不要写成 $. 再跟反引号（语法错误）；await $`cmd` 直接得到文本字符串，"
        "链式方法（.text()/.json()/.lines()/.nothrow()）要跟在后面再 await，不要先 await 再调方法；"
        "预期会失败的命令用 .nothrow() 或 try/catch，否则非零退出会抛异常中断脚本。",
        "- 单次工具调用被拒绝或出错会抛出异常，不影响脚本其余部分；需要继续时用 try/catch，"
        "不要因为一次失败就放弃整个任务。",
        control_rule,
    ]
    client_lines: list[str] = []
    for server_name in sorted(client_tools):
        for definition in code_mode_tool_definitions(client_tools[server_name]):
            name = _tool_name(definition)
            if server_name == LOCAL_TOOL_SERVER and is_code_mode_direct_tool_name(name):
                continue
            client_lines.append(
                f"- {build_script_client_tool_name(server_name, name)}："
                f"{_text(definition.get('description'))}"
                f"{_schema_suffix(tool_definition_schema(definition))}"
            )
    if client_lines:
        lines.extend(["", "### 脚本可调的客户端工具", *client_lines])
    if server_tools:
        lines.extend(["", "### 可调的服务端工具"])
        for tool in server_tools:
            lines.append(
                f"- {_text(tool.get('name'))}：{_text(tool.get('description'))}"
                f"{_schema_suffix(tool.get('parameters'))}"
            )
    else:
        lines.extend(["", "当前没有可调的服务端工具。"])
    return "\n".join(lines)


def append_code_mode_instructions(existing: Any, content: str) -> dict[str, Any]:
    """Adds the code-mode layer to a client_instructions value (text or package)."""
    if isinstance(existing, Mapping):
        package = json.loads(json.dumps(dict(existing), default=str))
        layers = list(package.get("layers") or [])
        merged = package.get("merged")
        base = merged.strip() if isinstance(merged, str) and merged.strip() else ""
    else:
        package: dict[str, Any] = {"merged": existing if isinstance(existing, str) else None}
        if package["merged"] is None:
            package.pop("merged")
        layers = []
        base = existing.strip() if isinstance(existing, str) else ""
    layers.append(
        {"scope": "code_mode", "file_path": "code-mode", "content": content, "priority": 14}
    )
    package["layers"] = layers
    header = f"{_CODE_MODE_HEADER}{content}"
    package["merged"] = header if not base else f"{base}\n\n{header}"
    return package


def normalize_code_mode_result(value: Any) -> Any:
    """Caps the serialized value; an oversized value becomes ``{text, truncated, max_bytes}``."""
    try:
        encoded = json.dumps(value if value is not None else None, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise CodeModeError("代码模式返回值无法序列化") from exc
    if len(encoded.encode("utf-8")) <= CODE_MODE_MAX_RESULT_BYTES:
        return json.loads(encoded)
    text = value if isinstance(value, str) else encoded
    raw = text.encode("utf-8")
    if len(raw) > CODE_MODE_MAX_RESULT_BYTES:
        text = raw[:CODE_MODE_MAX_RESULT_BYTES].decode("utf-8", errors="ignore")
    return {"text": text, "truncated": True, "max_bytes": CODE_MODE_MAX_RESULT_BYTES}


def compute_code_mode_script_timeout_ms(server_timeout_seconds: Any, configured_ms: float) -> float:
    """The script budget: the requested limit, narrowed to 30 s below the server run timeout."""
    from_server = (
        max(1000.0, float(server_timeout_seconds) * 1000.0 - 30_000.0)
        if isinstance(server_timeout_seconds, (int, float))
        and not isinstance(server_timeout_seconds, bool)
        else float("inf")
    )
    return max(1000.0, min(float(configured_ms), from_server))


def summarize_code_mode_report_args(args: Mapping[str, Any]) -> dict[str, Any]:
    encoded = json.dumps(args, ensure_ascii=False, default=str)
    if len(encoded) <= CODE_MODE_REPORT_ARGS_LIMIT:
        return dict(args)
    return {"_truncated": encoded[: CODE_MODE_REPORT_ARGS_LIMIT // 2]}


def string_list(value: Any) -> list[str]:
    """``knowledge_scopes`` and ``knowledge_docs`` arrive as a string or a list of strings."""
    if isinstance(value, list):
        return [item for item in value if isinstance(item, str)]
    return [value] if isinstance(value, str) else []


class CodeModeToolClient:
    """The three server routes code mode uses: discovery, server tool calls and sub-call reports."""

    def __init__(self, rest: Any) -> None:
        self._rest = rest

    async def list_tools(
        self,
        *,
        flow_id: str,
        session_id: str,
        client_type: str,
        client_tools: Iterable[str],
        knowledge_scopes: Iterable[str] = (),
        knowledge_docs: Iterable[str] = (),
    ) -> list[dict[str, Any]]:
        payload = await self._rest.get(
            "/api/v1/agents/client/tool/list",
            params={
                "flow_id": flow_id,
                "session_id": session_id,
                "client_type": client_type,
                "client_tools": list(client_tools),
                "knowledge_scopes": list(knowledge_scopes),
                "knowledge_docs": list(knowledge_docs),
            },
        )
        body = _record(payload, "解析代码模式工具发现响应失败")
        if _code_of(body) != 0:
            raise CodeModeError(
                "发现代码模式服务端工具失败: "
                f"{_first_text(body.get('message'), body.get('detail'), '服务端返回失败')}"
            )
        return [
            {
                "name": _tool_name(tool),
                "description": _text(tool.get("description")),
                "parameters": tool.get("parameters"),
            }
            for tool in code_mode_tool_definitions(body.get("tools"))
        ]

    async def call(
        self,
        *,
        flow_id: str,
        session_id: str,
        run_id: str,
        call_id: str,
        sub_call_id: str,
        name: str,
        arguments: Mapping[str, Any],
    ) -> Any:
        payload = await self._rest.post(
            "/api/v1/agents/client/tool/call",
            {
                "flow_id": flow_id,
                "session_id": session_id,
                "run_id": run_id,
                "call_id": call_id,
                "sub_call_id": sub_call_id,
                "name": name,
                "arguments": dict(arguments),
            },
        )
        body = _record(payload, "解析代码模式工具调用响应失败")
        if _code_of(body) != 0 or body.get("success") is False:
            detail = _first_text(body.get("error"), body.get("message"), body.get("detail"))
            raise CodeModeError(f"调用代码模式服务端工具失败: {detail or '服务端返回失败'}")
        return body.get("result")

    async def report_sub_calls(self, report: Mapping[str, Any]) -> None:
        await self._rest.post("/api/v1/agents/client/tool/sub-calls", dict(report))


def _tool_name(definition: Mapping[str, Any]) -> str:
    return _text(definition.get("name")).strip()


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _schema_suffix(parameters: Any) -> str:
    if not isinstance(parameters, (Mapping, list)):
        return ""
    encoded = json.dumps(parameters, ensure_ascii=False, separators=(",", ":"))
    if encoded in ("", "[]", "{}", "null"):
        return ""
    return f"（参数：{encoded}）"


def _record(value: Any, failure: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise CodeModeError(failure)
    return dict(value)


def _code_of(body: Mapping[str, Any]) -> int:
    code = body.get("code")
    return code if isinstance(code, int) and not isinstance(code, bool) else 0


def _first_text(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value
    return ""


__all__ = [
    "CODE_MODE_DEFAULT_TIMEOUT_SECONDS",
    "CODE_MODE_MAX_CALLS",
    "CODE_MODE_MAX_PARALLEL_CALLS",
    "CODE_MODE_MAX_RESULT_BYTES",
    "CODE_MODE_MAX_SCRIPT_BYTES",
    "CODE_MODE_REPORT_ARGS_LIMIT",
    "CODE_MODE_REPORT_ERROR_LIMIT",
    "LOCAL_TOOL_SERVER",
    "RUN_CODE_DESCRIPTION",
    "RUN_CODE_INPUT_SCHEMA",
    "RUN_CODE_TOOL_NAME",
    "CodeModeError",
    "CodeModeOverride",
    "CodeModeToolClient",
    "ScriptCallDispatcher",
    "append_code_mode_instructions",
    "build_code_mode_instructions",
    "build_script_client_tool_name",
    "code_mode_available_tools",
    "code_mode_tool_definitions",
    "compute_code_mode_script_timeout_ms",
    "filter_code_mode_direct_tools",
    "is_code_mode_direct_tool_name",
    "is_code_mode_script_forbidden_tool",
    "normalize_code_mode_result",
    "resolve_code_mode_enabled",
    "run_code_tool_definition",
    "string_list",
    "summarize_code_mode_report_args",
    "tool_definition_schema",
    "validate_code_mode_override",
]
