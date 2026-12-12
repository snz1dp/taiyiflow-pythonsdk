# 可观测性

SDK 提供三层互补的可观测能力，全部**默认关闭或零副作用**，由调用方显式启用：

| 层 | 入口 | 用途 |
|----|------|------|
| 结构化日志 | `setup_json_logging(level, stream)` | 把 `taiyiagent` 命名 logger 输出为 JSON 行，接入既有日志管线 |
| Worker 事件回调 | `WorkerHook.on_event(WorkerEvent)` | 连接、任务、Outbox、错误四类事件，接入告警系统 |
| OpenTelemetry（可选 extra） | `taiyiagent.otel.setup(agent=..., worker=...)` | 分布式追踪 span 与指标 metric，接入 OTLP/Jaeger/Prometheus |

三者互不依赖：只装核心包也能用前两层；第三层需要 `otel` extra。选择建议：排查单次问题用日志；需要对连接中断、Outbox 死信、drain 超时等状态做告警用事件回调或健康检查；需要看一次对话或一个任务内部的耗时分布、并与上游调用关联时用 OpenTelemetry。

## 日志

### Logger 命名

SDK 库代码任何路径都不配置全局 logging，只使用命名 logger。所有 logger 都在 `taiyiagent` 命名空间下，名称等于模块路径，便于按组件调节级别或过滤：

| Logger | 负责的组件 |
|--------|------------|
| `taiyiagent.agent` | `TaiyiAgent` 门面、配置与资源所有权 |
| `taiyiagent.session` | 会话状态机、流消费与恢复 |
| `taiyiagent.transport.flow_run`、`taiyiagent.transport.protocol` | FlowRun 传输与协议探测 |
| `taiyiagent.tools.dispatch`、`taiyiagent.tools.reconciler` | 工具调度链与结果补传对账 |
| `taiyiagent.plugins.manager`、`taiyiagent.plugins.media` | 插件管理与媒体理解 |
| `taiyiagent.skills.providers`、`taiyiagent.instructions` | 技能来源与项目指令 |
| `taiyiagent.mcp.http` | Streamable HTTP MCP |
| `taiyiagent.collaboration.client`、`taiyiagent.collaboration.schedule` | 协同 WS 与定时任务 |
| `taiyiagent.worker` | Worker 主流程与 CLI |
| `taiyiagent.worker.tasks`、`session_tasks`、`subtasks`、`reconcile`、`credentials`、`health` | 任务执行、会话任务、子任务、对账、凭证与健康检查端点 |

日志级别的使用约定：`INFO` 记录 Worker 启动、停止、健康检查监听等生命周期事件；`WARNING` 记录已自动处理或已隔离的异常情况（协议回退、配置读取失败、Hook 回调失败、队列溢出、协同消息非法等）；`ERROR`（带堆栈，即 `logger.exception`）记录工具执行失败、会话 Hook 失败、检查点提交失败等已经作为失败结果处理或无法在本地恢复的错误，以及导致 Worker 进程退出的启动失败；`DEBUG` 记录恢复轮次等诊断细节。SDK 自身不使用 `CRITICAL`。

### 方式一：输出 JSON 行

嵌入应用显式调用一次即可把整个命名空间路由为 JSON 行：

```python
import asyncio

from taiyiagent import TaiyiAgent, setup_json_logging


async def main() -> None:
    setup_json_logging("INFO")  # 默认 stdout
    agent = TaiyiAgent(base_url=..., api_key=..., flow_id=...)
    try:
        # ...
        pass
    finally:
        await agent.aclose()


asyncio.run(main())
```

`setup_json_logging` 只设置 `taiyiagent` logger 的级别、`propagate=False` 并替换其 handler，**不触碰 root logger**，也不影响其他库。级别接受大小写不敏感的名称（`DEBUG` 到 `CRITICAL`）或 `logging` 数值常量，非法名称抛 `ConfigurationError`。

