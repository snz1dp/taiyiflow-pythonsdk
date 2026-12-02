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

`release.push` 收而不报：事件被接收但不主动回报，未注册 `on_release` 时静默忽略；版本升级由部署发布链路负责，SDK 不实现自我升级。

## 重连与任务对账

插件实现心跳、入站静默检测、有界重连、任务版本去重、cancel/release 和 SchedulePlugin。重连快照中：

- 平台明确 pending 且未取消的任务才可由 Worker 自动进入 handler。
- dispatched、acknowledged、running 等状态只对账，不重放。
- 已取消或重复版本不得再次执行。
- 平台不可达或状态未知时保持不确定，不猜测成功或失败。

大多数常驻数字员工应直接使用 [DigitalWorker](digital-worker.md)，而不是自行重组任务状态机。

## 取消终态确认（task.status）

非 schedule 任务的 cancelled 终态确认走协同 WS `task.status(status=cancelled)`（对齐 Java `0a75f3a` D-AI4-CANCEL）：后端 REST PATCH 的 status 枚举不含 cancelled（仅 acknowledged/running/success/failed/offline），PATCH cancelled 会被 422 拒绝；WS 通道由后端 `_resolve_feedback_status` 允许 cancelled 并幂等落库。

```python
await collaboration.send_task_status(
    task_id, "cancelled", expected_version, {"cancel_request_id": cancel_request_id}
)
```

- `send_task_status` 在 WS socket 缺失时抛 `TransportError`（终态确认必须可送达，不静默返回 `False`），调用方据此进入补偿路径；以 socket 存在性为准，与封套实际投递条件一致。
- `DigitalWorker` 构造期为默认 `PlatformTaskReporter` 接线发送器（`set_cancelled_status_sender`）：先 REST 只读快照幂等短路（平台已 cancelled 且 `cancel_request_id` 一致不重发；判定以快照顶层 `cancel_request_id` 为准，顶层缺失或为空串时回退 `status_payload.cancel_request_id`），再经 WS 发送；发送器未接线或 WS 不可用时抛异常，TaskExecutor 记 `REPORT_UNKNOWN`，`connection.ready` 后由 `flush_unknown_reports()` 补传，绝不静默丢弃。
- schedule 任务的 cancelled 仍走 Schedule REST report（后端 schedule report 接受 cancelled），语义不变。

## 通知（notification.v1）

入站 `notification.deliver` 按 `delivery_id` 去重（有界 LRU 1000），分发后无条件回 `notification.ack`；`delivery_id` 缺失或空白的投递丢弃并告警。`notification.recent` 回放只对 `delivery.ack_at` 为空的条目补 ack。handler 异常不会释放去重认领，避免重复分发。

出站：

```python
await collaboration.mark_notification_read(delivery_id)  # WS 用 delivery_id
await collaboration.fetch_recent_notifications(limit=50, cursor=None)  # limit 1–100
```

REST 兜底走 `agent.notifications`（`NotificationClient`）：`recent(limit)`（`GET /api/v1/client/notifications/recent`）与 `mark_read(notification_id)`（`POST /api/v1/client/notifications/{id}/read`）。路径权威为后端 `api/v1/client_notification.py`（前缀 `/client/notifications`，与桌面端一致；对齐 Java `bc4ab4d` 纠正，旧 `/api/v1/agents/client/notifications` 路径不存在）。**REST 已读用 notification_id，WS 已读用 delivery_id**，两者不可混用。REST 兜底由调用方按需发起，SDK 不自动切换。

**通知中心扩展不纳入 SDK 客户端面（决策 Q23=B，2026-12-02）**：后端新增的 `/recent` offset/tab 分页、`/counts` 未读计数、`notification.read_sync` 跨终端已读同步事件主要服务桌面通知中心 UI，SDK 无 UI 面，与 Java SDK 保持一致不封装（协同插件对 `read_sync` 落入未知消息忽略分支，不影响既有事件处理）。`notification_forbidden`/`notification_expired` 拆分错误码经 `ApiError` 结构化 `code` 透传，调用方按 code 分支即可，无需 SDK 改动。如后续需要跨终端已读一致性，可评估增加纯观察回调（不改默认行为）。已办审批列表（`GET /api/v1/agents/client/tool-calls/resolved`，后端 `839f34b7ed`）同属通知中心「已办」UI 面，两侧 SDK 均未封装，按同一口径不纳入（Phase 21.1 登记）；waiting 列表/详情的展示字段（`session_title`/`requester_*`）已随后端补齐进 `WaitingToolCall`。

