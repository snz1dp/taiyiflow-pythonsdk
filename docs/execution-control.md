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

死信不是终局：`agent.reconcile_dead_letters()` 用 `agent.tool_call_records` 查询平台工具调用记录，按三裁决分类——平台全部接收（RECEIVED）删除本地死信、平台暂停冻结（DISCARD_PAUSED）丢弃、缺记录或状态未知（UNKNOWN）保留人工对账。只分类不重放，不重新执行工具；检查点补传只重放 outstanding（waiting/uncertain）条目，剔除已接收与暂停冻结的 call_id。

## 异步 FlowRun 的不确定性

非流式异步 FlowRun 提交只接受有效响应与 task ID。提交结果未知时抛出不确定状态，不自动重新 POST；轮询超时保留 task ID 和取消状态。调用方必须依据平台任务记录对账。
