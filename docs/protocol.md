# 传输协议参考

协议事实以 `../taiyiflow-dev` 后端代码为准；Java SDK 是功能与可靠性参照，不代替后端协议。Python 属性使用 `snake_case`，线上 JSON 字段和协议字符串保持原样。

## 通道与端点

| 通道 | 端点/格式 |
|------|-----------|
| 对话 WebSocket | `/api/v1/run/{flow_id}/websocket` |
| SSE | `POST /api/v1/run/{flow_id}/stream` |
| 协议配置 | `GET /api/v1/config` 的 `stream_protocol` |
| Flow Metadata | `GET /api/v1/run/{flow_id}/metadata` |
| 非流式 FlowRun | `POST /api/v1/run/{flow_id}` |
| 工具结果 | `POST /api/v1/agents/client/call/result` |
| 协同 WebSocket | `/api/v1/agents/client/websocket` |
| 主体待办 | `POST /api/v1/agents/client/principals/todos` |
| 主体知会 | `POST /api/v1/agents/client/principals/notices` |
| 通知策略 | `GET`/`PUT /api/v1/agents/client/principals/{principal_id}/notification-policy` |
| 流事件封套 | `{"event": "...", "data": {...}}` |
| 消息文本 | 文本型 `data.chunk` |
| 协同封套 | `{"type": "...", "event": "...", "payload": {...}}` |

## 对话 WebSocket

- 鉴权使用 `Authorization: Bearer` 握手头（与 REST、协同 WS 一致；`__TOKEN__` query 已移除，网关与后端均无消费点）；路径段正确编码，日志必须脱敏。
- 建连后 10 秒内发送首帧。
- 首帧之后服务端不再读取对话 WS。
- 工具结果禁止通过 WS 回传，只能走 REST 结果端点。
- AUTO 协议读取 `/api/v1/config`；显式配置优先。
- 建连失败的 SSE 回退不得导致已建立执行被意外重复启动。

## 流事件

事件字符串完整包括：

| 事件 | 说明 |
|------|------|
| `message` | 文本或消息数据 |
| `heartbeat` | 心跳 |
| `error` | 错误 |
| `close` | 关闭 |
| `custom` | 自定义事件 |
| `bytes` | 字节数据 |
| `tool_call` | 工具调用 |
| `file_written` | 文件写入 |
| `client_tool` | 客户端工具 |
| `mcp_tool` | MCP 工具 |
| `built_in` | 内置工具 |

`StreamEvent.message_text` 只读取文本型 `data.chunk`，错误读取 `data.error`。不依赖本地化错误文本分支。

## 工具挂起（SUSPEND）协议

客户端工具可以回报「已受理、未完成」的挂起结果，由平台等待外部最终结果（审批投票、提供方回填或 deadline 到期）。协议权威为后端 `taiyiflow-dev` 的工具挂起结果回填与恢复实现（`b4aefdb596`）。

### 挂起回报与确认

- 工具返回 `ToolResult.suspended(call_id, result=..., response=..., deadline=...)`，reporter 载荷携带 `suspend`（wire 字段仅 `result`/`response`/`deadline`，extra=forbid）。`result` 内可声明 `correlation_id`（≤128，缺省 uuid）、`result_token`（提供方回填密钥，平台只存 sha256）、`approvers`（≤64）、`approval`（any/all/quorum 规则）与 `notify`。
- `result_token` 只出现在回报载荷本身，不落日志、事件或 Outbox 明文（沿用统一脱敏链）。
- 平台 ack 携带 `suspend:{correlation_id, deadline, notify, todo_url?}`（`ToolSuspendAck`）；挂起 ack 属瞬态确认，不入 Outbox 重放。deadline 到期由后端按失败回填，SDK 不做本地超时重报。
- 结构化错误码 `tool_call_success_required`、`invalid_suspend_payload`、`invalid_approval_rule` 为 400 类，不重试、直接死信分类。
- **非流式请求边界**：后端对非流式请求的 SUSPEND 一律降级为 error；SDK 不做本地降级，需要挂起语义时使用流式对话。