**主体口径注记（后端 `68944120f6`/`038224f83d`，2026-12-02，Phase 21.2 核查）**：协同主体类型收敛为 `desktop`/`assistant`/`agentbot`（`virtual_person` 改名 `agentbot`，服务账号主体）；desktop 主体按终端 `client_type`（default/web/cli/dialogue/desktop/esp32）拆分，终端映射由后端 `terminal_client_type_for` 统一负责——SDK 协同握手自报 `device-type=python`/`client-type=text`（与 Java `device-type=java` 同构），落账号级 default 主体，无需自报终端值。`client_directory.principals()` 为 JsonObject 透传，改名与新增 `report_to_principal_id`/`department_id`/`department_path` 字段天然兼容。联系名单 `deny_from` 黑名单、`all_users`/`user:`/`dept:` 白名单扩展与助理出站限制均为服务端治理逻辑，SDK 不实现另一套名单判定；`task_kinds` 新增 `todo` 仅存在于主体联系名单策略面，协同任务派发枚举仍为 `remote_task`/`dialogue_subtask`，Worker 任务路由不变。

## 平台驱动恢复（agent_loop.resume.v1）

`agent_loop.resume_requested` 要求 `notification_id`、`checkpoint_id` 非空且 `checkpoint_version` 为正整数，否则丢弃。入站按 notification 原子认领（LRU 1000），依次判定：

- `expires_at` 已过期 → `ignored_expired`；
- 版本低于已知 checkpoint 版本 → `ignored_stale`（相等放行）；
- 未注册 handler → `ignored_unsupported`；
- handler 异常 → 移除认领并记录错误，平台重投不被吞。

回执经 `send_resume_notification_ack(notification_id, checkpoint_id, checkpoint_version, result)` 发送；`accepted` 由 Worker 在首个流事件后回执（见 [DigitalWorker](digital-worker.md)）。`checkpoint_state` 合并最大版本并触发观察回调；`origin_available` 纯透传观察。

`agent_loop.persistence_activate` / `persistence_active` / `agent_loop.event` 属 CLI 隧道事件族，插件显式忽略（debug 日志），不进入任务或恢复链路。Worker 角色握手声明 `notification.v1,task.remote_task.v1,task.dialogue_subtask.v1,agent_loop.resume.v1`。

## 定时任务

`SchedulePlugin` 与 `ScheduleTools` 基于协同连接和平台 Schedule API。后端没有 Java `ScheduleClient.getRun()` 对应路由，Python SDK 仅提供已有的 runs 列表与 report 路由，不增加伪能力。

### 创建/更新链路（Phase 20.1/20.2）

- **扩展字段收敛**：`session_mode`/`timeout_seconds`/`mcp_server_ids`/`skill_names` 写入 `metadata_payload`（后端顶层静默丢弃这些字段）；空值/null 为清除语义；`timeout_seconds` 取整并接受数字字符串，类型非法报参数错误。
- **运行策略快照**：`reasoning`/`model` 缺省从会话 RequestDefaults 读取并写入 metadata，显式参数覆盖；执行侧按下发快照消费（见下）。
- **update 读-合并-写**：先 GET saved 任务合并 `metadata_payload` 再 PATCH（后端 pydantic 整体替换语义）；existing 会话做终态校验。并发覆盖窗口为跨 SDK 共性风险。
- **受信路由 `ScheduleRoute`**：`TaiyiAgent` 以自身 `client_type`/`client_id`/`device_id` 接线默认路由；create/update/list/toggle 强制覆盖模型传入的路由字段；**缺路由或路由不完整时 create/update 拒绝**——平台对缺 `client_type` 的任务默认派往用户 desktop 客户端，SDK 必须自证路由。Worker 形态可用 `ScheduleRoute.worker(client_id, device_id)`（client_type 映射 cli）。

### schedule 执行侧（Phase 20.3~20.6）

`AgentSessionTaskHandler` 对 `task_type=schedule` 走专用分支：

- **metadata 消费**：`metadata.reasoning` 仅显式 `true` 生效；`metadata.model` 非空字符串生效。
- **request_mode 路由**：`agent`/`ask`/`plan` 设置对应请求类型走 chat；`command` 把 prompt 作为命令经 `shell_exec` 同一权限、AUTO 守卫、before/takeover/after Hook 与白名单链执行（不另开执行通道；结果本地回报，不作为平台工具结果 REST 回报）。未知模式拒绝。
- **timeout 预算**：按 `timeout_seconds`（缺省 300s）包裹执行；超时仅 interrupt 本地执行（不服务端 cancel 可能冻结的循环），回报 `status=timeout`（独立终态 `TaskExecutionState.TIMEOUT`）；回报失败进 REPORT_UNKNOWN 补偿重试。
- **summary 与 duration_ms**：按 `split_assistant_message` 事件分段，取末条可见 AI 消息（剥 think、≤100 字）写 `summary`；`text` 保留全量；结果携带 `duration_ms`。新建会话执行后设标题「定时任务标题：{name}」。
- **断连阶梯恢复**：执行中断连后按 10 轮阶梯（首查立即，1/2/5/10/20/30×4 秒）恢复——运行记录预检（final 静默停止、superseded/任务禁用或过期回报 cancelled、预检失败不计轮）；每轮查会话 `executing` 标志（已结束放弃且不下服务端取消；取不到状态消耗轮次）；检查点发现失败独立退避不计轮；仅 `pause_reason=network` 且无需用户确认的检查点续跑（不重发提示词）；服务端循环仍在执行时轮尽后延长等待（30s 档）；剩余预算耗尽回报 timeout。
