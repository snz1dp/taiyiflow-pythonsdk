# 协同插件

`CollaborationPlugin` 提供底层协同 WebSocket。它默认不启动，只有显式调用 `await collaboration.start()` 后才建立被动连接。

## 生命周期

```python
from taiyiagent import CollaborationPlugin

collaboration = CollaborationPlugin(
    base_url="https://your-platform.example.com",
    api_key="your-api-key",
    client_id="client-1",
    device_id="device-1",
)

collaboration.on_task_dispatch(handle_task)
collaboration.on_task_cancel(handle_cancel)
collaboration.on_task_snapshot(handle_snapshot)

await collaboration.start()
try:
    ...
finally:
    await collaboration.aclose()
```

生产代码应从环境变量或安全配置读取密钥。

## 回调

| 方法 | 用途 |
|------|------|
| `on_task` / `on_task_dispatch` | 任务下发；两种形式二选一 |
| `on_task_cancel` | 取消任务 |
| `on_task_snapshot` | 重连任务快照对账 |
| `on_release` | release push |
| `on_connection_ready` | 连接 ready |
| `on_kicked` | 被平台踢出 |
| `on_connection_error` | `connection.error` 拒绝（收到 `TransportError`；`license_terminal_limit` 为 `LicenseTerminalLimitError` 并停止重连） |
| `on_notification` | 平台通知投递（`notification.deliver` / `notification.recent`） |
| `on_resume_requested` | 平台驱动的 checkpoint 恢复请求（`agent_loop.resume_requested`） |
| `on_checkpoint_state` | checkpoint 版本状态观察 |
| `on_origin_available` | 源执行可用观察 |

协同封套为 `{type, event, payload}`，握手传 client/device/instance 信息并等待 `connection.ready`，没有额外 register 首帧。

握手 query 另带 `device-name`：取 `identity.device-name`，留空时取主机名（截断到 64 字符，取不到主机名时为 `python-worker`）。