### 检查点终态三态

`agent_loop_checkpoint_created` 消息按 `pause_reason` 区分：

| `pause_reason` | 会话终态 | 语义 |
|----------------|----------|------|
| `tool_suspend` | `SUSPENDED` | 等待外部工具结果；平台在结果齐备后经协同通道 `resume_requested`（reason=`tool_results_ready`）驱动恢复 |
| `user` | `PAUSED` | 用户暂停，等待显式 `resume()`（`requires_user_resume=true` 同义） |
| `network` | 既有断线恢复路径 | 按恢复策略 attach / checkpoint resume |

close 事件不再无条件判完成；`agent_loop_waiting` 消息表示 resume 后结果未齐、再次挂起等待。`tool_call_status` 事件携带脱敏 `suspend_metadata` 与 `approval_tally`（前向兼容，经 `StreamEvent.tool_call_status` 读取）。

同一次运行的流上，`tool_suspend` 检查点的 `checkpoint_status` 可从 `waiting` 变为 `ready`（挂起的外部结果已齐备）。`ready` 检查点到达后会话不再视为挂起，流随后正常结束时落 `DONE`；没有收到 `ready` 检查点的挂起运行在流结束时仍落 `SUSPENDED`。

### attach 快照恢复语义（run_snapshot）

attach 时后端下发 `message` 事件 `data.name=run_snapshot`，携带权威执行态 `run_status` 与最新 `checkpoint`（后端 `services/agent_loop/events.py` `_run_snapshot`）。当快照证明 run 冻结在可自动续跑的检查点（`run_status=ready` 且 checkpoint `status=ready`、`requires_user_resume` 非真、`waiting_call_ids`/`uncertain_call_ids` 均空）时，attach 流随后的 `close {run_finished:true}` 只表示订阅结束（生产循环未在执行），**不代表模型已完成**：

- MANUAL：会话落 `DISCONNECTED`（可恢复），调用方可继续 `attach()` 观察或 `resume(checkpoint)` 续跑；快照中的 checkpoint id/version 已记入 `RunContext`。
- AUTO：按既有恢复链直接发现检查点并 resume。
- `resume()` / 新 start 开始后快照即被消费（`RunContext.consume_snapshot()`），恢复执行自身的终态 close 才是权威完成信号，不会再次触发快照兜底。
- 快照兜底**仅适用于 attach 模式的流**：resume 流的 `close {run_finished:true}` 一律按权威终态判 DONE，即使平台检查点列表仍返回同一 ready 检查点（列表消费滞后），也不会再次进入断开重连——否则 AUTO 恢复会陷入 resume→close→重连→resume 死循环。
- 后续 attach 收到**新的** `run_snapshot` 时会重置已消费标志：新快照是新的权威观察，取代旧快照的消费态，避免早前 resume 留下的陈旧标志把新的冻结快照误判为不可恢复。
- `run_status=running` 等非冻结快照不触发该分支，attach close 按正常完成处理。

读取入口：`StreamEvent.is_run_snapshot` / `run_status` / `snapshot_checkpoint`；判定入口：`RunContext.is_snapshot_resumable`（对齐 Java `d6aa402` D-AI2-SNAPSHOT）。

`/run/checkpoints/resumable` 只返回 `paused`/`ready` 检查点；`waiting` 不在返回集，SDK 不对 waiting 检查点发起租约恢复，也不把 waiting 视为执行丢失触发安全 start。

### 回填 / 查询 / 投票 REST

登录态操作经 `agent.suspended_tools`（`SuspendedToolCallClient`）：

