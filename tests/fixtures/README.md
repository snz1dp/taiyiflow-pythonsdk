# Golden Fixtures

本目录存放后端协议的黄金样本（golden fixtures），供 `tests/contract/` 契约测试从文件加载，
避免协议形状散落在测试代码内联字典中。

## 文件清单

| 文件 | 内容 | 对应模型/解析入口 |
|------|------|------------------|
| `chat_request_full.json` | 对话首帧请求（覆盖全部常用 wire 字段与 alias） | `taiyiagent.models.ChatRequest` |
| `stream_events/*.json` | 11 类流式事件各一个样本（WS 信封形状 `{"event","data"}`） | `taiyiagent.models.StreamEvent` / `ToolCall.from_event` |
| `tool_call_result.json` | 工具结果回报的 ok/fail 两种 wire 形状 | `taiyiagent.models.ToolResult` |
| `collaboration_envelope.json` | 协同 WS `task.dispatch` 封套 | `taiyiagent.collaboration.models.TaskDispatch.from_payload` |
| `config_full.json` | `/api/v1/config` 完整响应（含 license 摘要） | `taiyiagent.transport.config.ServiceConfig` |

## 事实来源

样本形状以 `../taiyiflow-dev` 后端代码为准（协议权威），关键出处：

- 流式事件信封与 SSE 帧格式：`api/v1/schemas.py` 的 `StreamData`（`__str__` / `to_ws_json`）。
- `message` 文本 chunk：`processing/process.py`（`data={"chunk": ...}`）。
- `heartbeat`：`services/agent_loop/events.py`（`{"message": "keep-alive"}`）。
- `error`：`processing/process.py` 的 `_build_error_event_data`（`error`/`type`/`persisted`）。
- `close`：`services/agent_loop/events.py`（`{"run_finished": true}`）；入口失败路径为 `{}`。
- `file_written`：`services/mcp_tool/plugins_func/functions/file_operations.py` 的
  `_notify_client_file_written`（data 内还有一个冗余 `event` 字段，样本如实保留）。
- `bytes` / `tool_call` / `custom`：`processing/process.py` 与 `utils/response.py`。
- `client_tool` / `mcp_tool` / `built_in`：`services/agent_loop/events.py` 客户端执行事件。
- license 摘要：`/api/v1/config` 响应的 `license` 字段（Phase 12 契约）。

注意：Java SDK 当前没有 JSON fixture 文件，「与 Java 共享 fixture」不是本目录的前提；
两侧各自以后端代码为事实来源。

## 更新方式

后端协议变更（新增/改名/删除 wire 字段、事件字符串、封套结构）时：

1. 先在后端代码中核实新形状（不要凭前端或文档猜测）。
2. 同步修改本目录对应样本与 `tests/contract/` 断言。
3. 若涉及出站字段拼写，同步检查 `ChatRequest`（`extra="forbid"`）与相关模型 alias。
4. 在权威计划 `plans/001-python-sdk-implementation.md` 记录变更来源（后端提交范围）。

样本中的所有 ID、路径、时间均为虚构测试数据，不包含真实凭证。