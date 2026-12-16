# 传输协议参考

本页说明 SDK 与平台之间的四条通道各自承载什么、帧与字段长什么样、关闭码和错误如何解释，以及 SDK 对每种情况的处理方式。协议事实以平台后端实现为准；本页描述的是 SDK 当前实际发送与接受的内容，字段名均可在 `src/taiyiagent` 源码中找到对应位置。

页面约定：Python 属性使用 `snake_case`，线上 JSON 字段与协议字符串保持原样。本文中的表格列出的是线上字段名。

## 通道总览

| 通道 | 承载内容 | 方向 | 典型用途 |
|------|----------|------|----------|
| REST | 配置读取、会话与文件管理、执行控制（暂停/取消）、工具结果回报、挂起回填、调度与协同管理、健康与版本探针 | 请求/响应 | `agent.sessions`、`agent.suspended_tools`、`session.pause()` 等 REST 客户端 |
| 对话 WebSocket | 一次对话请求的首帧与其后的流事件 | 上行 1 帧，下行多帧 | `session.chat()` / `attach()` / `resume()` / `retry()` / `repeat()` 的默认流通道 |
| SSE | 与对话 WS 相同的流事件，经 HTTP 响应体推送 | 上行 1 次 POST，下行多帧 | 服务端 `stream_protocol=sse` 时的流通道；AUTO 模式下 WS 建连失败时的回退 |
| 协同 WebSocket | 数字员工长连接：派单、取消、通知投递、恢复请求、踢出 | 双向多帧 | `DigitalWorker` 接任务与回报状态 |

```mermaid
flowchart LR
    A["TaiyiAgent / AgentSession"] -->|"REST: 配置、执行控制、结果回报、回填"| P[(平台后端)]
    A -->|"对话 WS 或 SSE: 首帧 + 流事件"| P
    W["DigitalWorker"] -->|"协同 WS: 派单、通知、resume_requested"| P
    W -->|"REST: 任务状态、附件、待办/知会"| P
    P -->|"connection.ready / task.dispatch"| W
```

**使用者需注意**：工具结果只能经 REST 回报，不能通过对话 WS 回传；协同 WS 默认关闭，只有显式启用 `DigitalWorker` 或协同连接时才会建立。

## REST

### 基本行为

- 客户端实现为 `RestClient`，基于 `httpx`，**不自动跟随重定向**（`follow_redirects=False`），重定向由 SDK 按登录面规则自行判定（见下文「登录重定向与登录页识别」）。
- 默认请求超时 30 秒（`TaiyiAgent(timeout=...)`，Worker 对应 `execution.request-timeout`）。
- 空响应体解析为 `{}`。JSON 调用路径（`get`/`post`/`patch`/`delete`/`request`）收到的 2xx 响应体必须是 JSON，否则抛 `TransportError("Expected JSON response for ...")`；`get_bytes`/`get_raw`/`post_raw`/`stream` 返回原始字节或原始响应，不做 JSON 判定。
- 网络层失败（连接、读写超时等）抛 `TransportError`，消息形如 `REST request failed: {method} {path}`，不附加响应体。

### 鉴权

| 凭证 | 载体 | 说明 |
|------|------|------|
| API Key / JWT / persistentToken 换牌结果 | `Authorization: Bearer <token>` | 每次请求动态读取最新令牌；令牌为空时不发送该头 |
| 额外凭证头 | `credential_headers`（构造参数） | 原样附加到每个请求；其中显式的 `Authorization` 优先于 SDK 生成的 Bearer 头 |
| 接入凭证（主体级） | `X-Taiyi-Principal-Credential: tyac-...` | 仅 Worker 支持，叠加在账号凭证之上；`/api/v1/agents/client/principals/*` 不在其白名单内，带该凭证的此类调用在本地拒绝 |
| 外部回填结果令牌 | `X-Taiyi-Result-Token` | 仅外部系统回填入口使用，按 `correlation_id` 定位挂起调用 |
| 网关 JWT | `Authorization: Bearer` | 外部回填走后台 JWT 网关路由时使用，由专用凭证供应器提供 |