| 方法 | 端点 | 说明 |
|------|------|------|
| `submit_results` | `POST /api/v1/run/sessions/{sid}/tool-results` | 幂等回填终态结果；`submission_id`≤64（缺省 uuid），同 id 同内容幂等、同 id 异内容拒绝；每项 `call_id`（配 run_id）与 `correlation_id` 二选一；`success=false` 必带 `error` |
| `list_waiting` | `GET /api/v1/run/tool-calls/waiting` | 当前用户可处理的挂起调用，limit 1–200 分页；含展示字段 `session_title`（会话无标题为 `None`）、`requester_user_id`、`requester_name`（服务端回退用户名→userid，用户不存在为 `None`）、`requester_kind`（主体类型：人账号 `desktop`，服务账号 `agentbot`——后端已由 `virtual_person` 改名，SDK 保持字符串前向兼容） |
| `get` | `GET /api/v1/run/tool-calls/{run_id}/{call_id}` | 详情含脱敏 `suspend_metadata`、`approval` 规则与 `tally`（any 模式为 `None`）；展示字段与 `list_waiting` 同一 shape |
| `decide` | `POST /api/v1/run/tool-calls/{run_id}/{call_id}/decisions` | approve/reject 投票；驳回 `comment` 必填≤2000；同人同决定幂等，改投 409 `approval_already_voted` |

### 外部系统回填入口（`agent.external_tool_results`）

外部提供方使用独立入口 `POST /api/v1/external/agent-loop/tool-results`，SDK 封装为 `agent.external_tool_results`（`ExternalToolResultClient`，包根导出；决策 Q16=A，2026-12-01 改案，对齐 Java `externalToolResults()`）。**生产访问必须走后端 BUILD.yaml 注册的后台 JWT 网关路由**（`jwt: /taiyi/backend/api`，strip-path 到 `/api`），即 `base_url` 指向 `http(s)://<网关>/taiyi/backend`，请求携带网关 JWT（`Authorization: Bearer <网关JWT>`）通过网关 jwtauth 插件；匿名请求会被网关 401 拦截，不会到达后端。`/taiyi/composer/api` 是 SSO 前端路由，不适用于外部系统后台访问。

到达后端后，业务鉴权二选一（网关 JWT 仅作传输层认证，结果令牌分支优先，后端忽略 JWT 身份）：

- 服务账号：`submit_as_service_account(...)`——凭证供应器提供服务账号网关 JWT（`iss` 为 Dashserv consumer 的凭证 key，非 username），网关 jwtauth 验签后注入 `x-app-id = consumer.username`（客户端自行携带的 `x-app-id` 头无效）；后端经 Dashserv 取 consumer 的 `app_code`，再校验 xeai 功能节点与内部应用均启用，只能处理本应用所属流程的挂起调用，异应用返回 403 `tool_call_forbidden`，consumer 无 `app_code` 返回 401（2026-12-01 真实网关闭环复验实证）；
- 结果令牌：`submit_with_result_token(..., result_token=...)`——令牌只走每请求 `X-Taiyi-Result-Token` 头（值为挂起时声明的 `result_token` 原文，按 `correlation_id` 定位调用），一次性传入，不进凭证供应器、日志、异常文本或 workspace；错误令牌返回 401 `result_token_invalid`。

凭证来源：`TaiyiAgent(external_credential=...)` 专用供应器（网关 JWT 或服号 Bearer，每次请求取新值，刷新归供应器自身，不走 agent 的 SSO 换牌链）；未配置时回退 agent 自身凭证——agent 凭证是 composer SSO token 时必须配置专用供应器，否则过不了后台 JWT 路由。无有效凭证时本地快速失败（`ConfigurationError`），不发匿名请求。

