# 执行控制与恢复

一次智能体执行可能持续几分钟到一小时，中间会遇到：调用方想暂停或取消、网络断开、平台重启、工具需要等待外部审批、工具结果回报失败。本页说明 SDK 在这些情况下提供的操作、它们的精确语义，以及 SDK 如何在不产生重复副作用的前提下恢复执行。

核心原则只有一条：**状态未知或工具副作用不确定时，不通过重跑来猜测结果**。所有恢复路径都围绕平台已持久化的事实（run 状态、检查点、工具调用记录）做对账，而不是「再发一遍看看」。

## 三类操作

执行控制方法看起来相似，但作用对象完全不同。先分清它们分别影响服务端 run、本地资源，还是创建新执行：

| 操作 | 调用服务端 | 创建新 run | 前置状态 | 作用 |
|------|------------|------------|----------|------|
| `pause()` | 是 | 否 | `CONNECTING`/`STREAMING`/`TOOL_CALLING` | 暂停当前执行，落 `PAUSED` |
| `cancel()` | 是 | 否 | 执行中、`PAUSED`、`SUSPENDED`、`DISCONNECTED` 等 | 取消当前执行并清理本地资源，落 `CANCELLED` |
| `interrupt()` | 否 | 否 | 任何未结束状态（`PAUSED`/`SUSPENDED` 下为空操作） | 只中断本地执行与资源，落 `INTERRUPTED` |
| `attach()` | 是 | 否 | `PAUSED`/`SUSPENDED`/`DISCONNECTED`/`ERROR` 且已知 `run_id` | 重新订阅原 run 的事件 |
| `resume()` / `resume(checkpoint)` | 是 | 否 | `resume(checkpoint)` 额外允许 `IDLE` | 从平台检查点续跑原 run |
| `retry()` | 是 | 是 | `DONE`/`ERROR`/`CANCELLED`/`DISCONNECTED`/`INTERRUPTED` | 新 run：续做或重发上一条输入 |
| `repeat()` | 是 | 是 | 同 `retry()`（`PAUSED`/`SUSPENDED` 下先自动取消） | 新 run：用上一条输入重做 |

```python
stream = session.chat("...")  # 新执行
stream = await session.attach()  # 重接原 run
stream = await session.resume()  # 自动查找并恢复检查点
stream = await session.resume(checkpoint)
stream = await session.retry()
stream = await session.repeat()
```

`attach()`/`resume()` 不创建新执行，因为原 run 的上下文、已生成的消息与已完成的工具调用都保存在平台上，重接或从检查点续跑即可继续。`retry()`/`repeat()` 则是明确的「再来一次」：平台上的原 run 已经结束或无法续跑，必须创建新的 run，模型会重新规划。

## 暂停、取消与中断

```mermaid
sequenceDiagram
    participant C as 调用方
    participant S as AgentSession
    participant T as 平台
    C->>S: await session.pause()
    S->>T: POST /api/v1/run/sessions/{sid}/pause
    T-->>S: status=pause_requested
    S-->>C: 返回结果，状态 PAUSING
    T-->>S: 检查点消息 agent_loop_checkpoint_created，pause_reason=user
    S->>S: 取消在途工具，落 PAUSED，结束当前流
    C->>S: await session.resume(checkpoint)
    S->>T: 查询检查点、获取恢复租约、发送 resume 首帧
    T-->>S: 续跑事件
    S-->>C: 新的 SessionStream，RESUMING 后进入 STREAMING
```

### pause()

`await session.pause()` 返回 `AgentLoopControlResult`（含 `status`、`request_id`、可选 `checkpoint_id`）。调用后会话立即进入 `PAUSING`，再由流上的事实终态化：

- 服务端回 `status="paused"`：SDK 立即落 `PAUSED` 并结束当前流。
- 服务端回 `pause_requested`（暂停已受理）：会话保持 `PAUSING`，直到流上出现 `agent_loop_checkpoint_created`（`pause_reason=user` 或 `requires_user_resume=true`）才落 `PAUSED`。如果该检查点事件丢失，服务端在暂停检查点后关闭流，这次 `close` 同样被视为持久暂停确认，落 `PAUSED` 而不是 `DONE`。
- REST 请求失败：状态回滚到调用前的状态，异常抛给调用方。