握手 query 的 `client-type` 取 `CollaborationPlugin(client_type=...)`（`text`/`agentbot`/`assistant`，缺省 `text`）；`DigitalWorker` 按认证形态推导该值，规则见[协同主体与待办](digital-worker.md#协同主体与待办)。`capabilities` 固定为 `notification.v1,task.remote_task.v1,task.dialogue_subtask.v1,task.todo.v1,coordination.v1,agent_loop.resume.v1`。`connection.ready` 回包中的 `principal_id` 保存在连接上（`collaboration.principal_id`），回包不带该字段时保留上一次的值。

`release.push` 收而不报：事件被接收但不主动回报，未注册 `on_release` 时静默忽略；版本升级由部署发布链路负责，SDK 不实现自我升级。

## 连接诊断

就绪超时的异常文案为 `Collaboration connection was not ready before timeout`；期间发生过连接失败时追加 `(last connection error: <摘要>; check worker credentials)`。摘要只含异常类名与 HTTP 状态码（沿异常 cause 链取到的第一个 3 位状态码），不含异常消息、URL 与凭证。

## 重连与任务对账

插件实现心跳、入站静默检测、有界重连、任务版本去重、cancel/release 和 SchedulePlugin。重连快照中：

- 平台明确 pending 且未取消的任务才可由 Worker 自动进入 handler。
- dispatched、acknowledged、running 等状态只对账，不重放。
- 已取消或重复版本不得再次执行。
- 平台不可达或状态未知时保持不确定，不猜测成功或失败。

补投使用偏移量分页（对齐 Java `fd540d3` 之后的后端契约，2026-12-11 Phase 24.2）：`connection.ready` 后 Worker 角色依次发送 `tasks.fetch_recent` 与 `schedule_runs.fetch_recent`（`{limit: 20, offset}`），按返回的 `offset` 续拉。停止条件：空页；返回带 `total` 时 `offset + 本页条数 >= total`；不带 `total` 时本页不满一页。**每次连接每个事件最多续拉 50 页**（Java 不设上限；此后端若持续返回满页，Python 在此停止而不是无限循环，剩余任务由下一次重连继续补投）。响应中的 `next_cursor` 已不再被后端返回，不再消费。

大多数常驻数字员工应直接使用 [DigitalWorker](digital-worker.md)，而不是自行重组任务状态机。

## 取消终态确认（REST feedback 优先，WS 兜底）

非 schedule 任务的 cancelled 终态确认先走 REST `POST /api/v1/agents/client/collaborations/{task_id}/feedback`（对齐 Java `f85c875`/`8ec6e70`），失败时回落协同 WS `task.status(status=cancelled)`（Java `0a75f3a` D-AI4-CANCEL）。后端 REST PATCH 的 status 枚举不含 cancelled（仅 acknowledged/running/success/failed/offline），PATCH cancelled 会被 422 拒绝；feedback 接口与 WS 通道由后端同一口径允许 cancelled。

REST 请求体为 `{"event": "status", "status": "cancelled", "client_id", "device_id", "status_payload": {"cancel_request_id"}, "expected_version"}`（`client_id`、`device_id` 必带，取 Worker 启动时解析出的终端标识）。调用后重读快照，状态为 cancelled 即完成；接口返回 409 以外的错误（如 403）或受理后快照未流转为 cancelled 时回落 WS。两条通道都不可用时抛异常，进入 `REPORT_UNKNOWN` 补偿。

REST 通道由 `PlatformTaskReporter` 内部调用，无需应用代码参与；WS 兜底通道的调用如下：

```python
await collaboration.send_task_status(
    task_id, "cancelled", expected_version, {"cancel_request_id": cancel_request_id}
)
```

- `send_task_status` 在 WS socket 缺失时抛 `TransportError`（终态确认必须可送达，不静默返回 `False`），调用方据此进入补偿路径；以 socket 存在性为准，与封套实际投递条件一致。
- `DigitalWorker` 构造期为默认 `PlatformTaskReporter` 接线 WS 发送器（`set_cancelled_status_sender`），启动时登记终端标识（`set_cancelled_feedback_identity`）；未登记标识时只走 WS。默认回报器使用 Worker 的 REST 客户端，令牌过期时 401 触发一次换牌重试（不回落 WS）；feedback 的 409 会重读一次快照后用新版本重试，再次 409 则抛出。
- 两条通道共同遵守：先 REST 只读快照幂等短路（平台已 cancelled 且 `cancel_request_id` 一致不重发；判定以快照顶层 `cancel_request_id` 为准，顶层缺失或为空串时回退 `status_payload.cancel_request_id`）；通道不可用时抛异常，TaskExecutor 记 `REPORT_UNKNOWN`，`connection.ready` 后由 `flush_unknown_reports()` 补传，绝不静默丢弃。
- schedule 运行的取消与终态回报同样走协同 WS，见[定时任务](#定时任务)。

### 平台取消定时任务（schedule_task.cancel）

平台取消正在执行的定时运行时下发 `schedule_task.cancel`（`schedule_id`、`run_record_id`、`cancel_request_id`、`cancel_requested_at`）。`CollaborationPlugin.on_schedule_cancel(handler)` 接收 `ScheduleCancel`；`DigitalWorker` 已接线到 `TaskExecutor.schedule_cancel`：

- 以 `run_record_id` 为取消锚点（定时运行没有 task id）。取消先于派发到达时暂存，派发到达后被拒绝启动。
- 同一 `cancel_request_id` 重复到达幂等；运行已终态时返回 `False`。缺 `run_record_id` 的取消丢弃并告警。
- 重连后 `schedule_runs.recent` 回放未完成的取消，按 `cancel_request_id` 去重（有界 LRU 1000）。
- Worker 停止时 `cancel_all` 现在同时取消在途的 schedule 运行（此前显式跳过）。

## 通知（notification.v1）

入站 `notification.deliver` 按 `delivery_id` 去重（有界 LRU 1000），分发后无条件回 `notification.ack`；`delivery_id` 缺失或空白的投递丢弃并告警。`notification.recent` 回放只对 `delivery.ack_at` 为空的条目补 ack。handler 异常不会释放去重认领，避免重复分发。

出站：

```python
await collaboration.mark_notification_read(delivery_id)  # WS 用 delivery_id
await collaboration.fetch_recent_notifications(limit=50, cursor=None)  # limit 1–100，只取未读
```

Worker 角色在就绪后发送 `fetch_recent_notifications(50)` 补回离线期间的通知。请求固定带 `unread_only: true`，回复 `notification.recent` 按最旧优先分页，SDK 沿 `next_cursor` 自动续取（单次请求最多 20 页，游标不前进即停；超出上限时记一条 warning，最新的未读投递不会被补回）。`next_cursor` 等于本次请求的游标时不续取；入站投递经 `WorkerHook.on_notification(delivery)` 暴露给应用。`intent=task_result` 的投递另做只读终态对账，规则见[协同主体与待办](digital-worker.md#通知回调与结果对账)。

REST 兜底走 `agent.notifications`（`NotificationClient`）：`recent(limit)`（`GET /api/v1/client/notifications/recent`）与 `mark_read(notification_id)`（`POST /api/v1/client/notifications/{id}/read`）。路径权威为后端 `api/v1/client_notification.py`（前缀 `/client/notifications`，与桌面端一致；对齐 Java `bc4ab4d` 纠正，旧 `/api/v1/agents/client/notifications` 路径不存在）。**REST 已读用 notification_id，WS 已读用 delivery_id**，两者不可混用。REST 兜底由调用方按需发起，SDK 不自动切换。

**通知中心扩展不纳入 SDK 客户端面（决策 Q23=B，2026-12-02）**：后端新增的 `/recent` offset/tab 分页、`/counts` 未读计数、`notification.read_sync` 跨终端已读同步事件主要服务桌面通知中心 UI，SDK 无 UI 面，与 Java SDK 保持一致不封装（协同插件对 `notification.read_sync` 显式忽略：不消费、不回应、不暴露回调，首次记 INFO、之后记 DEBUG；对齐 Java，Q27=A）。`notification_forbidden`/`notification_expired` 拆分错误码经 `ApiError` 结构化 `code` 透传，调用方按 code 分支即可，无需 SDK 改动。如后续需要跨终端已读一致性，可评估增加纯观察回调（不改默认行为）。已办审批列表（`GET /api/v1/agents/client/tool-calls/resolved`，后端 `839f34b7ed`）同属通知中心「已办」UI 面，两侧 SDK 均未封装，按同一口径不纳入（Phase 21.1 登记）；waiting 列表/详情的展示字段（`session_title`/`requester_*`）已随后端补齐进 `WaitingToolCall`。

**主体口径注记（后端 `68944120f6`/`038224f83d`，2026-12-02，Phase 21.2 核查）**：协同主体类型收敛为 `desktop`/`assistant`/`agentbot`（`virtual_person` 改名 `agentbot`，服务账号主体）；desktop 主体按终端 `client_type`（default/web/cli/dialogue/desktop/esp32）拆分，终端映射由后端 `terminal_client_type_for` 统一负责——SDK 协同握手自报 `device-type=python`，`client-type` 按认证形态取 `text`/`agentbot`/`assistant`（与 Java `device-type=java` 同构；2026-12-11 起 API Key/JWT 形态缺省为 `agentbot`），落账号级 default 主体，无需自报终端值。`client_directory.principals()` 为 JsonObject 透传，改名与新增 `report_to_principal_id`/`department_id`/`department_path` 字段天然兼容。联系名单 `deny_from` 黑名单、`all_users`/`user:`/`dept:` 白名单扩展与助理出站限制均为服务端治理逻辑，SDK 不实现另一套名单判定；`task_kinds` 新增 `todo` 仅存在于主体联系名单策略面，协同任务派发枚举仍为 `remote_task`/`dialogue_subtask`，Worker 任务路由不变。

## 平台驱动恢复（agent_loop.resume.v1）

`agent_loop.resume_requested` 要求 `notification_id`、`checkpoint_id` 非空且 `checkpoint_version` 为正整数，否则丢弃。入站按 notification 原子认领（LRU 1000），依次判定：

- `expires_at` 已过期 → `ignored_expired`；
- 版本低于已知 checkpoint 版本 → `ignored_stale`（相等放行）；
- 未注册 handler → `ignored_unsupported`；
- handler 异常 → 移除认领并记录错误，平台重投不被吞。

同一 `notification_id` 的平台重投只在回执送达后才被抑制：回执经 REST `POST /api/v1/run/checkpoints/{checkpoint_id}/resume-notification-ack`（对齐 Java `f85c875`，Electron 同款调用，不依赖协同连接）优先发送，REST 失败时回落 WS 帧 `agent_loop.resume_notification_ack`（只有回落帧携带 `result`）。两条通道都未送达时 `send_resume_notification_ack` 返回 `False` 并释放本地认领，平台下一次重投会再次到达 handler；`DigitalWorker` 为其创建的协同插件接入 Worker 的 REST 客户端，独立使用的 `CollaborationPlugin` 未提供 `rest_poster` 时用自身凭证直接调用。

回执经 `send_resume_notification_ack(notification_id, checkpoint_id, checkpoint_version, result)` 发送；`accepted` 由 Worker 在首个流事件后回执（见 [DigitalWorker](digital-worker.md)）。`checkpoint_state` 合并最大版本并触发观察回调；`origin_available` 纯透传观察。

`agent_loop.persistence_activate` / `persistence_active` / `agent_loop.event` 属 CLI 隧道事件族，插件显式忽略（debug 日志），不进入任务或恢复链路。Worker 角色握手声明 `notification.v1,task.remote_task.v1,task.dialogue_subtask.v1,agent_loop.resume.v1`。

## 定时任务

`SchedulePlugin` 与 `ScheduleTools` 基于协同连接和平台 Schedule API。后端没有 Java `ScheduleClient.getRun()` 对应路由，Python SDK 仅提供已有的 runs 列表与 report 路由，不增加伪能力。

### 创建/更新链路（Phase 20.1/20.2）

- **扩展字段收敛**：`session_mode`/`timeout_seconds`/`mcp_server_ids`/`skill_names` 写入 `metadata_payload`（后端顶层静默丢弃这些字段）；空值/null 为清除语义；`timeout_seconds` 取整并接受数字字符串，类型非法报参数错误。
- **运行策略快照**：`reasoning`/`model` 缺省从会话 RequestDefaults 读取并写入 metadata，显式参数覆盖；执行侧按下发快照消费（见下）。
- **update 读-合并-写**：先 GET saved 任务合并 `metadata_payload` 再 PATCH（后端 pydantic 整体替换语义）；existing 会话做终态校验。并发覆盖窗口为跨 SDK 共性风险。
- **受信路由 `ScheduleRoute`**：`TaiyiAgent` 以自身 `client_type`/`client_id`/`device_id` 接线默认路由；create/update/list/toggle 强制覆盖模型传入的路由字段；**缺路由或路由不完整时 create/update 拒绝**——平台对缺 `client_type` 的任务默认派往用户 desktop 客户端，SDK 必须自证路由。Worker 形态可用 `ScheduleRoute.worker(client_id, device_id)`（client_type 映射 cli）。

### 通知类调度（Phase 25.7，对齐 Java S-14）

`schedule_create`/`schedule_update` 新增 `action_kind`（`agent_prompt` 缺省、`notice`、`voice_broadcast`）与 `notice_payload`：

- `notice_payload` 只保留后端消费的键：`text`（必填）、`target_principal_id`/`title`/`dedup_key`/`channel`/`intent`（非空字符串）、`ttl_seconds`（1–31536000）、`deliver_when_offline`（布尔）；`channel` 取 `auto`/`desktop_ws`/`voice`/`inbox`，`intent` 取 `info`/`reminder`/`task_result`/`ask`/`report`；未知键丢弃。
- 非 `agent_prompt` 的任务必须带 `notice_payload`；未提供 `prompt` 时以后端要求回填通知 `text`。`agent_prompt` 任务不携带 `notice_payload`。
- 更新时只提供 `notice_payload` 则沿用已存任务的 `action_kind`；切回 `agent_prompt` 时把 `notice_payload` 置空，未提供 `prompt` 则回填已存提示词，都没有则报参数错误。
- `ScheduleRoute` 新增 `principal_id`：设置后 create/update 写入 `principal_id`（通知的来源主体），模型传入的同名字段一律被覆盖；未设置时不发送。

### schedule 执行侧（Phase 20.3~20.6）

`AgentSessionTaskHandler` 对 `task_type=schedule` 走专用分支：

- **metadata 消费**：`metadata.reasoning` 仅显式 `true` 生效；`metadata.model` 非空字符串生效。
- **request_mode 路由**：`agent`/`ask`/`plan` 设置对应请求类型走 chat；`command` 把 prompt 作为命令经 `shell_exec` 同一权限、AUTO 守卫、before/takeover/after Hook 与白名单链执行（不另开执行通道；结果本地回报，不作为平台工具结果 REST 回报）。未知模式拒绝。
- **timeout 预算**：按 `timeout_seconds`（缺省 300s）包裹执行；超时仅 interrupt 本地执行（不服务端 cancel 可能冻结的循环），回报 `status=timeout`（独立终态 `TaskExecutionState.TIMEOUT`）；回报失败进 REPORT_UNKNOWN 补偿重试。
- **summary 与 duration_ms**：按 `split_assistant_message` 事件分段，取末条可见 AI 消息（剥 think、≤100 字）写 `summary`；`text` 为全量文本剥离 think 块后的结果（Phase 25.8，对齐 Java `stripThinking`：未闭合块之后的内容丢弃）；结果携带 `duration_ms`。新建会话执行后设标题「定时任务标题：{name}」。
- **断连阶梯恢复**：执行中断连后按 10 轮阶梯（首查立即，1/2/5/10/20/30×4 秒）恢复——运行记录预检（final 静默停止、superseded/任务禁用或过期回报 cancelled、预检失败不计轮）；每轮查会话 `executing` 标志（已结束放弃且不下服务端取消；取不到状态消耗轮次）；检查点发现失败独立退避不计轮；仅 `pause_reason=network` 且无需用户确认的检查点续跑（不重发提示词）；服务端循环仍在执行时轮尽后延长等待（30s 档）；剩余预算耗尽回报 timeout。

### 终态回报通道（Phase 24.1，对齐 Java S-7）

定时运行的 ack 与终态回报（`task.ack`、`task.status`、`task.result`、`task.error`）优先走协同 WS，封套携带 `schedule_id`、`run_record_id`、`task_type=schedule` 与 `task_id=run_record_id`（后端 `validate_client_event` 要求 `task.*` 事件必带 `task_id`）。`task.status` 可选携带 `duration_ms`（仅正整数时发送）与 `cancel_request_id`。

- `DigitalWorker` 构造期为默认 `PlatformTaskReporter` 接线 WS 发送器：success 发 `task.result`，failed 发 `task.error`，running/timeout/cancelled 发 `task.status`。接线后**只走 WS**，不在 WS 失败时回退 REST（避免同一份终态经两条通道重复投递）。
- WS 不可达（未连接或发送失败）时回报抛错，TaskExecutor 记 `REPORT_UNKNOWN`，`connection.ready` 后由 `flush_unknown_reports()` 补传；补传只重发回报，不重新执行任务。
- 未启动协同插件的 Worker 仍回退 REST `schedules.report`。
- `TaskReporter.timeout()` 签名增加 `duration_ms` 参数（见 CHANGELOG 迁移说明）。