路由基址：agent 自身走 composer SSO 路由、外部回填走后台 JWT 路由时，用 `TaiyiAgent(external_base_url="https://<网关>/taiyi/backend", external_credential=...)` 为外部客户端单独指定路由基址（2026-12-01 真实网关 JWT 闭环复验实证：SSO 路由的 agent + JWT 路由的外部回填双路由组合可用）。外部客户端基址优先级为 `external_base_url` > `service_base_url`（含推导）> `base_url`：`TaiyiAgent(service_base_url=...)` 显式指定服务通道基址；未指定时由 `resolve_service_base_url` 从 `base_url` 推导——尾段 `/taiyi/composer` 替换为 `/taiyi/backend`（网关双通道约定，对齐 Java `c396989` ServiceEndpoints），非网关地址原样复用。Worker 侧对应 worker.yml `service-base-url`（见[数字员工](digital-worker.md)）。

请求体与登录态回填共享模型（`SuspendedToolResultItem` / `SuspendedToolResultSubmitResult`）；区别是 **`submission_id` 必填**（≤64，不自动生成）——外部重试必须复用同一幂等键，同 id 同内容幂等、同 id 异内容 409 `agent_loop_submit_rejected`。网关 JWT 与结果令牌均不得写入日志。

```python
agent = TaiyiAgent(
    base_url="https://gateway.example/taiyi/composer",  # agent 自身走 SSO 路由
    flow_id=os.environ["TAIYIFLOW_FLOW_ID"],
    access_token=sso_token_supplier,
    external_base_url="https://gateway.example/taiyi/backend",  # 外部回填走后台 JWT 路由
    external_credential=gateway_jwt_supplier,  # 后台 JWT 路由专用
)
result = await agent.external_tool_results.submit_with_result_token(
    [SuspendedToolResultItem(correlation_id=corr, success=True, result=payload)],
    submission_id="provider-submit-0001",  # 重试复用同一 id
    result_token=os.environ["TOOL_RESULT_TOKEN"],
)
```

## SSE

SSE 解析支持 `event:`、多行 `data:`、封套 JSON、EOF 和错误响应，并读取 `X-TaiyiFlow-Session-id`。SSE 与 WS 使用同一 `ChatRequest` 线上模型和事件语义。

## REST 与错误

- 使用 `Authorization: Bearer` 和配置的 credential headers。
- 动态 access token 每次请求读取；401 换牌后每个操作最多重试一次。
- 网关登录页（Phase 24.5）：凭证失效时部分网关对 JSON 调用直接返回 **200 + `Content-Type: text/html`** 的登录页而非 401。两种响应按凭证失效处理：JSON 调用路径（`RestClient.request()` 及其 `get`/`post`/`patch`/`delete` 等封装）收到 **2xx 但响应体不是 JSON 对象或数组**（不限于 `text/html`，空响应体除外；标量 JSON 同样视为登录页）；任意调用收到 **301/302/303/307/308 且 `Location` 的路径命中登录路径片段**（大小写不敏感的包含判断，内置 `/login`；可经 `RestClient(login_path_patterns=...)` 或 Worker 配置顶层 `login-path-patterns` 替换，声明即替换默认值，空白条目丢弃，全空回落默认）。处理方式相同：先触发一次 `on_unauthorized` 换牌并重试，重试后仍为异常（或未配置换牌回调）则抛 `ApiError(401)`，`detail` 为「凭证已失效（网关返回登录页）…」或「凭证已失效（网关重定向至登录页）…」。`get_bytes`、`stream` 等原始字节与下载路径的 2xx 响应体不做 JSON 判定（非 JSON 可能是合法产物），但登录重定向同样处理（`get_bytes` 亦触发一次换牌重试）。空响应体返回 `{}`；未命中登录路径的 3xx（如后端自身的 307 斜杠规范化）、不带 `Location` 的 3xx 与非 2xx 的 HTML 保持原状态码且不触发换牌；`request_raw`/`get_raw`/`post_raw` 不做登录重定向判定，原样返回响应。persistentToken 换牌端点（`/xeai/sso/salt`、`/xeai/sso`）返回登录页、2xx 非 JSON 或 302 时抛明确文案的 `AuthenticationError`，已存储的凭证不被清除。
- `ApiError` 保留 HTTP 状态码与结构化 `detail/code`。
- 出站模型使用线上 alias 并排除 `None`，入站模型保留合理前向兼容性。
- 空响应、上传下载、超时和连接取消按传输语义处理。