平台落下的检查点带有 `requires_user_resume=true`，表示该 run 只能由用户显式 `resume()` 继续，不会被自动恢复。

### cancel()

`await session.cancel()` 先置位本轮工具取消标记，再请求服务端取消，然后本地落 `CANCELLED`：未决审批全部以「Cancelled by user」拒绝，在途工具任务被取消，流结束并触发 `SessionHook.on_interrupt`。返回值 `AgentLoopControlResult` 中的 `subtask_cancel_requested`/`subtask_cancel_pending`/`subtask_cancel_failed` 描述该 run 派发的子任务取消情况。

对 `DONE`、`IDLE` 等已结束的状态调用 `cancel()` 抛 `SessionConflictError`。

### interrupt()

`await session.interrupt()` 只作用于本地：取消在途工具、拒绝未决审批、结束流、落 `INTERRUPTED`。平台上的 run 不受影响，仍在执行。它适合「本地不再关心这次执行」的场景；如果希望平台也停下来，必须调用 `cancel()`。

对 `PAUSED` 或 `SUSPENDED` 会话，`interrupt()` 是空操作：这两种状态下 run 在平台侧处于冻结，本地中断不应破坏冻结，之后仍可 `resume()`。

### 工具取消标记与迟到结果

取消、确认暂停与 interrupt 都会置位本轮的工具取消标记。标记置位后，仍在执行的工具通过 `ToolExecutionContext.cancellation_requested()` 可以感知并自行提前退出；即使工具没有检查该标记，其迟到结果也会在回报前被丢弃——SDK 按「恢复代次是否变化、取消标记、会话状态」三项判断，命中任一项即不回传平台。原因是服务端在取消或暂停检查点会把未完成的调用标记为 cancelled，迟到的结果只会造成状态冲突。取消标记在下一次新建流（start/resume/restart）时重置。

## 工具调用与控制调用的并发关系

工具派发与事件流读取是并发执行的：读到 `client_tool`/`mcp_tool`/`built_in` 事件后，SDK 先同步把会话标记为 `TOOL_CALLING`（这样即使流紧跟着结束，恢复逻辑也知道发生过工具调用），再把执行交给独立任务，生产者继续读流。这带来三个可直接依赖的行为：

- 等待审批的工具不会阻塞流读取。你可以在 `StreamHook.on_event` 这样的消费者回调里直接 `await session.pause()` 或 `await session.cancel()`，控制调用能正常等到服务端的检查点或关闭，不会与审批等待互相死锁。
- 读到工具事件后可以立即 `approve(call_id)`/`deny(call_id)`：SDK 在把工具事件放入队列前，会让派发任务先登记审批请求。
- 流正常结束（收到 `close` 或 EOF）时，SDK 先等待在途工具完成 REST 结果回报，再落终态，因此已执行的工具结果不会因为流结束而丢失。`interrupt()`、失败与新流启动则直接取消在途工具任务，其结果按上述规则丢弃。

## 检查点

检查点是平台在暂停、工具挂起、网络冻结时持久化的续跑点。`agent.execution.list_resumable(flow_id, session_id)` 返回当前客户端可见的检查点（`ResumableCheckpoint`），关键字段：

| 字段 | 含义 |
|------|------|
| `id` / `version` / `run_id` | 检查点标识、版本与所属 run；`resume()` 首帧同时携带 `id` 与 `version` |
| `status` | `paused`（用户暂停）、`ready`（可自动续跑）；`waiting` 检查点不在返回集内 |
| `pause_reason` | `user`、`network`、`tool_suspend` |
| `requires_user_resume` | 为 `True` 时只能由用户显式恢复，自动恢复遇到它会落 `PAUSED` |
| `waiting_call_ids` / `pending_call_ids` / `uncertain_call_ids` | 仍未拿到最终结果或结果不确定的工具调用 |
| `last_submission_id` / `last_submission_hash` | 平台已接收的最近一次检查点结果提交，用于幂等判断 |

