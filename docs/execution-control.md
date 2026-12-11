# 执行控制与恢复

执行控制区分服务端操作、本地资源中断和明确的新 run。恢复的第一原则是：状态未知或工具副作用不确定时，不通过重跑任务猜测结果。

## 操作语义

| 操作 | 是否调用服务端 | 是否创建新 run | 说明 |
|------|----------------|----------------|------|
| `pause()` | 是 | 否 | 暂停当前执行 |
| `cancel()` | 是 | 否 | 取消当前执行并清理本地流 |
| `interrupt()` | 否 | 否 | 只中断本地执行与资源 |
| `attach()` | 是 | 否 | 重接原 run |
| `resume()` | 是 | 否 | 恢复可续跑 checkpoint |
| `retry()` | 是 | 是 | 按平台持久化状态续做或重发输入 |
| `repeat()` | 是 | 是 | 复用上一轮输入模板 |

取消、确认暂停与 interrupt 置位本轮工具取消标记后，在途工具的迟到结果按代次 + 取消标记 + 会话状态（PAUSING/PAUSED/CANCELLED/INTERRUPTED）短路丢弃，不再 REST 回传——服务端会在取消/暂停检查点把未完成调用标记为 cancelled。取消标记在新建流时单点重置，旧轮工具上下文仍持有已取消的旧标记。

### 本地 pause 的终态化与回调内控制调用

`pause()` 返回 `pause_requested` 后会话进入 `PAUSING`；服务端用户暂停检查点事件（`agent_loop_checkpoint_created`，`pause_reason=user`）到达即终态化 `PAUSED`。若检查点事件丢失（跨实例发布失败）而流以 close 结束，该 close 同样视为持久暂停确认，终态化 `PAUSED` 而非 `DONE`（对齐 Java `finalizeUserPause`/`handleStreamClose`）。

工具分派与事件流读取并发执行：等待审批的工具不会阻塞流读取，因此可以在 `StreamHook.on_event` 等消费者回调里直接 `await session.pause()` / `session.cancel()`——控制调用能正常观察服务端检查点/close，不会与审批等待互相死锁。消费者读到工具事件后可立即 `approve(call_id)`/`deny(call_id)`（审批请求在事件可见前已注册）。流正常结束（close 或 EOF）时，在飞工具会先完成 REST 结果回报再落终态；`interrupt()`、失败与新流启动则直接取消在飞工具任务，迟到结果按上述短路规则丢弃。

### Worker 任务取消的执行方确认通道

