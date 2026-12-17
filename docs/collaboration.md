# 协同连接与定时任务

协同连接是一条由你的 Python 进程主动建立、随后被动接收平台指令的 WebSocket 长连接。平台通过它把三样东西推到你的进程里：**协同任务**（其他用户或智能体指派给本终端的 `remote_task`、`dialogue_subtask`、`todo`）、**通知**（任务结果、知会、提醒等投递），以及**恢复请求**（平台要求某个挂起的会话从检查点继续）。任务的状态与结果原路沿这条连接回报。

常驻的数字员工 [`DigitalWorker`](/digital-worker) 会在启动时自动创建并管理这条连接，任务状态机、重连对账、终态回报都已接好。只有在你需要**自己处理协议的每一帧**时才直接使用 `CollaborationPlugin`：例如你的进程不是「执行任务的员工」，而是一个只需要订阅通知或恢复请求的观察端；或者你要用自定义的状态机替换数字员工的受理、并发与回报逻辑。直接使用插件意味着派单去重之外的版本管理、状态回报、断连补报都要由你负责。

本页说明插件的握手、事件分发、通知补投、恢复回执与定时运行回报的机制。后端契约与 SDK 行为均按当前源码描述；其中通知补投、恢复回执与定时运行回报的线上行为目前只经过离线测试，尚未在真实平台逐项验证。

## 概念模型

```mermaid
flowchart LR
    S["平台协同服务"] -- "协同 WS（被动连接）" --> C["CollaborationPlugin"]
    C --> W["DigitalWorker"]
    W --> E["任务状态机与执行（Flow 会话 / 自定义 handler）"]
    E -- "REST：工具结果、状态更新" --> R["平台 REST API"]
    W -- "task.status / task.result / task.error" --> C
    A["TaiyiAgent 会话内的 schedule_* 工具"] -- "REST 创建/更新" --> K["平台 Schedule API"]
    K --> S
    S -- "schedule_task.dispatch / schedule_task.cancel" --> C
    C -- "task.*（task_type=schedule）" --> S
    U["其他用户与智能体"] --> S
```

几个角色的分工：

- **平台协同服务**持有任务与通知的权威状态。终端离线期间产生的派单、取消和通知不会丢失，而是等终端重连后补投。
- **协同插件**（`CollaborationPlugin`）只做连接与协议层的事：握手、心跳、重连、按 `task_id + version` 与 `delivery_id` 去重、自动发送协议要求必须回应的帧（`task.ack`、`notification.ack`、`connection.pong`）。它不理解任务状态机。
- **数字员工**在插件之上实现受理、串行、执行与回报；**任务执行器**把无法送达的终态记为 `report_unknown`，等连接就绪后补传。
- **平台定时任务**由 REST 创建和修改；到点后的运行通过同一条协同 WS 派发，其确认与终态也沿这条 WS 回报。

## 建立连接

### 完整示例

下面的例子与仓库 `examples/collaboration.py` 一致，可以直接运行（需要环境变量 `TAIYIFLOW_BASE_URL`、`TAIYIFLOW_API_KEY`、`TAIYIFLOW_CLIENT_ID`）：

```python
from __future__ import annotations

import asyncio
import os
import signal
import sys

from taiyiagent import CollaborationPlugin
from taiyiagent.collaboration import TaskCancel, TaskDispatch
from taiyiagent.errors import redact


async def main() -> None:
    stop = asyncio.Event()
    if sys.platform != "win32":
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, stop.set)

    collaboration = CollaborationPlugin(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        client_id=os.environ["TAIYIFLOW_CLIENT_ID"],
    )

    async def handle(task: TaskDispatch) -> None:
        await collaboration.send_task_status(task.task_id, "running")
        await collaboration.send_task_result(
            task.task_id, {"task_id": task.task_id, "input_value": task.input_value}
        )

    async def on_cancel(task: TaskCancel) -> None:
        print(f"任务 {task.task_id} 已被取消")

    async def on_kicked(reason: str) -> None:
        print(f"被平台踢下线：{reason}")
        stop.set()

    async def on_connection_error(error: Exception) -> None:
        print(f"协同连接被拒绝：{redact(error)}")

    (
        collaboration.on_task(handle)
        .on_task_cancel(on_cancel)
        .on_kicked(on_kicked)
        .on_connection_error(on_connection_error)
    )
    await collaboration.start()
    print("协同连接已建立，等待平台任务；Ctrl+C 退出")
    try:
        await stop.wait()
    finally:
        await collaboration.aclose()


if __name__ == "__main__":
    asyncio.run(main())
```

插件构造时不会发起任何网络请求。`await collaboration.start()` 只是把连接循环与心跳循环作为后台任务启动；`is_connected` 要等平台回 `connection.ready` 之后才为 `True`。`aclose()` 可重复调用，会关闭套接字、取消连接循环、心跳循环以及仍在运行的 `on_task` 处理任务。

生产代码应从环境变量或安全配置读取密钥，不要把密钥写进源码或日志。

