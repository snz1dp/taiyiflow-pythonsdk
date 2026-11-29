# 可观测性

SDK 提供三层互补的可观测能力，全部**默认关闭或零副作用**，由调用方显式启用：

| 层 | 入口 | 用途 |
|----|------|------|
| 结构化日志 | `setup_json_logging(level, stream)` | 把 `taiyiagent` 命名 logger 输出为 JSON 行，接入既有日志管线 |
| Worker 事件回调 | `WorkerHook.on_event(WorkerEvent)` | 连接、任务、Outbox、错误四类事件，接入告警系统 |
| OpenTelemetry（可选 extra） | `taiyiagent.otel.setup(agent=..., worker=...)` | 分布式追踪 span 与指标 metric，接入 OTLP/Jaeger/Prometheus |

三者互不依赖：只装核心包也能用前两层；第三层需要 `otel` extra。

## 结构化日志

SDK 库代码任何路径都不配置全局 logging，只使用命名 logger（`taiyiagent`、`taiyiagent.worker` 等）。嵌入应用显式调用一次即可把整个命名空间路由为 JSON 行：

```python
from taiyiagent import setup_json_logging

setup_json_logging("INFO")  # 默认 stdout
setup_json_logging("DEBUG", stream=f)  # 也可写入自定义流
```

该函数只设置 `taiyiagent` logger 的级别、`propagate=False` 并替换其 handler，**不触碰 root logger**，也不影响其他库。级别接受大小写不敏感的名称或 `logging` 数值常量，非法名称抛 `ConfigurationError`。

| 字段 | 说明 |
|------|------|
| `timestamp` | UTC ISO 8601 时间（毫秒精度） |
| `level` | `DEBUG`、`INFO`、`WARNING`、`ERROR`、`CRITICAL` |
| `logger` | logger 名称 |
| `message` | 已脱敏的日志文本 |
| `exception` | 仅异常记录出现，已脱敏的堆栈 |
| `session_id` / `run_id` / `tool_name` / `duration_ms` | 仅当日志调用经 `extra=` 显式提供时出现 |

需要自定义输出目标（如结构化日志库、文件轮转）时，可单独复用 `JsonLogFormatter` 挂到自己的 handler 上，不必调用 `setup_json_logging`。

保留纯文本日志时，把 handler 的 formatter 换成 `RedactingFormatter`（`logging.Formatter` 的即插即用替代），消息与异常 traceback 会统一经过脱敏后再输出：

```python
import logging
from taiyiagent import RedactingFormatter

handler = logging.StreamHandler()
handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
logging.getLogger("taiyiagent").addHandler(handler)
```

库代码不会自动安装任何 formatter；未挂载脱敏 formatter 的文本 handler 会原样输出异常文本，请自行确保 handler 侧脱敏。

脱敏覆盖 `__TOKEN__=` 查询参数值、`Authorization: Bearer/Basic` 凭证、`api_key` / `access_token` / `persistent_token` 的键值与 JSON 形式（含 `-` 连字符变体），以及 URL userinfo（`scheme://user:pass@host`）。**只覆盖已知模式**：业务扩展与 Hook 不得把令牌、credential headers 或用户敏感正文写入日志。

Worker CLI（`taiyiagent-worker`）内部调用同一函数，级别由 `LOG_LEVEL` 控制，取值非法时进程以退出码 2 结束。容器与 systemd 的收集方式见[构建与部署](deployment.md#日志收集)。

## Worker 事件回调

`WorkerHook.on_event(WorkerEvent)` 是统一观察点，覆盖四类事件（`WorkerEventKind`），从 `taiyiagent.worker` 导入：

| kind | action | detail 关键字段 |
|------|--------|-----------------|
| `connection` | `connected` / `disconnected` / `kicked` / `refused` | `reason`（kicked）、`error` + 脱敏 `message`（refused） |
| `task` | `started` / `finished` | `task_id`、`task_kind`、`state`（finished） |
| `outbox` | `flushed` / `flush_failed` | `reported` / `pending` / `dead_letter` / `reconciled` 计数；失败时 `error` + 脱敏 `message` |
| `error` | 阶段名（`start` / `task` / `drain` / `report-outbox` / `hook`） | `error` 类名 + 脱敏 `message` |

```python
from taiyiagent.worker import WorkerEvent, WorkerEventKind, WorkerHook


class AlertHook(WorkerHook):
    async def on_event(self, event: WorkerEvent) -> None:
        if event.kind is WorkerEventKind.OUTBOX and event.action == "flushed":
            if event.detail.get("dead_letter"):
                notify_ops("outbox dead letters", event.detail)
```

事件是只读快照，不含令牌、凭证或工具结果正文。回调异常只记 warning，不递归触发 `on_error`，不影响执行、重连与回报。`on_event` 有默认空实现，既有 Hook 无需改动。告警信号建议见[构建与部署](deployment.md#监控指标与告警建议)。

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
- 对同一 agent 或 worker 重复 `setup` 抛 `ConfigurationError`，需先 `integration.aclose()`（或关闭 agent）。
- `OtelIntegration.aclose()` 是**同步**方法且幂等，解除全部布线；`await agent.aclose()` 会自动调用它。`DigitalWorker.aclose()` 不自动解除，需显式调用 `integration.aclose()`。

### Span 清单

| span | 覆盖范围 | 属性 |
|------|----------|------|
| `session.chat` | 一次会话流的完整生命周期，含 `chat` / `attach` / `resume` / `retry` / `repeat` | `session_id`、`run_id`、`execution_mode`（`start` / `attach` / `resume`）、`session.state` |
| `tool.execute` | 完整工具链 Permission → before → takeover 或插件 → after | `tool.name`、`session_id`、`run_id`、`tool.success` |
| `ws.connect` | 仅 WebSocket 建连，握手成功即结束（不含后续帧读取） | `flow_id` |
| `mcp.call` | MCP `call_tool` 一次调用（含首次 initialize） | `mcp.method`（恒为 `tools/call`）、`mcp.transport`（`streamable_http` / `stdio`）、`mcp.tool` |
| `worker.task` | `TaskExecutor.execute()` 全程，含 detached 子任务 | `task_id`、`task_kind`、`task.state` |

`session.state` 取值为会话状态机字符串（`done`、`error`、`interrupted`、`cancelled`、`disconnected` 等）；`task.state` 取值为 `success`、`failed`、`cancelled`、`report_unknown` 等。

异常处理：普通异常记 `error.type` 属性、`exception` 事件（消息经脱敏）与 `StatusCode.ERROR`；`asyncio.CancelledError` 记 `cancelled=true` 后按取消语义原样传播，不改写为错误状态。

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

### 接入 OTLP / Jaeger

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

resource = Resource.create({"service.name": "my-taiyi-service"})

tracer_provider = TracerProvider(resource=resource)
tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
trace.set_tracer_provider(tracer_provider)

meter_provider = MeterProvider(
    resource=resource,
    metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
)
metrics.set_meter_provider(meter_provider)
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
- **真实后端联调待验收**：以上行为已由离线测试（`InMemorySpanExporter` / `InMemoryMetricReader`）覆盖，真实平台与真实 collector 下的端到端表现仍待使用方联调，见[质量验证与验收](verification.md)。

## 相关文档

- [构建与部署](deployment.md)：日志收集、监控告警建议、Worker 健康检查
- [数字员工](digital-worker.md)：Worker Hook 与生命周期
- [执行控制与恢复](execution-control.md)：会话状态机与 Outbox 语义
- [API 参考](api.md)：稳定公共 API 边界