Worker 收到平台取消后以 `PlatformTaskReporter.cancelled` 向平台确认。**非 schedule 任务的确认通道为协同 WS `task.status(status=cancelled)`**（对齐 Java `0a75f3a` D-AI4-CANCEL：后端 REST PATCH 的 status 枚举不含 cancelled，PATCH 会被 422 拒绝；WS 通道由后端 `_resolve_feedback_status` 允许 cancelled 并幂等落库）。WS 未连接或发送器未接线时抛异常进入 `REPORT_UNKNOWN`，`connection.ready` 后由 `flush_unknown_reports()` 补传，不静默丢弃；平台快照已 cancelled 且 `cancel_request_id` 一致时幂等短路不重发。schedule 任务的 cancelled 仍走 Schedule REST report。详见[协同插件](collaboration.md#取消终态确认taskstatus)。

```python
stream = await session.attach()
stream = await session.resume()
stream = await session.resume(checkpoint)
stream = await session.retry()
stream = await session.repeat()
```

## 暂停与恢复示例

```python
checkpoints = await agent.execution.list_resumable(
    await agent.resolve_flow_id(),
    session.session_id,
)
checkpoint = next(
    (item for item in checkpoints if item.run_id == session.run_context.run_id),
    None,
)
if checkpoint is None:
    raise RuntimeError("No resumable checkpoint found")

async for event in await session.resume(checkpoint):
    ...
```

没有可恢复 checkpoint 时应明确失败或交由人工处理，不能改成 `chat()` 伪装恢复。

### 恢复首帧的工具绑定快照

`attach()`/`resume()` 的首帧回放会话快照中的 `available_tools`、`client_mcp_servers` 与技能包（深拷贝，对齐 Java `RunContext`/`recoveryRequest()`）：绑定以 run 开始时的装配结果为准，运行中注册或注销插件不改变恢复首帧。`retry()`/`repeat()` 与执行丢失后的安全 restart 同样回放 `client_mcp_servers` 快照；`available_tools` 则按当前插件重新派生（与 Java 模板回放存在既有偏差，工具集可能随插件注册变化）。无本地工具时 `client_mcp_servers` 保持省略。注意：后端 resume 实际从落库的原始请求恢复工具绑定，恢复首帧的同名字段被服务端忽略——SDK 回放是协议完整性对齐，不改变平台侧绑定。

### attach 到冻结快照不误判完成

attach 时后端会下发 `run_snapshot` 权威态（`run_status` + 最新 checkpoint）。若快照证明 run 冻结在可自动续跑的 ready 检查点（网络冻结场景），attach 流的 `close {run_finished:true}` 只是订阅结束，模型并未继续执行：MANUAL 下会话落 `DISCONNECTED`（可继续 attach 或 `resume(checkpoint)`），AUTO 直接走检查点恢复；`resume()` 或新 start 开始后快照即被消费，恢复执行自身的终态 close 才判 DONE。快照兜底仅限 attach 模式的流：resume 流的终态 close 一律权威判 DONE（即使平台检查点列表消费滞后仍列出同一 ready 检查点），不会反复重连重跑；后续 attach 收到新 `run_snapshot` 会重置消费标志。`run_status=running` 的快照不触发该分支。协议细节见[传输协议参考](protocol.md#attach-快照恢复语义run_snapshot)。

### 服务端优雅停机的网络冻结（Phase 24.4）

服务端 draining 时会先发 `agent_loop_network_freeze_requested`（可带 `retry_after` 秒数），再落一个 `pause_reason=network` 且 `requires_user_resume=false` 的检查点，随后关闭 WS。该关闭**不是执行完成**：

- 本次执行中收到过冻结请求或网络检查点后，无论关闭是否带 `run_finished:true`，会话都落 `DISCONNECTED` 而不是 `DONE`，截断的输出不会被当作成功结果。
- 优先级：用户暂停/取消与工具挂起检查点 > attach 冻结快照 > 网络冻结 > 其他终态错误。冻结后的 license 终态错误仍然失败，不被冻结吞掉。
- MANUAL 下由调用方决定何时 `resume(checkpoint)`/`attach`；AUTO 走检查点恢复，退避时长取「常规退避」与 `retry_after` 的较大者，并以 `recovery_max_backoff` 封顶。503 `server_draining` 响应中的 `retry_after` 同样作为退避下限。
- 关闭码 `1012`（服务重启）视为可恢复断连：MANUAL 下会话落 `DISCONNECTED`，不再按错误失败。
- 冻结标记在下一次新执行开始时清除。

## MANUAL 与 AUTO

默认 `MANUAL`，由调用方决定何时 attach、resume、retry 或 repeat。

AUTO 按有界退避对账，顺序为：

```mermaid
flowchart TD
    A[连接中断] --> B[查询平台执行状态]
    B --> C{原 run 仍活跃?}
    C -->|是| D[attach 原 run]
    C -->|否| E{存在可恢复 checkpoint?}
    E -->|是| F[resume checkpoint]
    E -->|否| G{明确执行丢失且无副作用不确定?}
    G -->|是且配置允许| H[安全 start]
    G -->|否或状态未知| I[停止自动恢复并报告]
```

平台不可达、状态未知、存在 waiting/pending/uncertain 工具副作用或未确认结果未持久化时，禁止自动 start。

### 恢复租约与建流超时

AUTO 对账、`resume(checkpoint)` 与 `resume()` 发现三条恢复路径统一受进程内 checkpoint 租约保护：键为 `session_id/checkpoint_id`，默认 TTL 5 分钟，原子获取、持有者匹配释放、过期可接管。租约贯穿整个恢复执行期，流事件续租，终态、暂停或断连时释放。租约被其他恢复持有时本轮退避重试，不并行重入同一 checkpoint。

RESUMING 建流后 `resume_establish_timeout`（默认 60 秒，0 禁用）内未收到首个流事件，按可恢复错误退避重试；不创建新执行。

## License 授权硬限制

平台授权到期（含宽限期耗尽与授权尚未生效）会硬阻断核心业务入口。SDK 按结构化信号识别三类拒绝，映射为公共异常并保留 detail/code：

| 信号 | 映射 | 行为 |
|------|------|------|
| REST run/SSE 入口 HTTP 403，detail 精确等于后端授权守卫常量（已到期/尚未生效两条文案） | `LicenseExpiredError`（`code="license_expired"`，detail 保留原文案） | 会话置 ERROR，不重试、不换牌（仅 401 触发一次换牌）、不恢复 |
| REST run/SSE 入口其他 HTTP 403（权限、配额等，detail 不匹配授权常量） | `ApiError(status_code=403)` | 不重试、不换牌、不恢复 |
| 对话流 error 事件 `data.type="license_expired"`（随后 close 4003） | `LicenseExpiredError`（`code="license_expired"`） | 会话置 ERROR，不触发 AUTO 恢复 |
| 协同 WS `connection.error` 且 `error_code="license_terminal_limit"` | `LicenseTerminalLimitError`（`code="license_terminal_limit"`） | 协同插件停止重连，经 `on_connection_error` 回调通知调用方 |

- 4003 关闭码兜底（error 事件推送失败时）映射为 `StreamClosedError(close_code=4003)`，同样不可恢复；若关闭 reason 中包含后端授权常量文案，终态错误升级为 `LicenseExpiredError`。4003 同时覆盖权限、配额与模型 key 拒绝，这些入口拒绝一律不自动重试。
- REST/SSE 403 的授权识别按**后端授权守卫常量的精确等值匹配**（`产品服务授权已到期，请联系厂商购买授权` / `产品服务授权尚未生效，请核对授权开始时间`，与后端 `settings/utils.py` 及 Java `LicenseExpiredException.isLicenseDetail` 同源），不做子串或模糊文案分支；其他 403 保持 `ApiError`。建议使用方以 `/api/v1/config` 的 license 摘要预检。
- `DigitalWorker` 启动拉取 `/config` 时若 `license.expired=true`，经 `WorkerHook.on_error("license", LicenseExpiredError(...))` 发出**非阻塞到期预警**（`/config` 为授权豁免入口，摘要仅展示级），不阻断启动；对话与任务执行仍会在入口被 403 硬拒绝。
- `LicenseError`（`LicenseExpiredError`/`LicenseTerminalLimitError` 的基类）属于不可恢复错误：不触发自动重试、换牌重试或恢复 start。
- **门控只拦新执行入口**：授权到期不阻断在途执行的 attach/resume、执行控制与工具结果回报；执行丢失后的安全 start 会命中 403 并失败关闭。到期时平台可能在已生成回答尾部追加警示文本（普通 message 文本，不是 error 事件），SDK 按正常文本透传。
- `probes.version()` 返回的 `support`/`end` 字段携带授权信息与服务截止时间，可作为 `/config` license 摘要之外的预检来源。

### 授权摘要预检

`ServiceConfig.license()` 返回 `LicenseSummary | None`（服务端未提供时为 `None`，前向兼容）：

```python
config = await agent.get_service_config()
summary = config.license()
if summary is not None and summary.expired:
    ...  # 授权已到期或尚未生效，提示运维处置
```

字段：`start_time`/`end_time`（`None` 表示永久）、`user_limit`（-1 不限）、`user_count`、`terminal_limit`（= `user_limit × 3`，-1 不启用）、`expired`、`licensed`（`False` 表示无授权码或校验降级宽限试用）。

### 运维处置

- **到期/尚未生效**：联系厂商续购或核对授权开始时间；`/version`、`/config` 等自救入口不受阻断，可用于诊断。
- **终端数超限**：减少在线终端连接，或扩容授权用户数（全局终端上限 = 用户数上限 × 3）；协同插件不会反复重连冲击平台。
- **用户数上限**：仅拦截平台新建用户入口，与 SDK 运行无关。
- 真实授权环境的拒绝矩阵验收待使用方执行。

## 工具结果 Outbox

工具结果采用先持久化、后 REST 回报：

1. 保存有界瞬态结果或 checkpoint 记录。
2. 调用唯一工具结果 REST 端点。
3. 网络失败保留记录并按预算补传。
4. 补传只提交已保存结果，不重新执行工具。
5. 重试耗尽或结果冲突进入死信并告警。

```python
agent = TaiyiAgent(..., state_dir="./agent-state")
```

重启后的 IDLE 会话可通过 `recover_report(entry)` 重新对账并提交保存的 checkpoint 结果。已持久化不等于平台已接收。

Outbox 有单条字节、条目数、总字节和重试上限；损坏记录隔离。workspace/state 不保存权威业务结果或长期任务历史。

死信不是终局：`agent.reconcile_dead_letters()` 用 `agent.tool_call_records` 查询平台工具调用记录，按三裁决分类——平台全部接收（RECEIVED）删除本地死信、平台暂停冻结或已取消（DISCARD_PAUSED）丢弃、缺记录或状态未知（UNKNOWN）保留人工对账。只分类不重放，不重新执行工具；检查点补传只重放 outstanding（waiting/uncertain）条目，剔除已接收、暂停冻结与已取消的 call_id。

智能体循环被取消后，后端悬空锚点收尾会把在途记录的 message_id 重绑到存活消息，原 message 维度可能查不到记录：对账自动经 `GET /run/tool-calls/{run}/{call}` 按 run/call 键兜底查询，仅 success/error/client_paused/cancelled/waiting/uncertain 等确定性状态用于裁决，其余（含查询失败）保持 UNKNOWN 不重放。迟到结果回报被平台以 400 `tool_call_paused` / `tool_call_cancelled` 拒绝时直接丢弃，不入补偿队列。挂起声明（suspend）死信只在平台证明声明已受理（waiting/uncertain/终态）时关闭，声明本身绝不重放——最终结果经外部回填通道到达。

## 异步 FlowRun 的不确定性

非流式异步 FlowRun 提交只接受有效响应与 task ID。提交结果未知时抛出不确定状态，不自动重新 POST；轮询超时保留 task ID 和取消状态。调用方必须依据平台任务记录对账。