**选择规则**。`resume()` 不传检查点时，SDK 查询列表后按以下顺序选择：会话已知 `checkpoint_id` 则取同 id 的；否则已知 `run_id` 则取同 run 的；两者都没有时，仅当列表恰好只有一条才使用它。找不到时抛 `RecoveryError("No resumable checkpoint found")`，会话状态回滚。

**校验规则**。显式传入的检查点必须满足：`id` 与 `run_id` 非空；检查点的 `session_id`（若有）与当前会话一致；已知 `run_id` 时检查点的 `run_id` 与之一致；`status` 不是 `waiting`。违反时抛 `RecoveryError`。

## 暂停与恢复示例

```python
from taiyiagent import SessionState, TaiyiAgent


async def pause_then_resume(agent: TaiyiAgent) -> None:
    session = agent.session()
    async for event in session.chat("请分步骤分析这个问题，每一步都单独成段。"):
        if event.message_text is not None:
            print(event.message_text, end="", flush=True)
            await session.pause()
            break

    if session.state is not SessionState.PAUSED:
        return  # 暂停尚未被服务端确认；可稍后再 attach() 观察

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
        if event.message_text is not None:
            print(event.message_text, end="", flush=True)
```

没有可恢复检查点时应当明确失败或交由人工处理，不能改成 `chat()` 重发原输入来「伪装恢复」，那会产生新的执行和重复副作用。

### 恢复首帧的工具绑定快照

`attach()`/`resume()` 的首帧回放会话快照中的 `available_tools`、`client_mcp_servers` 与技能包（深拷贝）：绑定以 run 开始时的装配结果为准，运行中注册或注销插件不改变恢复首帧。`retry()`/`repeat()` 与执行丢失后的安全 restart 同样回放 `client_mcp_servers` 快照；`available_tools` 则按当前插件重新派生，因此工具集可能随插件注册变化。无本地工具时 `client_mcp_servers` 保持省略。

后端的 resume 实际从落库的原始请求恢复工具绑定，恢复首帧里的同名字段会被服务端忽略；SDK 回放快照是为了保持线上请求完整，不改变平台侧绑定。

### attach 到冻结快照不误判完成

attach 时后端会先下发 `run_snapshot`（`run_status` 与最新检查点），这是 run 的权威状态。若快照证明 run 冻结在一个可自动续跑的 `ready` 检查点（典型的网络冻结场景），attach 流随后的 `close {run_finished:true}` 只表示订阅结束，模型并没有继续执行：

- `MANUAL` 下会话落 `DISCONNECTED`，调用方可以继续 `attach()` 观察或 `resume(checkpoint)` 续跑；快照中的检查点 id 与版本已记入 `run_context`。
- `AUTO` 下直接走检查点恢复。
- `resume()` 或新 start 开始后快照即被消费，恢复执行自身的终态 `close` 才判定 `DONE`。