### 构造参数

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `base_url` | `str` | 必填 | 平台地址。`http`/`https` 分别映射为 `ws`/`wss`，也可以直接给 `ws`/`wss` 地址；其他协议报 `ConfigurationError` |
| `api_key` | `str \| None` | `None` | 静态凭证。与 `access_token` 至少提供一个 |
| `access_token` | `Callable[[], str] \| None` | `None` | 每次建立连接（含重连）时调用的取令牌函数，适合会过期的凭证；令牌为空时不发送 `Authorization` 头 |
| `role` | `str` | `"collaboration_worker"` | 另一个合法值是 `"primary_cli"`，此时必须提供 `instance_id` |
| `client_id` | `str` | `""` | 终端标识，进入握手 query。与 `device_id` 至少一个非空 |
| `device_id` | `str` | `""` | 设备标识，进入握手 query |
| `instance_id` | `str` | `""` | 实例标识，进入握手 query；`primary_cli` 角色必填 |
| `credential_headers` | `Mapping[str, str] \| None` | `None` | 随握手与内置 REST 请求一并发送的额外请求头，例如接入凭证头；见下文 |
| `client_type` | `str` | `"text"` | 握手自报的终端类型，取 `text`/`agentbot`/`assistant`，其他值报 `ConfigurationError` |
| `device_name` | `str` | `""` | 握手 `device-name`；留空则不发送该字段，给了空白字符串报错 |
| `heartbeat_interval` | `float` | `30.0` | 心跳间隔（秒），必须大于 0 且小于 `inbound_silence_timeout` |
| `inbound_silence_timeout` | `float` | `90.0` | 入站静默判定阈值（秒） |
| `reconnect_delay` | `float` | `5.0` | 首次重连的基准延迟（秒） |
| `max_reconnect_delay` | `float` | `60.0` | 重连延迟上限（秒） |
| `connect_timeout` | `float` | `10.0` | WebSocket 打开与关闭的超时（秒） |
| `max_dispatch_versions` | `int` | `4096` | 派单版本去重表的容量（条） |
| `rest_poster` | `Callable[[str, JsonObject], Awaitable[JsonValue]] \| None` | `None` | 恢复通知回执的 REST 发送函数；未提供时插件用自身凭证创建一个 REST 客户端 |

数字员工创建自己的插件时，`connect_timeout` 取 Worker 配置 `execution.connect-timeout`（默认 15 秒）并传入 `rest_poster`，其余参数沿用上表默认值。

### 握手

插件连接的地址是 `{base_path}/api/v1/agents/client/websocket`。鉴权只使用握手请求头 `Authorization: Bearer <token>`，令牌在每次连接时重新获取，URL 中不携带凭证。`credential_headers` 中若已显式给出 `Authorization`，以显式值为准。

握手 query 字段如下（值为空的字段不发送）：

| 字段 | 取值 |
|------|------|
| `client-id`、`device-id`、`instance-id` | 构造参数原样 |
| `connection-role` | `collaboration_worker` 或 `primary_cli` |
| `device-type` | 固定为 `python` |
| `client-type` | 构造参数 `client_type` |
| `device-name` | 构造参数 `device_name` |
| `capabilities` | 仅 `collaboration_worker` 角色发送，固定为 `notification.v1,task.remote_task.v1,task.dialogue_subtask.v1,task.todo.v1,coordination.v1,agent_loop.resume.v1` |

握手没有额外的上行首帧：连接后由服务端回 `connection.ready`，插件据此把连接标记为就绪。

`client-type` 决定平台把这条连接登记成哪一类主体，进而影响能否收到某类任务和通知：

| 取值 | 含义 |
|------|------|
| `text` | 通用文本终端。直接构造插件时的默认值 |
| `agentbot` | 服务账号形态的智能体主体。数字员工使用 API Key 或 JWT 时的默认值 |
| `assistant` | 助理主体，需要叠加 `tyac-` 接入凭证。数字员工检测到接入凭证时的默认值 |