## 协同协议

协同 WS 默认关闭，启用后等待 `connection.ready`，没有 register 首帧。握手 query 的 `client-type` 取 `text`/`agentbot`/`assistant`，`capabilities` 为 `notification.v1,task.remote_task.v1,task.dialogue_subtask.v1,task.todo.v1,coordination.v1,agent_loop.resume.v1`；就绪回包可带 `principal_id`。

对话请求（WS 首帧与 FlowRun）可带 `principal_id`（会话归属主体）与 `actor_principal_id`（代办主体），缺省不发送。`/agents/client/principals/*` 不在接入凭证（`X-Taiyi-Principal-Credential`）的 REST 白名单内，SDK 对带该凭证的调用在本地拒绝。实现心跳、入站静默检测、有界重连、任务版本去重、pending-only 对账、cancel/release、session update 和踢出处理。

重连时只有平台明确 pending 且未取消的任务可自动执行；状态未知不得重放副作用。

## 协议版本与兼容性

SDK 与后端之间**没有运行时版本协商**：`/api/v1/config` 不提供 `protocol_version`，`/api/v1/version` 不提供 `sdk_min_version`（已按后端代码核实）。这两个字段需要后端配合才可能存在，SDK 侧不做承诺，也不会据此拒绝连接。

短期兼容性约定：

- SDK 0.1.x 的协议面对齐 `taiyiflow-dev` 后端 2026-11 时点的实现（Java SDK 对齐基线 `9f2ebf3`，含 license 硬限制适配）。协议事实以后端代码为准，逐项差异见下方[已知后端差异](#已知后端差异)。
- 后端出现不兼容变更（端点、事件字符串、关闭码、封套结构）时，由 SDK 更新契约 fixtures、对照测试与本页，并在 `CHANGELOG.md` 标注；升级 SDK 前先阅读变更日志（见[版本策略](versioning.md)）。
- 入站模型保留合理前向兼容性：未知事件与未知字段不会导致解析失败；出站请求字段严格校验，不静默拼错。

部署前可用服务端版本接口自查所连后端：

```python
info = await agent.probes.version()  # GET /api/v1/version，需鉴权
print(info.get("version"), info.get("main_version"))
```

返回包含 `version`、`main_version`、`package` 及授权相关的 `support`/`end` 字段；`/health` 与 `/api/health_check` 为免鉴权探针。把实际后端版本记入使用方的联调记录，作为兼容性判断依据。

## 已知后端差异

- 技能 ZIP 上传 multipart 字段为 `package_file`。
- 协同任务 REST PATCH（`ClientCollaborationTaskUpdate`）的 status 枚举不含 cancelled（仅 acknowledged/running/success/failed/offline，PATCH cancelled 返回 422）；取消终态确认的权威通道是协同 WS `task.status(status=cancelled)`（后端 `_resolve_feedback_status` 允许 cancelled）。`PlatformTaskReporter.cancelled` 已按此路由（对齐 Java `0a75f3a`）；`CollaborationTaskClient.cancelled()` REST 方法保留但后端会 422 拒绝，不要直接使用。
- 后端没有 Java `ScheduleClient.getRun()` 对应路由，Python 不提供该接口。
- persistentToken 的 `/xeai/sso` 属于外部身份服务，不在 `taiyiflow-dev` 后端仓库内。
- `SimplifiedAPIRequest` 的长期/跨会话记忆、关联会话、AgentApp、客户端技能包/指令等字段按后端模型保留。

修改协议模型、事件常量或端点时，必须同步更新契约 fixtures、对照测试和本页。