该兜底只适用于 attach 模式的流：resume 流的终态 `close` 一律按权威完成处理，即使平台检查点列表因消费滞后仍列出同一个 `ready` 检查点，也不会反复重连重跑。`run_status=running` 的快照不触发该分支。协议细节见[传输协议参考](protocol.md#事件封套与-11-类事件)。

### 服务端优雅停机的网络冻结

服务端 draining 时会先发 `agent_loop_network_freeze_requested`（可带 `retry_after` 秒数），再落一个 `pause_reason=network` 且 `requires_user_resume=false` 的检查点，随后关闭连接。这次关闭**不是执行完成**：

- 本次执行中收到过冻结请求或网络检查点后，无论关闭是否带 `run_finished:true`，会话都落 `DISCONNECTED` 而不是 `DONE`，被截断的输出不会被当作成功结果。
- 优先级：用户暂停/取消与工具挂起检查点 > attach 冻结快照 > 网络冻结 > 其他终态错误。冻结后的 license 终态错误仍然失败，不被冻结吞掉。
- `MANUAL` 下由调用方决定何时 `resume(checkpoint)`/`attach()`；`AUTO` 走检查点恢复，退避时长取「常规退避」与 `retry_after` 的较大者，并以 `recovery_max_backoff` 封顶。HTTP 503 `server_draining` 响应中的 `retry_after` 同样作为退避下限。
- 关闭码 `1012`（服务重启）视为可恢复断连：`MANUAL` 下会话落 `DISCONNECTED`，不按错误失败。
- 冻结标记在下一次新执行开始时清除。

## 工具挂起与恢复

客户端工具可以返回 `ToolResult.suspended(call_id, result=..., response=..., deadline=...)`，表示「已受理、未完成」：平台把 run 冻结在 `tool_suspend` 检查点，等待外部最终结果（审批投票、提供方回填或 deadline 到期），而不是等待本进程再回报。

对会话状态的影响：

- 收到 `tool_suspend` 检查点且 `checkpoint_status` 不是 `ready` 时，流结束落 `SUSPENDED`；`SUSPENDED` 下 `interrupt()` 为空操作，`cancel()` 仍可取消。
- 同一条流上如果随后到达 `ready` 检查点（外部结果已齐备），会话不再视为挂起，流正常结束落 `DONE`。
- 恢复由平台驱动：结果齐备后平台经协同通道发出 `resume_requested`。SDK 不会对 `waiting` 检查点发起恢复，也不把 `waiting` 视为执行丢失。
- 重启后的进程可用 `session.attach_waiting(run_id)` 被动接纳平台已确认处于 waiting 的 run：不打开流、不回放任何事件，只建立可被 `cancel()` 的本地身份，等待平台的恢复通知再 `resume(checkpoint)`。

挂起结果需要平台 `feature_flags.support_suspend` 为 `true`；`request_user_action` 工具按该标志门控。回填、查询与投票的 REST 接口见[传输协议参考](protocol.md#回填、查询与投票)，多审批人规则见[协同插件](collaboration.md)。

## MANUAL 与 AUTO

`recovery_policy` 默认 `MANUAL`：连接异常后会话落 `ERROR`（或对 `1012`、attach 快照等可恢复断连落 `DISCONNECTED`），由调用方查询平台状态后选择 `attach()`/`resume()`/`retry()`。这适合有人工介入或自有对账逻辑的后台服务。

`recovery_policy="auto"` 时，SDK 在同一个 `SessionStream` 内按有界退避自动对账并重连，调用方只需继续 `async for`。每一轮对账的决策顺序固定：

```mermaid
flowchart TD
    A["连接中断或可恢复错误"] --> B["退避等待后查询平台"]
    B --> C{"存在 paused / ready 检查点?"}
    C -->|是| D{"requires_user_resume?"}
    D -->|是| E["落 PAUSED，停止自动恢复"]
    D -->|否| F["获取检查点租约，发送 resume 首帧"]
    C -->|否| G{"run 或检查点处于 waiting?"}
    G -->|是| H["落 SUSPENDED，等待平台驱动恢复"]
    G -->|否| I{"原 run 仍在执行?"}
    I -->|是| J["attach 原 run"]
    I -->|否| K{"平台标记完成或已取消?"}
    K -->|完成| L["落 DONE"]
    K -->|取消| M["落 CANCELLED"]
    K -->|否| N{"确认执行丢失且可安全重启?"}
    N -->|是| O["用上一条输入安全 start"]
    N -->|否| P["本轮退避后重试，耗尽后落 ERROR"]
```

几点说明：

- **检查点优先于 attach**：存在可用检查点时先尝试 `resume`，因为检查点是平台确认的续跑点；没有检查点但原 run 仍活跃才 `attach`。
- **退避**：第 n 轮等待 `min(recovery_max_backoff, recovery_min_backoff × 2^(n-1))`（默认 0.5 秒、1 秒，上限 5 秒），`retry_after` 提示只会抬高不会缩短等待。`recovery_max_attempts` 默认 2，耗尽后抛 `RecoveryError("Recovery attempts exhausted")`，会话落 `ERROR`。
- **每轮重新解析协议与 Flow**：对账前会刷新 `stream_protocol`，因此服务端在故障期间切换协议也能被跟上。

### 何时禁止自动 start

执行丢失后的「安全 start」只在没有副作用风险时才允许，需同时满足：`auto_restart_on_execution_loss=True`（默认）、存在上一条输入、本次执行期间**没有观察到任何工具调用**、没有结果回报失败留下的未持久化记录，并且检查点不存在或没有任何 `waiting`/`uncertain`/`pending` 调用。任一条件不满足即抛 `RecoveryError("Server execution is no longer safely recoverable")`，交由调用方处理。

平台不可达、会话状态查询失败、run 状态不在已知集合内时，本轮不动作，退避后重试；重试耗尽同样落 `ERROR`。`waiting` 状态永远不会触发 start。

### 不会自动恢复的错误

以下错误即使在 `AUTO` 下也直接落 `ERROR`，不进入对账：`ProtocolError`、`ReportConflictError`、`SessionConflictError`、`LicenseError`，对话 WS 关闭码 `4003`（权限、配额、授权或模型 key 拒绝），以及 HTTP 400/401/402/403/404/422 的 `ApiError`。这些都是重试也不会改变结果的确定性拒绝。此外，工具结果回报失败且未能持久化时，自动恢复被标记为不安全，断连后抛 `RecoveryError("Automatic recovery is unsafe after report failure")`。

### 恢复租约与建流超时

AUTO 对账、`resume(checkpoint)` 与 `resume()` 三条恢复路径统一受进程内的检查点租约保护：键为 `session_id/checkpoint_id`，默认 TTL 5 分钟，原子获取、持有者匹配释放、过期可接管。租约贯穿整个恢复执行期，每个流事件都会续租，落终态、暂停或断连时释放。租约被其他恢复持有时，`resume()` 抛 `SessionConflictError`，AUTO 对账则退避后重试，不会并行进入同一检查点。租约只在进程内有效，跨进程互斥依赖平台侧的 run 状态。

resume/attach 建流后，`resume_establish_timeout`（默认 60 秒，0 禁用）内没有收到首个流事件，按可恢复错误处理：`MANUAL` 下落 `ERROR` 并抛 `RecoveryError`，`AUTO` 下退避后重新对账；不会因此创建新执行。

## License 授权硬限制

平台授权到期（含宽限期耗尽与授权尚未生效）会阻断新执行的入口。SDK 按结构化信号识别这些拒绝，映射为公共异常并保留 detail/code：

| 信号 | 映射 | 行为 |
|------|------|------|
| REST run/SSE 入口 HTTP 403，detail 精确等于后端授权守卫文案（已到期 / 尚未生效两条） | `LicenseExpiredError`（`code="license_expired"`） | 会话置 `ERROR`，不重试、不换牌、不恢复 |
| REST run/SSE 入口其他 HTTP 403（权限、配额等） | `ApiError(status_code=403)` | 不重试、不换牌、不恢复 |
| 对话流 `error` 事件 `data.type="license_expired"`（随后以 4003 关闭） | `LicenseExpiredError` | 会话置 `ERROR`，不触发 AUTO 恢复 |
| 协同 WS `connection.error` 且 `error_code="license_terminal_limit"` | `LicenseTerminalLimitError`（`code="license_terminal_limit"`） | 协同插件停止重连，经 `on_connection_error` 回调通知调用方 |

- 关闭码 4003 兜底（error 事件推送失败时）映射为 `StreamClosedError(close_code=4003)`，同样不可恢复；若关闭原因中包含后端授权文案，终态错误升级为 `LicenseExpiredError`。4003 同时覆盖权限、配额与模型 key 拒绝，这些入口拒绝一律不自动重试。
- REST/SSE 403 的授权识别按后端授权守卫文案的**精确等值匹配**（`产品服务授权已到期，请联系厂商购买授权` / `产品服务授权尚未生效，请核对授权开始时间`），不做子串或模糊匹配；其他 403 保持 `ApiError`。
- `DigitalWorker` 启动拉取 `/config` 时若 `license.expired=true`，经 `WorkerHook.on_error("license", LicenseExpiredError(...))` 发出非阻塞的到期预警（`/config` 是授权豁免入口，摘要仅展示级），不阻断启动；对话与任务执行仍会在入口被拒绝。
- `LicenseError`（两个授权异常的基类）属于不可恢复错误：不触发自动重试、换牌重试或恢复 start。
- **只拦新执行入口**：授权到期不阻断在途执行的 attach/resume、执行控制与工具结果回报；执行丢失后的安全 start 会命中 403 并失败关闭。到期时平台可能在已生成回答的尾部追加警示文本（普通 `message` 文本，不是 error 事件），SDK 按正常文本透传。
- `agent.probes.version()` 返回的 `support`/`end` 字段携带授权信息与服务截止时间，可作为 `/config` license 摘要之外的预检来源。

### 授权摘要预检

`ServiceConfig.license()` 返回 `LicenseSummary | None`（服务端未提供时为 `None`）：

```python
config = await agent.get_service_config()
summary = config.license()
if summary is not None and summary.expired:
    ...  # 授权已到期或尚未生效，提示运维处置
```

字段：`start_time`/`end_time`（`None` 表示永久）、`user_limit`（-1 不限）、`user_count`、`terminal_limit`（= 用户数上限 × 3，-1 不启用）、`expired`、`licensed`（`False` 表示无授权码或校验降级宽限试用）。

### 运维处置

- **到期或尚未生效**：联系厂商续购或核对授权开始时间；`/version`、`/config` 等入口不受阻断，可用于诊断。
- **终端数超限**：减少在线终端连接，或扩容授权用户数（全局终端上限 = 用户数上限 × 3）；协同插件不会反复重连冲击平台。
- **用户数上限**：只拦截平台新建用户入口，与 SDK 运行无关。

## 工具结果 Outbox

工具结果采用「先持久化、后 REST 回报」：

1. 工具返回结果后，SDK 先把它作为一条瞬态记录写入 Outbox（`CLIENT_TOOL_RESULT`，以 `run_id + call_id` 去重）。
2. 调用工具结果端点 `POST /api/v1/agents/client/call/result`。
3. 网络失败或 5xx/408/429 时记录保留，按指数退避（0.5 秒起，上限 300 秒）补传，单次派发内最多重试 3 次；仍未送达的记录在会话下一次 `attach()` 打开流之前再补传一轮。
4. 补传只提交已保存的结果，**不重新执行工具**。
5. 请求本身有缺陷（其他 4xx，如 `tool_call_success_required`）或重试预算耗尽时进入死信；平台以 400 `tool_call_paused` / `tool_call_cancelled` 拒绝的迟到结果直接丢弃，不入补偿队列。

```python
agent = TaiyiAgent(..., state_dir="./agent-state")  # 文件 Outbox，进程重启后保留
```

Outbox 默认上限为 1000 条、单条 1 MiB、总计 16 MiB、每条最多重试 32 次，可通过 `OutboxLimits` 调整；文件 Outbox 启动时把损坏、超大或身份不符的记录移入 `quarantine/` 目录，中断在「上报中」状态的记录回到待上报。Outbox 只保存瞬态的未确认结果，workspace 与 state 目录不保存权威业务结果或长期任务历史。

**已持久化不等于平台已接收**。进程重启后，IDLE 会话可通过 `recover_report(entry)` 重新对账并提交保存的检查点结果；`await agent.flush_resume_reports()` 会为当前 Flow 下所有到期的检查点提交自动完成这一过程（跳过已有活跃会话的条目，死信先经对账）。两者都不会执行任何工具。

### 死信对账

死信不是终局。`await agent.reconcile_dead_letters()` 用 `agent.tool_call_records` 查询平台工具调用记录，按三种裁决分类：

| 裁决 | 平台记录状态 | 处理 |
|------|--------------|------|
| `RECEIVED` | 相关调用全部已接收结果 | 删除本地死信 |
| `DISCARD_PAUSED` | 存在暂停冻结（`client_paused`）或已取消的调用 | 丢弃本地死信 |
| `UNKNOWN` | 缺记录或状态不确定 | 保留，等待人工对账 |

对账只分类、不重放，不会重新执行工具；返回本次解决的条目数。智能体循环被取消后，后端会把在途记录的 `message_id` 重绑到存活消息，按原 message 可能查不到记录；对账会再按 run/call 键兜底查询，且只有 `success`/`error`/`client_paused`/`cancelled`/`waiting`/`uncertain` 这些确定性状态才用于裁决。挂起声明（suspend）死信只在平台证明声明已受理时才关闭，声明本身绝不重放——最终结果经外部回填通道到达。

检查点结果提交（`CHECKPOINT_TOOL_RESULTS`）沿用同样的幂等规则：同一 `submission_id` 与同一内容在平台侧是空操作，内容不同则拒绝；SDK 在恢复前会对照检查点的 `last_submission_id`/`last_submission_hash`，已接收的提交直接删除，版本不一致或检查点已取消/过期则转入死信并抛 `ReportConflictError`。

## 异步 FlowRun 的不确定性

非流式的 `FlowRunClient`（用 `FlowRunClient(agent.rest)` 构造）提供同步运行、异步提交与轮询。异步提交 `submit_async()` 只接受 HTTP 202 与有效 `task_id`；请求失败、状态码不是 202、响应无 `task_id` 或不是 JSON 时抛 `SubmissionUnknownError`，表示提交结果未知，SDK 不会自动重新 POST，调用方必须依据平台任务记录对账。

`await_task(task_id, options=FlowRunPollOptions(), cancellation_requested=None)` 以 `poll_interval`（默认 2 秒）轮询，到达 `success`/`failed`/`cancelled` 即返回；超过 `overall_timeout`（默认 300 秒）时先尽力发出取消请求，再抛出携带 `task_id` 与取消状态的 `FlowRunTimeoutError`。

## Worker 任务取消的确认通道

数字员工收到平台取消后需要向平台确认终态。非 schedule 任务的确认优先走 REST `POST /api/v1/agents/client/collaborations/{task_id}/feedback`，REST 未受理时回落协同 WS 的 `task.status(status=cancelled)`：后端任务状态更新接口的枚举不含 cancelled，直接提交会被 422 拒绝。协同 WS 未连接或发送器未接线时，任务进入 `REPORT_UNKNOWN`，连接就绪后由 `flush_unknown_reports()` 补传，不会静默丢弃；平台快照已是 cancelled 且 `cancel_request_id` 一致时幂等短路。schedule 任务的 cancelled 仍走 schedule 的 REST 回报。详见[协同插件](collaboration.md#取消终态确认-rest-feedback-优先-ws-兜底)与[数字员工](digital-worker.md)。

## 常见误区

- **把 `interrupt()` 当成取消**。它只断开本地；平台上的 run 继续执行并继续消耗配额。需要停止执行用 `cancel()`。
- **断线后直接 `retry()`**。`retry()` 创建新 run；原 run 可能仍在平台上执行，会造成两个 run 并行写同一会话。先 `attach()` 或查询 `agent.session_api.get(flow_id, session_id)` 对账。
- **用 `chat()` 重发原输入来恢复**。这与 `retry()` 一样会创建新执行，且绕过了恢复路径携带的检查点与工具结果，副作用会被重复。
- **`pause()` 返回后立刻认为已暂停**。返回 `pause_requested` 时会话仍是 `PAUSING`，要等到 `PAUSED` 才能安全地 `resume()`；在 `PAUSING` 下调用 `resume()` 会抛 `SessionConflictError`。
- **期望 `attach()` 产生新输出**。原 run 已结束或处于冻结时，attach 流会很快关闭，这是正常现象；需要续跑用 `resume(checkpoint)`。
- **在 `AUTO` 下关闭 `auto_restart_on_execution_loss`** 仍期望断线后自动续跑。该开关只影响「执行丢失且从未调用工具」的场景；有检查点时恢复不受它影响。
- **工具回报报错后重新执行工具**。结果已在 Outbox 中，重启后用 `flush_resume_reports()` 或 `reconcile_dead_letters()` 补传与对账即可。

出现恢复相关报错时，按[故障排查](troubleshooting.md#二、流中断与恢复)逐项核对守卫条件。