`tyac-` 接入凭证是叠加在账号凭证之上的主体凭证，只通过请求头 `X-Taiyi-Principal-Credential` 发送。数字员工会自动把它放进 `credential_headers`；手动使用插件且需要 `assistant` 类型时，由你自行通过 `credential_headers` 传入该头，并把 `client_type` 设为 `assistant`。该凭证的值不得出现在 URL、日志与异常文本中。数字员工完整的推导规则（含 persistentToken 人账号不得自报 `assistant`/`agentbot` 的限制）见[握手类型与接入凭证](/digital-worker#握手类型与接入凭证)。

就绪回包 `connection.ready` 可携带 `principal_id`，表示平台为这条连接解析出的主体。插件把它保存在只读属性 `collaboration.principal_id`；回包不带该字段时保留上一次的值。

### 心跳、静默检测与重连

连接循环的行为如下：

- **心跳**：已就绪时每隔 `heartbeat_interval`（默认 30 秒）发送 `connection.ping`。平台发来 `connection.ping` 时插件自动回 `connection.pong`。
- **入站静默**：任何入站帧都会刷新静默计时。超过 `inbound_silence_timeout`（默认 90 秒）没有任何入站帧时，插件以关闭码 1012（原因 `inbound silence`）主动关闭套接字并进入重连。
- **重连**：连接失败或断开后，延迟按 `reconnect_delay × 2^n` 增长（默认 5、10、20、40、60 秒），到达 `max_reconnect_delay` 后保持不变，并在该值的一半到全值之间随机抖动。`connection.ready` 后尝试计数归零。
- **放弃条件**：重连没有次数上限，也没有总时长上限。只有三种情况会停止：你调用 `aclose()`；平台下发 `connection.kicked`；平台下发 `connection.error` 且 `error_code` 为 `license_terminal_limit`。后两种会把插件置为关闭状态，需要新建插件实例才能再次连接。

每次连接失败，插件把一条不含凭证的摘要写入 `last_connection_error`：只含最外层异常类名和沿异常链找到的第一个三位 HTTP 状态码（如 `InvalidStatus (HTTP 401)`），不含异常消息、URL 与请求头。数字员工就绪超时时的异常文案为 `Collaboration connection was not ready before timeout`，期间发生过连接失败时追加 `(last connection error: <摘要>; check worker credentials)`。

## 事件封套与分发

### 封套

出入站帧都是 JSON 文本，结构为 `{"type": ..., "event": ..., "payload": {...}}`。插件发出的帧 `type` 在 `collaboration_worker` 角色下为 `"collaboration"`，在 `primary_cli` 角色下为 `"primary_cli"`。无法解析为该结构的帧记一条告警后丢弃，不影响连接。

### 入站事件

插件在接收循环中按 `event` 分发。下表以外的未知事件只记调试日志。

| 事件 | 传给回调的对象 | 插件的附加处理 |
|------|----------------|----------------|
| `connection.ready` | `payload`（字典） | 标记就绪、保存 `principal_id`、重发会话标识、发起任务与定时运行补投，最后才调用回调 |
| `connection.error` | `TransportError`；`error_code=license_terminal_limit` 时为 `LicenseTerminalLimitError` | 后者同时停止重连 |
| `connection.kicked` | `reason`（字符串，缺省 `Kicked by platform`） | 停止插件，不再重连 |
| `connection.ping` | 无 | 自动回 `connection.pong` |
| `task.dispatch` | `TaskDispatch`（`task_type="task"`） | 版本去重；受理后自动发 `task.ack` |
| `primary_task.dispatch` | `TaskDispatch`（`task_type="primary"`） | 同 `task.dispatch` |
| `schedule_task.dispatch` | `TaskDispatch`（`task_type="schedule"`） | 按 `run_record_id` 去重；受理后自动发定时运行的 `task.ack` |
| `task.cancel` | `TaskCancel` | 无，由你决定如何收尾与确认 |
| `schedule_task.cancel` | `ScheduleCancel` | 缺 `run_record_id` 时丢弃并告警 |
| `tasks.recent` | 每条任务快照（字典）经 `on_task_snapshot` | `pending` 且未请求取消的任务重新走派单逻辑 |
| `schedule_runs.recent` | 取消项经 `on_schedule_cancel` | 只回放带 `cancel_request_id` 的未完成取消 |
| `release.push` | `ReleasePush` | 不回应；未注册回调时静默忽略 |
| `notification.deliver` | `payload`（字典） | 去重后分发，随后无条件回 `notification.ack` |
| `notification.recent` | 每条投递（字典） | 去重后分发，仅对未确认的投递补 ack，并沿游标续取 |
| `agent_loop.resume_requested` | `ResumeRequest` | 校验字段、按通知去重、判定过期与陈旧，见[平台驱动恢复](#平台驱动恢复) |
| `agent_loop.checkpoint_state` | `payload`（字典） | 合并该检查点的最大已知版本 |
| `agent_loop.origin_available` | `payload`（字典） | 纯透传 |
| `notification.read_sync` | 无 | 显式忽略：不消费、不回应、不暴露回调（首次记 INFO，之后记 DEBUG） |
| `agent_loop.persistence_activate`、`agent_loop.persistence_active`、`agent_loop.event` | 无 | 显式忽略（调试日志） |

`release.push` 是平台的版本发布通知。SDK 不实现自我升级，收到后只把 `ReleasePush(version, payload)` 交给回调；版本升级由部署发布流程负责。

### 回调注册

每个回调只能有一个处理函数，后注册的覆盖先注册的。所有注册方法返回插件自身，可以链式调用。回调可以是同步函数或返回可等待对象的函数。

| 方法 | 回调签名 | 说明 |
|------|----------|------|
| `on_task` | `(TaskDispatch) -> None` | 收到派单后在独立的后台任务中执行；适合耗时处理 |
| `on_task_dispatch` | `(TaskDispatch) -> bool` | 在接收循环内等待返回；返回 `True` 表示受理。与 `on_task` 二选一，后设置的生效 |
| `on_task_cancel` | `(TaskCancel) -> None` | 任务取消 |
| `on_schedule_cancel` | `(ScheduleCancel) -> None` | 定时运行取消 |
| `on_task_snapshot` | `(dict) -> None` | 重连补投中的每条任务快照，只读观察 |
| `on_release` | `(ReleasePush) -> None` | 版本发布通知 |
| `on_notification` | `(dict) -> None` | 每条通知投递，载荷原样 |
| `on_resume_requested` | `(ResumeRequest) -> None` | 平台驱动的恢复请求 |
| `on_checkpoint_state` | `(dict) -> None` | 检查点版本状态，只读观察 |
| `on_origin_available` | `(dict) -> None` | 源执行可用，只读观察 |
| `on_connection_ready` | `(dict) -> None` | 连接就绪，参数为 `connection.ready` 的载荷 |
| `on_connection_lost` | `() -> None` | 已建立的连接断开（套接字结束或入站静默），每次断开触发一次 |
| `on_kicked` | `(str) -> None` | 被平台踢出，参数为原因 |
| `on_connection_error` | `(TransportError) -> None` | 平台拒绝连接 |

`on_task_snapshot`、`on_checkpoint_state`、`on_origin_available`、`on_connection_lost` 是纯观察回调，回调里的任何返回值都不会影响分发。`on_notification` 同样是观察性质，但它执行完毕之前 ack 不会发出。

### 派单的去重与受理

`TaskDispatch` 从 `payload` 解析，常用字段如下（找不到时为空串或 `None`，`payload` 属性保留原始载荷）：

| 字段 | 说明 |
|------|------|
| `task_id`、`version` | 任务标识与版本，用于去重 |
| `task_kind`、`task_type` | `task_kind` 为 `remote_task`、`dialogue_subtask` 或 `todo`；`task_type` 为 `task`、`primary` 或 `schedule` |
| `flow_id`、`input_value` | 执行用的 flow 与输入；`input_value` 依次取 `input_value`、`input`、`prompt` |
| `session_id`、`child_session_id`、`child_run_id` | 会话与子运行标识；`dialogue_subtask` 带 `child_session_id` 时它同时作为 `session_id` |
| `source_session_id`、`source_run_id`、`source_message_id` | 来源执行的标识 |
| `schedule_id`、`run_record_id` | 仅定时运行有值 |
| `request_mode` | 请求模式，空串表示沿用默认 |
| `instance_id` | 目标实例，`primary_cli` 角色用 |
| `target_principal_id`、`source_principal_type`、`source_principal_id` | 目标主体与来源身份。`source_principal_type` 不是 `agent` 时 `source_principal_id` 是原始用户标识，不能当主体 ID 使用 |
| `files` | 派单附件列表，`None` 表示没有 |

收到 `task.dispatch` 时的处理顺序：

1. 没有注册任何任务回调，直接忽略。
2. 载荷没有 `task_id` 但同时有 `schedule_id` 与 `run_record_id`，按定时运行派发处理。
3. 按 `task_id` 去重：同一任务只接受比已知版本更高的派单；同一 `task_id` 再次收到 `version` 为 0 的派单一律拒绝。表容量默认 4096 条，超出后淘汰最旧的记录。
4. 调用任务回调。`on_task_dispatch` 返回 `False` 或抛异常时，视为未受理，并恢复该任务之前的版本记录，使平台重投仍能到达。
5. 受理成功后发送 `task.ack`。来源类型缺省或为 `user` 时不带 `expected_version`，其他来源类型带上派单版本。

去重只在单个插件实例的内存中生效，进程重启后不保留。数字员工在它之上还有平台快照对账，见[重连对账](/digital-worker#重连对账)。

`TaskCancel` 包含 `task_id`、`task_kind`、`version`、`source_principal_type`、`correlation_id`、`cancel_request_id`、`cancel_requested_at` 与原始 `payload`。插件只负责把取消交给回调，是否停止执行、如何确认终态由调用方决定；确认通道见[取消终态确认](#取消终态确认-rest-feedback-优先-ws-兜底)。

### 发送方法

| 方法 | 发送的事件 | 返回值与异常 |
|------|------------|--------------|
| `send_task_ack(task_id, expected_version=None)` | `task.ack` | `bool` |
| `send_task_status(task_id, status, expected_version=None, status_payload=None)` | `task.status` | `bool`；套接字不存在时抛 `TransportError` |
| `send_task_result(task_id, result, expected_version=None)` | `task.result` | `bool` |
| `send_task_error(task_id, error, expected_version=None)` | `task.error` | `bool`；`error` 文本先脱敏再发送 |
| `send_schedule_ack(schedule_id, run_record_id)` | `task.ack` | `bool` |
| `send_schedule_status(schedule_id, run_record_id, status, *, duration_ms=None, cancel_request_id=None)` | `task.status` | `bool`；`duration_ms` 仅在为正整数时发送 |
| `send_schedule_result(schedule_id, run_record_id, result)` | `task.result` | `bool` |
| `send_schedule_error(schedule_id, run_record_id, error)` | `task.error` | `bool` |
| `send_session_update(session_id)` | `session.update` | `bool`；会话标识被记住，每次就绪后自动重发 |
| `fetch_recent_notifications(limit, cursor=None)` | `notification.fetch_recent` | `bool`；`limit` 不在 1–100 内抛 `ValueError` |
| `mark_notification_read(delivery_id)` | `notification.read` | `bool`；`delivery_id` 为空白抛 `ValueError` |
| `send_resume_notification_ack(notification_id, checkpoint_id, checkpoint_version, result=None)` | REST，失败后为 `agent_loop.resume_notification_ack` | `bool`，见[平台驱动恢复](#平台驱动恢复) |

定时运行的帧固定带 `schedule_id`、`run_record_id`、`task_type="schedule"`，并以 `run_record_id` 作为 `task_id`，因为后端要求所有 `task.*` 事件都带 `task_id`，而定时运行没有自己的任务 ID。

返回的 `bool` 只表示帧是否已写入套接字，**不是平台已处理的确认**。连接未建立、插件已关闭或发送失败时返回 `False`（失败会记告警日志）。唯一的例外是 `send_task_status`：套接字不存在时它抛出 `TransportError` 而不是返回 `False`，因为调用方依赖它确认取消终态，不能静默失败。

## 重连与任务对账

`collaboration_worker` 角色每次收到 `connection.ready`，插件在调用 `on_connection_ready` 之前依次发送两个补投请求：

- `tasks.fetch_recent`：补回离线期间的平台任务。
- `schedule_runs.fetch_recent`：补回离线期间的定时运行取消。

两者都按偏移量分页，每页 20 条（`{"limit": 20, "offset": ...}`），收到响应后按返回的 `offset` 加本页条数续拉。

| 停止条件 | 说明 |
|----------|------|
| 空页 | 响应中的列表为空 |
| 已达总数 | 响应带 `total`，且 `offset + 本页条数 >= total` |
| 不足一页 | 响应不带 `total`，且本页条数少于请求的 `limit` |
| 页数上限 | 每次连接每个事件最多 50 页 |

到达 50 页上限时插件停止续拉并记日志，剩余部分由下一次重连继续补投，不会无限循环。

补投回来的任务快照逐条交给 `on_task_snapshot`。状态为 `pending` 且 `cancel_requested_at` 为空的任务会重新进入派单流程（同样经过版本去重），因此离线时错过的派单会在重连后到达任务回调；`dispatched`、`acknowledged`、`running` 及各终态的任务只供对账，不会被当作新派单执行。定时运行补投只回放未完成的取消，按 `cancel_request_id` 去重（最多记住 1000 个）。

平台不可达或状态未知时，插件不会猜测任务成功或失败；如何在本地标记这些任务由使用方决定，数字员工的做法见[重连对账](/digital-worker#重连对账)。

## 通知

### 入站投递

平台投递通知有两种帧：

- `notification.deliver`：实时投递，单条。
- `notification.recent`：对 `notification.fetch_recent` 请求的响应，包含一页投递。

每条投递以 `delivery_id` 标识。插件对 `delivery_id` 去重（最多记住 1000 个），只把首次见到的投递交给 `on_notification`。投递载荷是平台构建的通知记录，除 `delivery_id` 外还包含 `notification_id`、`intent`、`sender_principal_id`、`target_principal_id`、`title`、`content`，以及记录确认与已读时间的 `delivery` 子对象等字段；完整结构以平台返回为准，SDK 不做字段裁剪。

ack 的规则因帧而异：

- `notification.deliver`：回调返回后（无论回调是否抛异常）无条件回 `notification.ack`。平台在收到 ack 之前会重复投递，ack 是幂等的。
- `notification.recent`：只对 `delivery.ack_at` 为空的条目补发 ack，已确认的条目只分发不回应。
- 缺少 `delivery_id` 的投递直接丢弃并告警。

回调抛出的异常被隔离并记错误日志，去重记录保留，因此同一条投递不会再次进入回调；需要重试的逻辑请在回调内部处理。`on_notification` 在接收循环内执行，长时间阻塞会推迟同一连接上后续事件的处理，超过入站静默阈值时连接会被关闭重连。

### 离线补投

重连后补回离线期间通知的步骤不会由插件自动触发，需要在就绪回调中发起：

```python
async def on_connection_ready(payload: dict) -> None:
    await collaboration.fetch_recent_notifications(50)
```

`fetch_recent_notifications(limit, cursor=None)` 固定带 `unread_only: true` 和 `unacked_only: true`，即只请求尚未回执的投递。回执与已读是两个独立状态：数字员工处理完通知后只回执、不标记已读，因此只按已读过虑会让已处理的通知在每次重连时被重复补投，积压超过 20 页时最新的通知反而取不到。不支持 `unacked_only` 的旧版后端会忽略该字段，退回只按已读过虑。平台的回复按最旧优先分页，单取一页会漏掉最新的投递，所以插件收到 `notification.recent` 后检查 `next_cursor`：

- `next_cursor` 为空，或等于本次请求使用的游标：停止，避免死循环。
- 否则以新游标请求下一页，**单次请求最多 20 页**。到达上限时记一条告警，此时最新的未读投递没有被补回。

数字员工在连接就绪后自动发起一次 `fetch_recent_notifications(50)`，并通过 `WorkerHook.on_notification` 把投递暴露给应用，见[通知回调与结果对账](/digital-worker#通知回调与结果对账)。

### 标记已读与 REST 兜底

```python
await collaboration.mark_notification_read(delivery_id)
```

它经协同 WS 发送 `notification.read`，使用的是 `delivery_id`。

不依赖协同连接时可以使用包根导出的 `NotificationClient`，它封装了两个 REST 接口：

| 方法 | 接口 | 说明 |
|------|------|------|
| `recent(limit=100)` | `GET /api/v1/client/notifications/recent` | 返回 `Delivery` 列表，`limit` 取 1–100 |
| `mark_read(notification_id)` | `POST /api/v1/client/notifications/{id}/read` | 返回 `NotificationReadResult`；记录不存在或已过期时为 404 |

**REST 的已读以 `notification_id` 为键，WS 的已读以 `delivery_id` 为键，两者不能混用。** REST 通道由调用方按需发起，SDK 不会在 WS 不可用时自动切换到它。

以下通知中心能力不在 SDK 客户端面内，与 Java SDK 的口径一致：`/recent` 的 offset/tab 分页变体、`/counts` 未读计数、`notification.read_sync` 跨终端已读同步事件，以及已办审批列表接口。它们主要服务桌面端通知中心的界面需求。`notification_forbidden`、`notification_expired` 等拆分错误码经 `ApiError` 的结构化 `code` 字段透传，调用方可直接按 `code` 分支。

## 平台驱动恢复

当一个会话在工具调用处挂起、之后由平台决定继续执行时，平台沿协同 WS 下发 `agent_loop.resume_requested`，要求持有该会话的终端从指定检查点恢复。`ResumeRequest` 包含 `notification_id`、`checkpoint_id`、`checkpoint_version`、`session_id`、`run_id`、`flow_id`、`resume_stage`、`reason`、`expires_at` 与原始 `payload`。

插件的处理顺序如下：

1. `notification_id`、`checkpoint_id` 为空或 `checkpoint_version` 不是正整数：丢弃并告警。
2. `notification_id` 已有成功送达的回执：忽略。
3. 按 `notification_id` 认领（最多记住 1000 个），正在处理或处理过的同一通知不再重复进入回调。
4. `expires_at` 已过期（带时区且不晚于当前时间）：不调用回调，直接回执 `ignored_expired`。
5. 版本低于该检查点已知的最大版本：不调用回调，直接回执 `ignored_stale`；版本相等时放行。已知版本来自 `agent_loop.checkpoint_state` 与之前处理过的恢复请求。
6. 没有注册 `on_resume_requested`：回执 `ignored_unsupported`。
7. 调用 `on_resume_requested(ResumeRequest)`，由回调完成恢复并自行回执结果。

**回执送达才算已处理。** 平台会不断重投同一个 `notification_id`，直到收到回执。`send_resume_notification_ack` 发送回执的顺序是：

1. REST `POST /api/v1/run/checkpoints/{checkpoint_id}/resume-notification-ack`，请求体为 `notification_id`、`checkpoint_version`，以及构造时提供了的 `client_id`、`device_id`。`rest_poster` 存在时经它发送，否则插件用自身凭证创建一个超时 10 秒的 REST 客户端（随 `aclose()` 关闭）。这条通道不依赖协同连接。
2. REST 抛出任何异常：回落到 WS 帧 `agent_loop.resume_notification_ack`，非空的 `result` 只在这条回落帧中携带。
3. 两条通道都没有送达：返回 `False`，并释放对该通知的本地认领，平台下一次重投会再次到达回调。

回调抛异常时同样释放认领，平台重投不会被吞掉。数字员工为插件接入自己的 REST 客户端，并在恢复的首个流事件到达后回执 `accepted`；暂停或离线状态下回执 `ignored_stopped`。详见 [DigitalWorker](/digital-worker)。

## 取消终态确认（REST feedback 优先，WS 兜底）

平台取消一个协同任务后，终端需要向平台确认 `cancelled` 终态。后端 REST 的任务状态更新接口不接受 `cancelled`（返回 422），因此确认走两条通道：

1. REST `POST /api/v1/agents/client/collaborations/{task_id}/feedback`，请求体为 `{"event": "status", "status": "cancelled", "client_id", "device_id", "status_payload": {"cancel_request_id"}, "expected_version"}`。
2. REST 不可用或未被受理时，回落到协同 WS：

```python
await collaboration.send_task_status(
    task_id, "cancelled", expected_version, {"cancel_request_id": cancel_request_id}
)
```

手动使用插件并自行维护任务状态时，你可以按同样的顺序调用；直接使用 `send_task_status` 即为 WS 通道。确认之前建议先读取平台的只读任务快照：平台已是 `cancelled` 且 `cancel_request_id` 一致时不必重发。

数字员工把这套顺序实现在默认的任务回报器中，应用代码不需要参与：

- REST 通道使用 Worker 的 REST 客户端，令牌过期返回 401 时换牌后重试一次；返回 409 时重读一次快照并用新版本重试，再次 409 则抛出。接口返回 409 以外的错误，或受理后快照没有变为 `cancelled`，都回落 WS。
- `client_id`、`device_id` 取 Worker 启动时解析出的终端标识；未登记标识时只走 WS。
- `send_task_status` 在套接字不存在时抛 `TransportError`，两条通道都失败时任务进入 `report_unknown`，连接就绪后由补传逻辑重发，不会静默丢弃。

任务取消契约的整体说明见[数字员工](/digital-worker#取消契约)。

## 定时任务

平台定时任务有两条链路，都要理解清楚才不会误用协同连接：

- **创建与修改**走 REST，由会话内的 `schedule_*` 工具或你的代码直接完成。
- **到点执行**由平台经协同 WS 派发给某个终端；被派发的终端通常是数字员工，运行的状态与终态沿同一条 WS 回报。

后端没有提供查询单条运行记录的 REST 路由，SDK 只提供运行记录列表与上报接口，不增加替代能力。

### 创建与更新

`ScheduleTools` 把 `schedule_list`、`schedule_runs`、`schedule_create`、`schedule_update`、`schedule_delete`、`schedule_toggle` 注册为会话工具，`TaiyiAgent` 默认以自身的 `client_type`、`client_id`、`device_id` 构造受信路由 `ScheduleRoute` 并接线。要点如下：

- **路由必须完整**：平台对缺少 `client_type` 的定时任务默认派往用户的桌面客户端。SDK 在创建、更新、列表与启停时强制写入路由字段；路由缺失或不完整时创建与更新直接拒绝。自行构造 `ScheduleTools(rest, route)` 时，Worker 形态可以用 `ScheduleRoute.worker(client_id, device_id)`。
- **扩展字段经 `metadata_payload` 保存**：`session_mode`、`timeout_seconds`、`mcp_server_ids`、`skill_names` 写入 `metadata_payload`（放在顶层会被后端丢弃）；传空值表示清除。`timeout_seconds` 取整，也接受数字字符串。
- **运行策略快照**：`reasoning`、`model` 未显式传入时取会话的默认值，并随任务保存；执行时按下发的快照运行，而不是触发时刻界面的选择。
- **更新是读、合并、写**：先读取已保存的任务，合并 `metadata_payload` 后再提交，因为后端对 `metadata_payload` 是整体替换。跨终端同时修改同一任务存在互相覆盖的风险。
- **工作目录兜底**：未提供 `working_directory` 时取受信的会话工作区。

### 通知类调度

`schedule_create` 与 `schedule_update` 支持 `action_kind`（`agent_prompt` 为默认，另有 `notice`、`voice_broadcast`）和 `notice_payload`，用于让平台在到点时向某个主体发送通知，而不是执行提示词。

`notice_payload` 只保留后端消费的键，其余丢弃：

| 键 | 约束 |
|----|------|
| `text` | 必填 |
| `target_principal_id`、`title`、`dedup_key` | 非空字符串 |
| `channel` | `auto`、`desktop_ws`、`voice`、`inbox` 之一 |
| `intent` | `info`、`reminder`、`task_result`、`ask`、`report` 之一 |
| `ttl_seconds` | 1–31536000 |
| `deliver_when_offline` | 布尔值 |

- 非 `agent_prompt` 的任务必须带 `notice_payload`；未提供 `prompt` 时以后端要求回填通知的 `text`。`agent_prompt` 任务不携带 `notice_payload`。
- 更新时只提供 `notice_payload` 则沿用任务已有的 `action_kind`；切回 `agent_prompt` 时清空 `notice_payload`，未提供 `prompt` 则回填已保存的提示词。
- `ScheduleRoute.principal_id` 设置后，创建与更新会写入 `principal_id` 作为通知的来源主体，并覆盖模型传入的同名字段；未设置时不发送，由后端取调用账号的默认主体。

### 定时运行的派发与取消

到点后平台下发 `schedule_task.dispatch`，插件解析为 `task_type="schedule"` 的 `TaskDispatch`（带 `schedule_id` 与 `run_record_id`），按 `run_record_id` 去重，受理后自动回 `task.ack`。

平台取消正在执行的定时运行时下发 `schedule_task.cancel`，`ScheduleCancel` 包含 `schedule_id`、`run_record_id`、`cancel_request_id`、`cancel_requested_at` 与原始 `payload`。定时运行没有任务 ID，取消以 `run_record_id` 为锚点。数字员工已把它接到任务执行器：

- 取消先于派发到达时暂存，派发到达后拒绝启动。
- 同一 `cancel_request_id` 重复到达时幂等；运行已处于终态时不做任何事。缺 `run_record_id` 的取消丢弃并告警。
- 重连后经 `schedule_runs.fetch_recent` 回放未完成的取消。
- Worker 停止时的 `cancel_all` 同时取消在途的定时运行。

### 终态回报通道

定时运行的确认与终态回报（`task.ack`、`task.status`、`task.result`、`task.error`）经协同 WS 发送。数字员工为默认任务回报器接线了 WS 发送器，映射关系如下：

| 回报器调用 | 发出的帧 |
|------------|----------|
| `acknowledged()`、`running()` | `task.status`，`status=running` |
| `success()` | `task.result` |
| `failure()` | `task.error` |
| `timeout()` | `task.status`，`status=timeout`，可带 `duration_ms` |
| `cancelled()` | `task.status`，`status=cancelled`，带 `cancel_request_id` |

接线之后**只走 WS，失败不回落 REST**，目的是避免同一份终态经两条通道重复投递。协同插件未启动、套接字不存在或发送失败时，回报抛出异常，任务执行器把该终态记为 `report_unknown`，待 `connection.ready` 后补传；补传只重发回报，不会重新执行任务。没有接线 WS 发送器的 Worker 回退到 REST 的定时运行上报接口。

### 执行侧要点

数字员工的默认任务处理对定时运行使用专门分支：

- **消费快照**：`metadata.reasoning` 仅在显式为 `true` 时开启推理；`metadata.model` 为非空字符串时生效。
- **`request_mode`**：`agent`、`ask`、`plan` 以对应的请求类型发起对话；`command` 把提示词作为命令交给 `shell_exec`，经过与普通工具调用相同的权限、守卫、Hook 与白名单链，结果本地回报，不作为平台工具结果上报。其他取值拒绝执行。
- **超时**：按 `timeout_seconds`（缺省 300 秒）限制执行。超时只中断本地执行，不向服务端取消可能已冻结的循环，并回报独立的 `timeout` 终态。
- **结果文本**：`text` 为去除 think 块后的全文；`summary` 取最后一条可见回复（去除 think 块，最多 100 字）。新建会话执行后，会话标题设为「定时任务标题：{任务名}」。
- **执行中断连**：运行保持 `running`，按 10 轮阶梯等待重连（首次立即检查，之后依次等待 1、2、5、10、20、30、30、30、30 秒）。运行记录已是终态时静默停止；本地执行已结束时放弃，且不向服务端发送取消；只有因网络冻结、无需用户确认的检查点才会续跑，并且不重发提示词。剩余时间预算耗尽时回报 `timeout`。

### 本地定时器

`SchedulePlugin(collaboration)` 是与平台定时任务无关的**进程内**定时器，适合「每隔一段时间对某个任务做一件事并回报」的简单场景：

```python
from taiyiagent import SchedulePlugin

timers = SchedulePlugin(collaboration)


async def tick() -> None:
    await collaboration.send_task_status("task-1", "running")


timers.schedule("task-1", tick, initial_delay=5.0, period=60.0)
timers.schedule_once("task-2", tick, delay=10.0)
# ...
timers.cancel("task-1")
await timers.aclose()
```

- `schedule(task_id, task, *, initial_delay, period)`：`initial_delay` 必须非负，`period` 必须为正。回调抛异常时记录日志并发送 `task.error`（文本已脱敏），定时继续。
- `schedule_once(task_id, task, *, delay)`：只执行一次，成功后发送 `task.result`（结果为字符串 `"completed"`），失败时发送 `task.error`。
- 同一 `task_id` 重复登记时，前一个定时器被取消并替换。`aclose()` 取消全部定时器，可重复调用。

这些回报不带版本号，也不会进入任务状态机；需要按平台状态机执行任务时请使用数字员工。

## 派发待办与发送知会

让另一个主体（人或智能体）执行一项任务，或者向它发送一条没有任务生命周期的知会，走的是 REST，而不是协同 WS。入口在 `DigitalWorker` 上：

```python
from taiyiagent.worker import NoticeCreate, NotificationPolicy, TodoCreate

task = await worker.dispatch_todo(TodoCreate("principal-b", "整理日报", flow_id="flow-1"))
await worker.send_notice(NoticeCreate("principal-b", "日报已生成", intent="task_result"))
policy = await worker.notification_policy("principal-b")
await worker.update_notification_policy("principal-b", NotificationPolicy(("desktop_ws",)))
```

- 接口为 `POST /api/v1/agents/client/principals/todos`、`POST .../notices` 与 `GET|PUT .../{principal_id}/notification-policy`。
- `dispatch_todo` 返回的待办 ID 进入有界的内存登记表（1000 条，重启后丢失），之后该待办的结果通知只更新 `worker.dispatched_todo_status(task_id)`。知会不登记任何本地状态。
- **带 `tyac-` 接入凭证时这些调用在本地被拒绝**（抛 `ConfigurationError`，不发起请求），因为该接口不在后端对接入凭证开放的范围内。请使用账号凭证的 Worker 发起。
- 纯粹的 `CollaborationPlugin` 不提供这些方法；接收 `todo` 派单则与接收其他协同任务相同（`task_kind="todo"`）。随待办下发的执行选项如何生效、结果文本取哪一段，见[数字员工](digital-worker.md#任务路由)。

## 限制与安全注意

- **凭证**：`api_key`、令牌与接入凭证只经请求头发送，不进入 URL。连接失败的摘要、`task.error` 的文本与异常消息都经过脱敏处理，但回调收到的载荷是平台原文，自己记录日志时请注意其中可能含有的业务信息。
- **去重状态不持久化**：派单版本、已见通知、恢复通知认领都保存在进程内存中且有上限，重启后清空。需要跨重启保证时以平台快照为准。
- **单实例假设**：同一组 `client_id`/`device_id` 只应有一个连接实例。用同一标识启动多个进程时，平台把任务派发给哪一个连接是不确定的。
- **处理回调会占用接收循环**：除 `on_task` 以外的回调都在接收循环内等待完成。耗时的处理应交给后台任务，否则会推迟同连接上后续事件的分发。
- **回执语义**：发送方法的返回值只表示已写入套接字。需要确认的状态（取消终态、恢复通知回执）必须由调用方按回执结果处理失败。
- **不支持自我升级**：`release.push` 只做观察。

## 常见误区

- **以为构造插件就会连接。** 连接只在 `await collaboration.start()` 之后建立，且要等到 `connection.ready` 才可用；在此之前发送方法返回 `False`。
- **忘记设置 `client_type`。** 直接构造插件时默认是 `text`，而数字员工按认证形态推导为 `agentbot` 或 `assistant`。自报类型与凭证形态不符时，平台可能拒绝连接或不向该终端派发某些任务。
- **以为重连有次数上限。** 只要不关闭、不被踢、不触发许可终端数上限，插件会一直以最长 60 秒的间隔重连。
- **在 `on_task_dispatch` 中执行任务。** 它的返回值表示是否受理，并在接收循环内等待；应快速返回 `True`，把执行交给 `on_task` 或自己的后台任务。返回 `False` 会撤销受理，平台会再次派发。
- **以为插件会自动回报任务状态。** 插件只发送受理的 `task.ack`。`running` 与终态要由调用方发送，否则任务在平台上停留在已受理状态。
- **把 REST 与 WS 的已读标识混用。** `mark_notification_read` 用 `delivery_id`，`NotificationClient.mark_read` 用 `notification_id`。
- **以为离线通知会自动补回。** 手动使用插件时，需要在就绪回调中调用 `fetch_recent_notifications`；数字员工才会自动完成这一步。
- **以为恢复请求回调返回就算完成。** 平台以回执为准，没有送达回执的通知会被反复重投。
- **让定时运行回报回落 REST。** 接线 WS 发送器之后，WS 失败只会进入待补传状态，不会改走 REST，这是为了避免终态重复投递。
- **用本地 `SchedulePlugin` 代替平台定时任务。** 它只是进程内定时器，任务定义不保存在平台，进程重启后不会恢复。