persistentToken 换牌：先 `GET /xeai/sso/salt` 取盐，再以表单 `POST /xeai/sso`（字段 `persistent_token`、`salt_ticket`、`sign`、`alg=SHA-256`）换取登录态；换牌基址由 `auth-base-url` 指定（Worker 配置，须写到 `/xeai`，SDK 只在其后拼接上述路径），未指定时使用 `base_url` 源站下的 `/xeai`。该组端点属于外部身份服务。

### 主要端点

下表按用途分组，列出 SDK 实际访问的路径；各客户端的完整方法见 [智能体与会话](agent-and-session.md#rest-能力面)。

| 分组 | 方法与路径 | SDK 入口 |
|------|-----------|----------|
| 服务配置 | `GET /api/v1/config`（含 `stream_protocol`、`default_flow_id`、license 摘要） | `agent.get_service_config()` |
| 服务版本 | `GET /api/v1/version`（`version`、`main_version`、`package`、授权 `support`/`end`） | `agent.probes.version()` |
| 健康探针 | `GET /health`、`GET /api/health_check`（需登录态，匿名访问被网关拦截为 302/401） | `agent.probes` |
| 会话标识 | `GET /api/v1/session_id` | `agent.session_api.create_session_id()` |
| Flow 元数据 | `GET /api/v1/run/{flow_id}/metadata` | `agent.flow_metadata_api` |
| 流式对话 | `POST /api/v1/run/{flow_id}/stream`（SSE） | `stream_protocol="sse"` 或 AUTO 回退 |
| 对话 WS | `GET /api/v1/run/{flow_id}/websocket`（Upgrade） | `stream_protocol="websocket"` 或 AUTO 首选 |
| 非流式执行 | `POST /api/v1/run/{flow_id}`（`async:false`） | `FlowRunClient`（包根导出；媒体理解等内置插件在内部使用，`TaiyiAgent` 未将其作为属性暴露） |
| 异步执行 | `POST /api/v1/run/{flow_id}`（`async:true`，期望 202 与 `task_id`）；`GET /api/v1/run/tasks/{task_id}`；`POST /api/v1/run/tasks/{task_id}/cancel`（期望 202） | 同上：`FlowRunClient.submit_async()` / `poll()` / `cancel()` / `await_task()` |
| 执行控制 | `POST /api/v1/run/sessions/{session_id}/pause`、`POST /api/v1/run/sessions/{session_id}/cancel` | `session.pause()` / `session.cancel()` |
| 可续跑检查点 | `GET /api/v1/run/checkpoints/resumable` | `agent.execution.list_resumable()`；`session.resume()` 与恢复流程在内部调用 |
| 恢复通知回执 | `POST /api/v1/run/checkpoints/{checkpoint_id}/resume-notification-ack` | Worker 内部使用，REST 失败时回退协同 WS 帧 |
| 工具结果回报 | `POST /api/v1/agents/client/call/result` | 工具链末端 reporter |
| 挂起结果回填 | `POST /api/v1/run/sessions/{session_id}/tool-results` | `agent.suspended_tools.submit_results()` |
| 挂起调用查询/投票 | `GET /api/v1/run/tool-calls/waiting`、`GET /api/v1/run/tool-calls/{run_id}/{call_id}`、`POST /api/v1/run/tool-calls/{run_id}/{call_id}/decisions` | `agent.suspended_tools.list_waiting()` / `get()` / `decide()` |
| 外部系统回填 | `POST /api/v1/external/agent-loop/tool-results` | `agent.external_tool_results` |
| 文件 | `POST /api/v1/agents/upload/{flow_id}`、`GET /api/v1/agents/download/{flow_id}/{session_id}` | `agent.files` |
| 模型 / 会话分组 / 技能 / 记忆 | `/api/v1/agents/flows/{flow_id}/models`、`/api/v1/agents/session-groups`、`/api/v1/agents/skills`、`/api/v1/agents/memories` | `agent.models` 等 |
| 调度 / 协同任务 | `/api/v1/agents/client/schedules`、`/api/v1/agents/client/collaborations` | `agent.schedules`、`agent.collaboration_tasks` |
| 通知 | `GET /api/v1/client/notifications/recent`、`POST /api/v1/client/notifications/{id}/read` | `agent.notifications` |
| 主体待办与知会 | `POST /api/v1/agents/client/principals/todos`、`POST /api/v1/agents/client/principals/notices`、`GET`/`PUT /api/v1/agents/client/principals/{principal_id}/notification-policy` | `DigitalWorker.dispatch_todo()` / `send_notice()` / `notification_policy()` |
| 配额与积分 | `GET /api/v1/quotas/usage/current`、`POST /api/v1/quotas/check`、`GET /api/v1/credits/balance`、`POST /api/v1/credits/check` | `agent.quota_credits` |
| MCP 服务端 / Agent 应用 / 插件 | `/api/v1/agents/mcp/servers`、`/api/v1/agents/agent-apps`、`/api/v1/agents/plugins` | `agent.mcp_servers`、`agent.agent_apps`、`agent.agent_plugins` |

**路由基址**：经 Dashserv 网关部署时，前端 SSO 路由为 `/taiyi/composer`，后台 JWT 路由为 `/taiyi/backend`。`TaiyiAgent(service_base_url=...)` 显式指定服务通道基址；未指定时 SDK 从 `base_url` 推导——尾段 `/taiyi/composer` 替换为 `/taiyi/backend`，其他地址原样复用。外部回填客户端基址优先级为 `external_base_url` > `service_base_url`（含推导）> `base_url`。

### 执行控制请求

暂停与取消都由 SDK 调用服务端完成，`interrupt()` 只取消本地资源、不通知平台。

| 操作 | 请求体 | 说明 |
|------|--------|------|
| `POST .../pause` | `{"run_id", "request_id", "client_id", "device_id"?}` | 请求服务端在下一个安全点暂停；SDK 只在 `connecting`/`streaming`/`tool_calling` 状态下发起，其余状态抛 `SessionConflictError` |
| `POST .../cancel` | `{"run_id", "request_id"}` | 取消当前执行，以关闭码 1000 结束流 |

四种后续入口对应的 `execution_mode` 与语义：

| 入口 | `execution_mode` | 是否创建新执行 | 定位字段 |
|------|------------------|----------------|----------|
| `attach()` | `attach` | 否 | `run_id`、`after_event_id` |
| `resume(checkpoint)` | `resume` | 否（续跑既有 run） | `checkpoint_id`、`checkpoint_version` |
| `retry()` | `start` | 是 | 沿用会话，重新发送输入 |
| `repeat()` | `start` | 是 | 沿用会话，重放原输入 |

`retry()` 在服务端已持久化本次输入时发送固定文本「请继续完成上面的任务」，否则重发原输入；两者都要求会话处于 `done`/`error`/`cancelled`/`disconnected`/`interrupted` 之一，`repeat()` 遇到 `paused`/`suspended` 会话会先 `cancel()` 再重放。恢复策略、检查点租约与 Outbox 的完整说明见 [执行控制与恢复](execution-control.md)。

### 登录重定向与登录页识别

凭证失效时，部分网关不返回 401，而是返回登录页或重定向。SDK 把下列两种响应视同 401：

| 响应形态 | 判定条件 |
|----------|----------|
| 2xx 登录页 | 仅 JSON 调用路径；响应体非空，且不是 JSON 对象（`{` 开头）或数组（`[` 开头）——`text/html` 登录页、纯文本与标量 JSON（如 `"..."`、`123`）均命中；空响应体不命中 |
| 登录重定向 | 状态码为 301/302/303/307/308，且 `Location` 解析后的路径（转小写）包含登录路径片段；默认片段只有 `/login` |

处理方式：先触发一次 `on_unauthorized` 回调换牌并重试原请求；重试后仍是上述形态，或未配置回调，则抛 `ApiError(status_code=401)`，`detail` 为「凭证已失效（网关返回登录页）…」或「凭证已失效（网关重定向至登录页）…」。

不命中的情况保持原始状态码且不触发换牌：未指向登录路径的 3xx（如后端对缺少尾斜杠路径的 307 规范化）、不带 `Location` 的 3xx、非 2xx 的 HTML 响应。`request_raw`/`get_raw`/`post_raw` 不做登录重定向判定，原样返回响应。

登录路径片段可替换：Worker 在 `worker.yml` 顶层配置 `login-path-patterns`（列表，声明即替换默认值，空白条目丢弃，全部为空时回落 `/login`）；`DigitalWorker(login_path_patterns=...)` 与 `RestClient(login_path_patterns=...)` 提供同一参数。`TaiyiAgent` 构造时**不传递**该参数，因此直接使用 `TaiyiAgent` 时只识别内置的 `/login`。

### 错误结构

非 2xx 响应抛 `ApiError`，保留以下字段，使用方应据此分支，不要依赖本地化错误文本：

| 字段 | 来源 | 说明 |
|------|------|------|
| `status_code` | HTTP 状态码 | 例如 400、401、403、409、422 |
| `detail` | 响应体 JSON 的 `detail` 字段；无该键时为整个 JSON 对象；非 JSON 时为正文前 4096 字符 | 后端的结构化错误描述，可能是字符串或对象 |
| `detail_code` | `detail` 为对象时的 `code` 字段 | 例如 `tool_call_forbidden`、`result_token_invalid`、`approval_already_voted` |
| `error_code` | 响应头 `x-taiyiflow-error-code` | 网关或后端附加的稳定错误码 |
| `method` / `path` | 请求信息 | 异常消息为 `REST error {status} for {method} {path}` |

授权相关的 403 会被归一为 `LicenseExpiredError`（`detail` 精确等于「产品服务授权已到期，请联系厂商购买授权」）或 `LicenseError`（「产品服务授权尚未生效，请核对授权开始时间」），详见 [执行控制与恢复](execution-control.md#license-授权硬限制)。

## 对话 WebSocket

### 建连与首帧

- URL：`{ws|wss}://{host}{base_path}/api/v1/run/{flow_id}/websocket`，`flow_id` 按路径段整体编码。
- 握手头：`credential_headers` 与 `Authorization: Bearer <token>`（每次连接动态取令牌；`credential_headers` 中显式的 `Authorization` 优先；令牌为空则不发该头）。握手 URL **不再携带** `__TOKEN__` query。
- 连接建立后 SDK 立即发送唯一一帧上行消息，即 `ChatRequest` 的线上 JSON。服务端在连接后等待首帧的时限为 10 秒，超时或首帧非法以关闭码 4002 关闭；首帧之后服务端不再读取该连接。
- 下行帧必须是文本帧，内容为事件封套 JSON；二进制帧被忽略。无法解析的事件抛 `ProtocolError("Failed to parse WebSocket stream event")`。
- 建连失败抛 `StreamConnectionError`；连接被关闭抛 `StreamClosedError`，带 `close_code`。

首帧主要字段（`ChatRequest.to_wire()`，出站未声明的字段会报错，不会静默拼错）：

| 字段 | 说明 |
|------|------|
| `input_value` | 用户输入；`attach`/`resume` 时可省略 |
| `session_id` | 会话标识，省略时由服务端创建并在事件中返回 |
| `flow_id` | Flow 标识 |
| `run_id` / `execution_attempt_id` | 执行标识与尝试序号 |
| `execution_mode` | `start`（缺省）/ `attach` / `resume` |
| `checkpoint_id` / `checkpoint_version` | `resume` 时的检查点定位 |
| `after_event_id` | `attach` 时从该事件之后续读 |
| `subscription_id` / `submission_id` / `message_id` | 订阅、提交与消息标识 |
| `tool_results` | 随请求携带的工具结果 |
| `tweaks` / `model` / `reasoning` | 运行参数覆盖、模型 key、推理开关 |
| `input_files` | 输入附件 |
| `request_type` | 含 `parent_id` 等请求类型信息 |
| `async` | 是否异步执行 |
| `client_id` / `device_id` / `client_type` | 客户端身份；`client_type` 取 `web`/`device`/`cli`/`desktop` |
| `principal_id` / `actor_principal_id` | 会话归属主体与代办主体，缺省不发送 |
| `client_mcp_servers` / `client_skill_packages` / `client_instructions` | 客户端 MCP、技能包与指令目录声明 |

### 事件封套与 11 类事件

每个下行帧的封套为：

```json
{"event": "message", "data": {"chunk": {"type": "text", "content": "..."}}}
```

| 事件字符串 | 含义 | SDK 侧读取入口与处理 |
|------------|------|----------------------|
| `message` | 模型输出与命名控制消息。文本只从文本型 `data.chunk` 提取；`data.name` 标识 `run_snapshot`、`agent_loop_checkpoint_created`、`agent_loop_waiting`、`agent_loop_network_freeze_requested` 等控制消息 | `StreamEvent.message_text`、`message_name`、`is_run_snapshot`、`is_checkpoint_created` 等 |
| `heartbeat` | 保活 | 缺省投递给消费者；事件队列满时优先丢弃一个心跳（`StreamEvent.is_heartbeat` 可过滤），同时刷新空闲看门狗 |
| `error` | 执行错误，`data.error` 为文案、`data.type` 为错误类型；`type=license_expired` 抛 `LicenseExpiredError`，其余抛 `ProtocolError("Agent error: ...")` | `StreamEvent.error_message` / `error_type` |
| `close` | 流结束，`data.run_finished` 表示运行是否真正完成；服务端优雅停机时可先收到网络冻结请求 | 决定会话落 `DONE`、`SUSPENDED`、`PAUSED` 或进入恢复，见 [执行控制与恢复](execution-control.md) |
| `custom` | 后端自定义事件 | 原样投递 |
| `bytes` | 二进制数据（以文本帧承载） | 原样投递 |
| `tool_call` | 平台侧工具调用通知 | SDK 不自动执行，原样投递；`StreamEvent.is_tool` 对其为真 |
| `file_written` | 平台侧文件写入通知 | 原样投递 |
| `client_tool` | 客户端工具调用 | 进入工具链 `Permission -> before -> takeover 或插件 -> after -> REST 回报`；`ToolCall.from_event` 读取 `data.function` 或 `data.command` 的 `id`/`name`/`arguments` |
| `mcp_tool` | 客户端 MCP 工具调用 | 同 `client_tool`，走同一权限、Hook、并发与回报链 |
| `built_in` | 内置工具调用 | 同 `client_tool`；缺少名称时按 `shell_exec` 处理 |

命名控制消息要点（完整语义见 [执行控制与恢复](execution-control.md)）：

| `data.name` | 关键字段 | SDK 行为 |
|-------------|----------|----------|
| `agent_loop_checkpoint_created` | `pause_reason`（`user`/`tool_suspend`/`network`）、`checkpoint_id`、`checkpoint_version`、`checkpoint_status`（`waiting`/`ready`/`paused`） | `user` → 会话落 `PAUSED`；`tool_suspend` → 置挂起标志，收到 `ready` 后复位；`network` → 走断线恢复 |
| `agent_loop_waiting` | 结果未齐 | resume 后再次等待，不判完成 |
| `agent_loop_network_freeze_requested` | `retry_after` | 优先于其后的 `close {run_finished:true}`，按可恢复断线处理 |
| `run_snapshot` | `run_status`、`checkpoint` | attach 时的权威执行态快照；`ready` 且检查点可续跑时，随后的 close 不判完成 |
| `tool_call_status` | `suspend_metadata`、`approval_tally` | 经 `StreamEvent.tool_call_status` 读取 |

### 关闭码

| 关闭码 | 含义 | SDK 应对 |
|--------|------|----------|
| 1000 | 正常关闭 | 结合是否收到 `close` 事件判定完成或进入恢复 |
| 1012 | 服务端重启/排空 | 视为可恢复断线：MANUAL 下会话落 `DISCONNECTED`，AUTO 下按恢复策略处理，退避下限取服务端 `retry_after` |
| 4000 | WS 端点路径非法 | 不恢复；核对 `base_url` 与 `flow_id` |
| 4001 | 鉴权失败 | 不恢复；核对凭证，见[故障排查](troubleshooting.md#rest-401-凭证错误、登录页与登录重定向) |
| 4002 | 首帧超时或请求非法 | 不恢复；核对首帧字段 |
| 4003 | 权限、配额、license 或模型 key 被拒 | 不恢复、不重试；按授权文案归一为 `LicenseExpiredError`，否则 `StreamClosedError` |
| 4004 | Flow 不存在或不可用 | 不恢复；核对 `flow_id` 或 `/api/v1/config` 的默认 Flow |
| 4009 | 会话执行冲突（同一会话已有活跃执行） | 不自动恢复；抛 `StreamClosedError`，由调用方决定 `attach`、等待或换会话 |

**为什么这样设计**：4000–4009 类关闭码都表示「重试同样的请求不会成功」，自动重连只会放大问题，因此 SDK 把它们归为不可恢复；1012 是服务端有意排空，属于可恢复断线。

## SSE

- 请求：`POST /api/v1/run/{flow_id}/stream`，请求头 `Accept: text/event-stream`，请求体与对话 WS 首帧相同（`ChatRequest.to_wire()`）。
- 响应头 `X-TaiyiFlow-Session-id` 用于回填会话标识。
- 解析规则：`event:` 行指定事件名，多行 `data:` 以换行拼接后解析为 JSON，`:` 开头的注释行忽略，空行触发一次事件分发，流结束时补发未分发的事件。有 `event:` 行时直接构造 `StreamEvent(event, data)`；否则按对话 WS 的封套格式解析。
- 解析失败抛 `ProtocolError("Failed to parse SSE stream event")`。事件语义与对话 WS 完全相同。

### 协议选择

| `stream_protocol` | 行为 |
|-------------------|------|
| `"websocket"` | 只用对话 WS，建连失败直接抛 `StreamConnectionError`，不回退 |
| `"sse"` | 只用 SSE |
| `"auto"`（缺省） | 读取 `GET /api/v1/config` 的 `stream_protocol`（`sse`/`websocket`，不区分大小写）并缓存结果；读取失败或取值未知时记录警告并回退到 WebSocket；WS 建连失败（仅 `StreamConnectionError`）时回退 SSE |

显式配置优先于服务端配置。缓存结果在恢复流程中会重新读取（`agent.get_service_config(refresh=True)`）。回退只发生在建连阶段，不会对已建立的执行重复发起启动。

## 工具结果回报与挂起

### 结果回报

工具执行完毕后，SDK 向 `POST /api/v1/agents/client/call/result` 发送：

| 字段 | 说明 |
|------|------|
| `flow_id` / `session_id` / `message_id` / `run_id` | 定位信息，取自工具调用事件的上下文 |
| `call_id` | 工具调用标识 |
| `success` | `true`/`false`；未设置且非挂起结果时，本地抛 `ToolExecutionError`，不发送 |
| `result` | 成功时的结果内容 |
| `error_message` | 失败时的错误说明 |
| `suspend` | 仅挂起结果携带，此时不发送 `success`/`result`/`error_message` |

回报失败时的处理：HTTP 400 且错误码为 `tool_call_paused`/`tool_call_cancelled` 时丢弃结果（运行已不再等待）；401/403/408/429/5xx 与网络错误进入 Outbox 重试（最多 3 次，指数退避，单次等待上限 300 秒）；其他 400（`tool_call_success_required`、`invalid_suspend_payload`、`invalid_approval_rule`）直接归为死信。补传只重发结果，不重新执行工具，见 [执行控制与恢复](execution-control.md)。

### 挂起结果

客户端工具可回报「已受理、未完成」，由平台等待外部最终结果：

- 工具返回 `ToolResult.suspended(call_id, result=..., response=..., deadline=...)`，`suspend` 的线上字段仅 `result`/`response`/`deadline`。`result` 内可声明 `correlation_id`（≤128，缺省自动生成）、`result_token`（提供方回填密钥，平台只保存摘要）、`approvers`（≤64）与 `approval`（any/all/quorum）规则和 `notify`。
- 平台确认中带 `suspend.correlation_id`、`deadline`、`notify`、可选 `todo_url`。deadline 到期由后端按失败回填，SDK 不做本地超时重报。
- 非流式执行（`FlowRunClient`）不支持挂起，后端会按失败处理；需要挂起语义时使用流式对话。
- 挂起运行的会话状态为 `SUSPENDED`；结果齐备后平台经协同通道下发 `agent_loop.resume_requested`（reason 为 `tool_results_ready`），Worker 据此恢复。

### 回填、查询与投票

| 方法 | 端点 | 约束 |
|------|------|------|
| `agent.suspended_tools.submit_results()` | `POST /api/v1/run/sessions/{session_id}/tool-results` | `submission_id` ≤64（缺省自动生成），同 id 同内容幂等、同 id 不同内容被拒绝；每项以 `call_id`（配 `run_id`）或 `correlation_id` 二选一定位；`success=false` 必须带 `error` |
| `agent.suspended_tools.list_waiting()` | `GET /api/v1/run/tool-calls/waiting` | `limit` 1–200，`offset` 分页；返回 `session_title`、`requester_user_id`、`requester_name`、`requester_kind`（人账号 `desktop`、服务账号 `agentbot`）等展示字段 |
| `agent.suspended_tools.get()` | `GET /api/v1/run/tool-calls/{run_id}/{call_id}` | 返回脱敏的 `suspend_metadata`、`approval` 规则与 `tally` |
| `agent.suspended_tools.decide()` | `POST /api/v1/run/tool-calls/{run_id}/{call_id}/decisions` | `decision` 为 approve/reject；驳回必须带 `comment`（≤2000）；同人同决定幂等，改投返回 409 `approval_already_voted` |

外部系统回填使用独立入口 `POST /api/v1/external/agent-loop/tool-results`，封装为 `agent.external_tool_results`：

- 经网关部署时，该入口必须走后台 JWT 路由（`base_url` 形如 `https://<网关>/taiyi/backend`），请求携带网关 JWT；`/taiyi/composer` 是前端 SSO 路由，不适用于后台访问。
- 业务鉴权二选一：`submit_as_service_account(...)`（服务账号，只能处理本应用所属流程的挂起调用，越权返回 403 `tool_call_forbidden`）或 `submit_with_result_token(..., result_token=...)`（结果令牌，经 `X-Taiyi-Result-Token` 头逐请求传入，错误令牌返回 401 `result_token_invalid`）。
- `submission_id` 为必填，重试时复用同一值。
- 未配置任何凭证时本地抛 `ConfigurationError`，不发送匿名请求。

```python
agent = TaiyiAgent(
    base_url="https://gateway.example/taiyi/composer",
    flow_id=os.environ["TAIYIFLOW_FLOW_ID"],
    access_token=sso_token_supplier,
    external_base_url="https://gateway.example/taiyi/backend",
    external_credential=gateway_jwt_supplier,
)
result = await agent.external_tool_results.submit_with_result_token(
    [SuspendedToolResultItem(correlation_id=correlation_id, success=True, result=payload)],
    submission_id="provider-submit-0001",
    result_token=os.environ["TOOL_RESULT_TOKEN"],
)
```

## 协同 WebSocket

- URL：`{ws|wss}://{host}{base_path}/api/v1/agents/client/websocket`，鉴权同样使用 `Authorization: Bearer` 握手头，不带 `__TOKEN__` query。
- 握手 query：`client-id`、`device-id`、`connection-role`、`device-type=python`、`client-type`、`instance-id`、`device-name`；仅 worker 角色附带 `capabilities`（`notification.v1,task.remote_task.v1,task.dialogue_subtask.v1,task.todo.v1,coordination.v1,agent_loop.resume.v1`）。
- `client-type` 取 `text`/`agentbot`/`assistant`。Worker 使用 API Key 或 JWT 时缺省为 `agentbot`，可在 `worker.yml` 顶层 `collaboration-client-type` 覆盖。
- **没有上行首帧**：连接后等待服务端 `connection.ready`（可携带 `principal_id`），在 `execution.connect-timeout`（默认 15 秒）内未就绪则连接失败。
- 封套：`{"type": "collaboration" | "primary_cli", "event": "...", "payload": {...}}`，出入站同构。
- 心跳 30 秒；入站静默 90 秒时 SDK 以 1012 主动关闭并重连；重连间隔从 5 秒起指数增长至 60 秒并带抖动。

主要下行事件：

| 事件 | 含义 |
|------|------|
| `connection.ready` / `connection.kicked` / `connection.error` | 就绪、被踢出（同 workerId 新实例接入）、连接错误 |
| `connection.ping` | 服务端探活，SDK 回 `connection.pong` |
| `task.dispatch` / `task.cancel` | 协同任务派发与取消 |
| `primary_task.dispatch` | 主终端 CLI 任务派发 |
| `schedule_task.dispatch` / `schedule_task.cancel` | 调度任务派发与取消 |
| `tasks.recent` / `schedule_runs.recent` | 重连后的近期任务对账 |
| `notification.deliver` / `notification.recent` / `notification.read_sync` | 通知投递、补投与已读同步（后者显式忽略） |
| `agent_loop.resume_requested` / `agent_loop.checkpoint_state` / `agent_loop.origin_available` | 恢复请求、检查点状态、源执行可用通知 |
| `release.push` | 平台版本发布通知 |
| `agent_loop.persistence_activate` / `agent_loop.persistence_active` / `agent_loop.event` | CLI 隧道事件，SDK 记录调试日志后忽略 |

主要上行事件：`task.status`（任务状态；`cancelled` 终态只能经此通道确认，REST 状态更新接口对 `cancelled` 返回 422）、`task.ack`、`task.result`、`task.error`、`notification.ack`、`notification.read`、`notification.fetch_recent`、`connection.pong`、`agent_loop.resume_notification_ack`（REST 优先，失败才走 WS 帧）。未识别的事件以调试日志记录，不报错。详见 [数字员工](digital-worker.md) 与 [协同连接与定时任务](collaboration.md)。

```mermaid
sequenceDiagram
    participant W as "DigitalWorker"
    participant P as "平台"
    W->>P: "协同 WS 握手（Bearer 头 + query）"
    P-->>W: "connection.ready"
    P->>W: "task.dispatch"
    W->>P: "task.status(running)"
    W->>W: "执行任务"
    W->>P: "task.status(success / failed)"
    P->>W: "agent_loop.resume_requested"
    W->>P: "POST resume-notification-ack（REST，失败回退 WS）"
```

## 协议版本与兼容性

SDK 与后端之间没有运行时版本协商：`/api/v1/config` 不提供协议版本字段，`/api/v1/version` 不提供最低 SDK 版本字段。兼容性依靠以下约定维持：

- 入站模型允许未知字段，未知事件与未知字段不会导致解析失败；出站请求模型禁止未声明字段。
- 后端出现不兼容变更（端点、事件字符串、关闭码、封套结构）时，SDK 会同步更新契约测试与本页，并在 `CHANGELOG.md` 中标注破坏性变更；升级前先阅读变更日志。
- 部署前可用版本接口自查所连后端，并把结果记入联调记录：

```python
info = await agent.probes.version()  # GET /api/v1/version，需鉴权
print(info.get("version"), info.get("main_version"))
```

已知与后端实现相关的差异：

- 技能 ZIP 上传的 multipart 字段名为 `package_file`。
- 协同任务的 REST 状态更新不接受 `cancelled`（仅 `acknowledged`/`running`/`success`/`failed`/`offline`，传 `cancelled` 返回 422）；取消终态经协同 WS 的 `task.status` 确认。`CollaborationTaskClient.cancelled()` 保留但不要直接调用。
- 平台没有调度任务单个运行记录的查询路由，SDK 不提供该接口。
- persistentToken 换牌端点属于外部身份服务，不在平台后端仓库内。