| 字段 | 说明 |
|------|------|
| `timestamp` | UTC ISO 8601 时间（毫秒精度） |
| `level` | `DEBUG`、`INFO`、`WARNING`、`ERROR`、`CRITICAL` |
| `logger` | logger 名称 |
| `message` | 已脱敏的日志文本 |
| `exception` | 仅异常记录出现，已脱敏的堆栈 |
| `session_id` / `run_id` / `tool_name` / `duration_ms` | 仅当日志调用经 `extra=` 显式提供时出现 |

JSON 行适合被日志代理按字段解析；`logger` 字段可直接用于按组件过滤，`exception` 字段作为独立字段保留，便于在检索系统中按堆栈文本搜索。

### 方式二：保留纯文本日志

如果宿主应用已有统一的文本日志格式，把 `taiyiagent` 命名空间接到自己的 handler 上即可。此时应使用 `RedactingFormatter`（`logging.Formatter` 的即插即用替代），消息与异常 traceback 会统一经过脱敏后再输出：

```python
import logging

from taiyiagent import RedactingFormatter

handler = logging.StreamHandler()
handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
logging.getLogger("taiyiagent").addHandler(handler)
```

库代码不会自动安装任何 formatter；未挂载脱敏 formatter 的文本 handler 会原样输出异常文本，请自行确保 handler 侧脱敏。

需要写入文件轮转或接入结构化日志库时，可单独复用 `JsonLogFormatter` 挂到自己的 handler 上，不必调用 `setup_json_logging`。

### 按组件调整级别

命名空间是普通的 logger 层级，可以用标准 `logging` API 按组件调整，而不影响其他库：

```python
import logging

logging.getLogger("taiyiagent").setLevel(logging.INFO)
logging.getLogger("taiyiagent.transport.protocol").setLevel(logging.DEBUG)
```

注意 `setup_json_logging` 会重设 `taiyiagent` logger 的级别与 handler，因此应在它之后调用上面的调整，或者完全不使用 `setup_json_logging` 而自行配置。

### 脱敏

所有日志消息、异常文本、事件 `message` 字段在输出前都经过同一个脱敏函数，覆盖以下模式：

| 模式 | 示例 |
|------|------|
| `__TOKEN__=` 查询参数的值 | `__TOKEN__=abc` → `__TOKEN__=***` |
| `Authorization: Bearer` / `Basic` 凭证 | `Authorization: Bearer abc` → `Authorization: Bearer ***` |
| `api_key` / `access_token` / `persistent_token` / `result_token` 的键值（含 `-`、`_`、无分隔符与 JSON 引号变体） | `"api_key": "abc"` → `"api_key": "***"` |
| URL 中的用户信息 | `https://user:pass@host` → `https://user:***@host` |

浏览器工具的错误信息另外会把远程 CDP endpoint 与自定义请求头的值替换为占位符。

**脱敏只覆盖已知模式。** Cookie、`X-Credential-*` 身份头、`tyac-` 接入凭证、表单里的密码字段以及自由文本中出现的密钥都不会被识别。业务扩展、Hook 与自定义任务处理器不得把令牌、credential headers 或用户敏感正文写入日志；同时应避免用 `print` 或 root logger 绕开命名空间输出敏感信息。

### Worker CLI 的日志

Worker CLI（`taiyiagent-worker`）内部调用 `setup_json_logging`，级别由环境变量 `LOG_LEVEL` 控制，默认 `INFO`，取值非法时进程以退出码 2 结束。JSON 字段与上表相同。容器与 systemd 的收集方式见[部署](deployment.md#日志收集)。

## Worker 事件回调

日志适合留痕，但不适合做结构化告警：需要从文本中解析字段。`WorkerHook.on_event(WorkerEvent)` 是统一观察点，覆盖四类事件（`WorkerEventKind`），从 `taiyiagent.worker` 导入：

| kind | action | detail 关键段 |
|------|--------|---------------|
| `connection` | `connected` / `disconnected` / `kicked` / `refused` | `reason`（kicked）、`error` + 脱敏 `message`（refused） |
| `task` | `started` / `finished` | `task_id`、`task_kind`、`state`（finished） |
| `outbox` | `flushed` / `flush_failed` | `reported` / `pending` / `dead_letter` / `reconciled` 计数；失败时 `error` + 脱敏 `message` |
| `error` | 阶段名 | `error` 类名 + 脱敏 `message` |

`error` 事件的阶段名与含义：

| 阶段 | 触发时机 |
|------|----------|
| `start` | Worker 启动序列失败（认证、身份校验、协同连接就绪超时等） |
| `task` | 任务处理或派单处理抛出异常 |
| `drain` | 停止时等待在途任务本地收尾超时 |
| `report-outbox` | 停止前刷新 Outbox 补传统一失败 |
| `hook` | 某个 Hook 回调自身抛出异常 |
| `notification` | `on_notification` 回调失败 |
| `credential` | 带接入凭证的 Worker 因凭证失效被平台踢出，需要更换密钥后重启 |
| `license` | 启动时平台授权摘要显示授权已到期或未生效（预警，不阻止启动） |
| `task-result-reconcile` | 平台记录的任务终态与本地状态不一致（只读对账，不采取动作） |

`task.finished` 的 `state` 取值为任务执行状态：`success`、`failed`、`timeout`、`cancelled`、`report_unknown` 等。`report_unknown` 表示本地结果与平台状态无法确认，需要人工对账，不应自动重跑。

```python
from taiyiagent.worker import WorkerEvent, WorkerEventKind, WorkerHook


class AlertHook(WorkerHook):
    async def on_event(self, event: WorkerEvent) -> None:
        if event.kind is WorkerEventKind.OUTBOX and event.action == "flushed":
            if event.detail.get("dead_letter"):
                notify_ops("outbox dead letters", event.detail)  # 接入告警通道
        elif event.kind is WorkerEventKind.ERROR and event.action == "drain":
            notify_ops("drain timed out", event.detail)
```

事件是只读快照，不含令牌、凭证或工具结果正文。回调异常只记 warning，不递归触发 `on_error`，不影响执行、重连与回报。`on_event` 有默认空实现，既有 Hook 无需改动。事件只在至少注册了一个 Hook 时才会构造与分发。

与 `on_error(stage, error)` 的关系：两者由同一处触发，阶段名相同；`on_error` 拿到的是异常对象，`on_event` 拿到的是只含类名与脱敏消息的快照。告警信号建议见[部署](deployment.md#监控指标与告警建议)。

## 错误与状态的观测点

### 异常类型

SDK 的异常都继承自 `TaiyiFlowError`，构造时即对消息做脱敏。按类型可以区分「配置问题」「可重试的传输问题」「不应重试的拒绝」：

| 类型 | 含义 | 处置 |
|------|------|------|
| `ConfigurationError` | 配置、参数或扩展加载非法 | 修正配置，不重试 |
| `TransportError` / `ApiError` | 网络或平台 HTTP 错误，保留状态码与结构化 `detail`/`code` | 按状态码判断是否可重试 |
| `AuthenticationError` | 认证被拒 | 检查令牌，SDK 会按内置规则尝试一次换牌 |
| `LicenseExpiredError` / `LicenseTerminalLimitError` | 平台授权到期、未生效或终端数超限 | 联系运维；SDK 不自动重试或恢复 |
| `ProtocolError` | 平台响应不符合协议 | 核对 SDK 与后端版本 |
| `SessionConflictError` | 同一会话被其他连接占用 | 见[故障排查](troubleshooting.md) |
| `ToolExecutionError` | 工具执行失败；本地审批等待超时同样按失败结果处理（`ApprovalTimeoutError` 目前只有定义，没有抛出点） | 已作为失败结果回报，不重跑 |
| `RecoveryError` / `OutboxError` / `ReportConflictError` | 恢复、Outbox 补传或结果回报冲突 | 等待对账，禁止以重跑修复 |

### 会话与任务状态

- **会话状态**：`AgentSession.state` 取值为 `idle`、`connecting`、`streaming`、`tool_calling`、`pausing`、`paused`、`resuming`、`cancelled`、`disconnected`、`restarting`、`done`、`interrupted`、`error`、`suspended`。`done` 表示流正常结束；`disconnected` 表示连接中断且未恢复，不代表任务完成。
- **任务状态**：Worker 任务的执行状态为 `queued`、`running`、`paused`、`success`、`failed`、`timeout`、`cancelled`、`report_unknown`。
- **Worker 状态**：`DigitalWorker.state` 为 `online`、`busy`、`paused`、`offline`。

这些状态同时出现在日志上下文、`WorkerEvent.detail`、健康检查响应与 OpenTelemetry 属性中，名称一致，可以交叉对照。

### 健康检查

启用 `health_check` 后，`GET /health` 返回 `status`、`state`、`connected`、`active_tasks`、`outbox_pending`、`last_heartbeat_at`，适合作为无需日志与指标的基线监控来源，字段说明见[部署](deployment.md#健康检查)。

### Agent 侧的观察点

嵌入 `TaiyiAgent` 时没有 `WorkerEvent`；对应的观察点是四类 Hook（流观察、工具执行、权限审批等，见[钩子与权限审批](hooks.md)）、会话状态与下文的 OpenTelemetry span。

## OpenTelemetry

### 安装与启用

```bash
python -m pip install 'taiyiflow-sdk[otel]'
# 导出到 OTLP 还需要 exporter 与 SDK（由使用方按需选择）
python -m pip install opentelemetry-sdk opentelemetry-exporter-otlp
```

`otel` extra 只引入 `opentelemetry-api`。核心包与 `taiyiagent/__init__.py` **不导入** `taiyiagent.otel`；未安装 extra 时导入该模块会抛 `ConfigurationError` 并提示安装命令，核心功能不受影响。

启用是显式的一次调用，`TaiyiAgent` 不新增构造参数：

```python
from taiyiagent import TaiyiAgent
from taiyiagent.otel import setup

agent = TaiyiAgent(base_url=..., api_key=..., flow_id=...)
integration = setup(agent)  # 使用全局 TracerProvider / MeterProvider

try:
    session = agent.session()
    async for event in session.chat("你好"):
        ...
finally:
    await agent.aclose()  # 自动调用 integration.aclose()
```

签名：

```python
setup(
    agent: TaiyiAgent | None = None,
    *,
    tracer_provider: TracerProvider | None = None,
    meter_provider: MeterProvider | None = None,
    worker: DigitalWorker | None = None,
) -> OtelIntegration
```

- `agent` 与 `worker` 至少给一个，可同时给；都不给抛 `ConfigurationError`。
- provider 省略时用全局配置的 provider；传显式 provider 可把 SDK 遥测与宿主应用的管线分开。
- tracer 与 meter 的 instrumentation scope 名称均为 `taiyiagent`。
- 对同一 agent 或 worker 重复 `setup` 抛 `ConfigurationError`，需先 `integration.aclose()`（或关闭 agent）。
- `OtelIntegration.aclose()` 是**同步**方法且幂等，解除全部布线；`await agent.aclose()` 会自动调用它。`DigitalWorker.aclose()` 不自动解除，需显式调用 `integration.aclose()`。

### Span 之间的关系

五类 span 在时间上嵌套，但在追踪数据中**互不构成父子**：SDK 用 `start_span` 创建 span，从不把它设为当前上下文，因此 SDK 的 span 不会成为另一个 SDK span 的父级；每个 span 的父级是它创建时调用方上下文中处于激活状态的 span（通常没有，此时导出为根 span）。需要把一次调用的各段串起来时，使用它们共享的属性：

```mermaid
flowchart LR
    D["ws.connect<br/>flow_id"] -.-> A
    A["session.chat<br/>session_id / run_id"] -.-> B["tool.execute<br/>tool.name + session_id / run_id"]
    B -.-> C["mcp.call<br/>mcp.tool"]
    E["worker.task<br/>task_id"] -.-> A
```

- 一次会话流内的工具调用与该流的 `session.chat` 共享 `session_id`（和 `run_id`）。
- MCP 工具调用的 `tool.execute` 与 `mcp.call` 同时开始、同时结束，按工具名对应。
- `ws.connect` 在建立连接时产生，早于 `session.chat`，只带 `flow_id`。
- `worker.task` 与任务会话的 `session.chat` 之间没有共享属性；Worker 内部创建的 agent 也不会自动产生 span（见下文边界）。

如果希望 SDK 的 span 出现在宿主应用某个请求 span 之下，在调用 `session.chat()`（或启动 Worker 任务处理）时处于该 span 的激活上下文中即可，例如用 `start_as_current_span` 包裹调用。SDK 自身 span 之间的层级关系不由此改变。

| span | 覆盖范围 | 属性 |
|------|----------|------|
| `session.chat` | 一次会话流的完整生命周期，含 `chat` / `attach` / `resume` / `retry` / `repeat` | `session_id`、`run_id`（有则记录）、`execution_mode`（`start` / `attach` / `resume`）、`session.state` |
| `tool.execute` | 完整工具链 Permission → before → takeover 或插件 → after | `tool.name`、`session_id`、`run_id`（有则记录）、`tool.success`、`tool.suspended`（工具挂起时为 `true`） |
| `ws.connect` | 仅 WebSocket 建连，握手成功即结束（不含后续帧读取） | `flow_id` |
| `mcp.call` | MCP `call_tool` 一次调用（含首次 initialize） | `mcp.method`（恒为 `tools/call`）、`mcp.transport`（`streamable_http` / `stdio`）、`mcp.tool` |
| `worker.task` | `TaskExecutor.execute()` 全程，含 detached 子任务 | `task_id`、`task_kind`、`task.state` |

`session.state` 取值为会话状态机字符串（`done`、`error`、`interrupted`、`cancelled`、`disconnected` 等）；`task.state` 取值为 `success`、`failed`、`timeout`、`cancelled`、`report_unknown` 等。`tool.success` 在工具结果缺失或结果未标记成功时为 `false`。

异常处理：普通异常记 `error.type` 属性、`exception` 事件（消息经脱敏）与 `StatusCode.ERROR`；`asyncio.CancelledError` 记 `cancelled=true` 后按取消语义原样传播，不改写为错误状态。因此被用户取消的流在追踪后端显示为正常结束的 span 加 `cancelled=true`，而不是错误。

### Metric 清单

| metric | 类型 | 单位 | 属性 |
|--------|------|------|------|
| `chat_duration` | Histogram | ms | `session.state` |
| `tool_duration` | Histogram | ms | `tool.name`、`tool.success` |
| `ws_reconnect_count` | Counter | — | `session_id` |
| `outbox_depth` | ObservableGauge | — | 无 |

- `chat_duration` 在会话流终结时记录一次，与 `session.chat` span 同时结束。
- `tool_duration` 覆盖整条调度链耗时，失败与取消同样记录（`tool.success=false`）。
- `ws_reconnect_count` 在 AUTO 恢复的**每次重连尝试**递增，不是成功次数；MANUAL 策略下不递增。
- `outbox_depth` 由回调读取 `agent.outbox.list_all()` 长度，只在 `setup(agent=...)` 时注册；仅 `setup(worker=...)` 不注册该 gauge。解除布线后回调停止读取 Outbox。

常用查询：按 `tool.name` 聚合 `tool_duration` 的 p95 找出慢工具；按 `session.state` 分组统计 `chat_duration` 的分布，`disconnected` 占比升高说明网络或平台不稳定；`outbox_depth` 持续大于 0 说明结果回报链路不可用；`ws_reconnect_count` 的增长率反映连接质量。

### 初始化 OTLP 并接入

SDK 不创建 exporter，也不设置全局 provider——这属于宿主应用的职责。典型做法是在进程启动时配置一次全局 provider，再对每个 agent/worker 调用 `setup`：

```python
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from taiyiagent.otel import setup

resource = Resource.create({"service.name": "my-taiyi-service"})

tracer_provider = TracerProvider(resource=resource)
tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(tracer_provider)

meter_provider = MeterProvider(
    resource=resource,
    metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
)
metrics.set_meter_provider(meter_provider)

# ... 创建 agent 或 worker 之后
integration = setup(agent=agent)
```

OTLP 端点、鉴权与采样策略由 exporter 与环境变量（`OTEL_EXPORTER_OTLP_ENDPOINT` 等）控制。指向 Jaeger 时通常经其 OTLP 接收端口，或使用 Jaeger exporter 替换上面的 span exporter。若不希望 SDK 遥测混入宿主应用的管线，改为构造独立 provider 并通过 `setup(agent, tracer_provider=..., meter_provider=...)` 传入。

进程退出前应关闭 provider（`tracer_provider.shutdown()` / `meter_provider.shutdown()`）以 flush 未导出的数据；agent 侧的布线由 `await agent.aclose()` 解除。

### 边界与限制

- **属性只含标识符与状态**：session_id、run_id、flow_id、工具名、task_id、各类 state 与 execution_mode。不含令牌、credential headers、消息正文、工具参数或结果正文。异常消息经既有脱敏逻辑处理，但脱敏只覆盖已知模式。
- **MCP 需显式包装**：`setup(agent)` 不会自动追踪已注册的 MCP 客户端。需要 `mcp.call` span 时，对客户端实例调用 `taiyiagent.otel.wrap_mcp_client(client, integration, transport)`（`transport` 取 `streamable_http` 或 `stdio`）。经 `agent.plugins` 调度的 MCP 工具仍会产生 `tool.execute` span。
- **SSE 无 `ws.connect`**：该 span 只在 WebSocket 建连时产生；SSE 流与 AUTO 协议下的 SSE 回退不产生建连 span。
- **Worker primary 路径不覆盖**：`worker.task` 覆盖 `TaskExecutor.execute()`（reserved 任务与 detached 子任务）。`task_type="primary"` 的任务走 `DigitalWorker._run_primary`，不经 TaskExecutor，因此不产生该 span。
- **Worker 内部 agent 不继承**：`DigitalWorker` 为任务会话内部创建的 `TaiyiAgent` 不自动继承 otel 布线；需要追踪这些会话时，须对该 agent 单独 `setup`。
- **不实现导出与采样**：SDK 只产生 span 与 metric，exporter、采样器、resource 属性与全局 provider 均由使用方配置。

以上 span 与指标行为由离线测试（`InMemorySpanExporter` / `InMemoryMetricReader`）覆盖；真实平台与真实 collector 下的端到端表现需要在目标环境验证，见[质量验证与验收](verification.md)。

## 相关文档

- [构建与部署](deployment.md)：日志收集、监控告警建议、Worker 健康检查
- [数字员工](digital-worker.md)：Worker Hook 与生命周期
- [执行控制与恢复](execution-control.md)：会话状态机与 Outbox 语义
- [钩子与权限审批](hooks.md)：Agent 侧的 Hook 观察点
- [故障排查](troubleshooting.md)：按异常类型定位问题
- [API 参考](api.md)：稳定公共 API 边界
