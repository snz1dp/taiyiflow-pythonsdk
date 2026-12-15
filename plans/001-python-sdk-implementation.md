# TaiyiFlow Python SDK 实施计划

> 2026-12-11 登记 Phase 24–28（上游对齐 2026-12 批次，细节见 [002-python-sdk-upstream-alignment.md](002-python-sdk-upstream-alignment.md)）；Phase 24–28 离线完成（2026-12-11），Q26–Q29 已定案 A/A/A/A。
> 状态：待联调（Phase 0–12 离线实现与验证完成：Phase 11 全部批次 11.1–11.5 与 Phase 12 license 适配已于 2026-11-22 完成离线实施；真实环境验收继续待使用方执行。工程化缺口修复 Phase 13（13.1–13.5）与 Phase 14（14.1–14.4）已于 2026-11-24 完成离线实施与本地验证；真实环境验收继续待使用方执行。Phase 15（15.1 测试基础设施、15.2 文档补齐、15.3 可观测性、15.4 性能基准、15.5 长期运行测试）已于 2026-11-29 全部完成离线实施与本地验证；Phase 16（16.1–16.6）已于 2026-11-29 全部完成离线实施与本地验证：16.1 Windows 文档标注随 15.2 交付，16.2 Notebook 示例、16.3 同步用法、16.4 协议版本说明、16.5 版本策略为文档与示例交付，16.6 OpenTelemetry 含代码与测试；Phase 17（工具挂起 SUSPEND 与检查点终态对齐，17.1–17.5）已于 2026-11-29 登记并确认范围（Q14=A 全量 / Q15=A 并入 fc769db 同源修复 / Q16=B 外部入口仅文档），2026-11-30 全部完成离线实施与本地验证（931 passed，Ruff/Mypy 全绿；真实平台挂起-回填-恢复闭环待使用方按 7.2 #15 联调））  
> 制定日期：2026-11-13（2026-11-21 新增 Phase 11–12 规划；2026-11-24 并入工程化缺口修复 Phase 13–16；同日完成 Phase 13–14 离线实施；2026-12-02 登记 Phase 18 Electron 工具契约差距补齐，待决策 Q17–Q21）  
> 参考实现：`../taiyiflow-javasdk`，Phase 11 对齐目标 `9f2ebf35a6c1ac822d06975ffe917701ae1eb71b`（AH–AL）；Phase 10 基线 `1a3fcfa5423649fe22e1f1210ddd321a5f3914ba`；此前基线 `cb9b303a6fadaa4d8869d773931b5242831c37f8`  
> 协议权威：`../taiyiflow-dev` 后端实现；Java SDK 用于功能与行为对照；Electron 用于语义仲裁  
> 本文档是 Python SDK 当前唯一权威实施计划，范围或进度变化应同步更新本文档。

## 1. 目标与原则

实现一个面向 Python 后台、CLI 与服务的 TaiyiFlow SDK，覆盖 Java SDK 的两类使用形态：

1. `TaiyiAgent` 主动驱动平台智能体：多会话并行、WS/SSE 流式对话、REST 辅助能力、工具执行与 Hook。
2. `DigitalWorker` 常驻数字员工：协同连接、任务执行与回报、审批、恢复对账、子任务、凭证与运行状态管理。

实施遵循以下原则：

- **协议一致，API Python 化**：线上字段、事件、端点和错误语义与后端一致；公开 Python API 使用 `snake_case`、类型标注、上下文管理器和异步迭代器，不机械复制 Java Builder。
- **异步优先**：基于 `asyncio`，同一事件循环内支持多会话并行、独立取消与背压；首期不额外维护同步镜像 API。
- **安全默认**：写工具默认需要审批；文件与搜索限定 workspace；Shell 与 stdio MCP 默认拒绝未显式允许的命令；日志与异常不得泄露令牌。
- **副作用谨慎**：`attach`/`resume` 不创建新执行；状态未知、结果回报未知或工具副作用不确定时禁止盲目重试。
- **可验证对齐**：每个阶段用 Java 对照测试和后端协议核查闭环；单元测试不冒充真实平台联调。

## 2. 技术选型与包结构

### 2.1 基线

| 项目 | 决策 |
|------|------|
| Python | 3.12+（2026-11-22 按 D4 与任务服务两仓下界统一，提交 `1a3c48a`；此前为 3.11+） |
| 分发名 / 导入名 | `taiyiflow-sdk` / `taiyiagent` |
| 构建 | PEP 517/518，`pyproject.toml`，`src` 布局 |
| 并发 | `asyncio`、`TaskGroup`、有界异步队列 |
| HTTP / SSE | `httpx`，自行严格解析 SSE 帧 |
| WebSocket | `websockets` |
| 数据模型 | Pydantic v2；序列化使用 wire alias 并排除 `None` |
| 测试 | `pytest`、`pytest-asyncio`、`respx`，本地假 WS/SSE 服务 |
| 质量 | Ruff、Mypy、Coverage、`python -m build` |
| 可选依赖 | YAML 为核心依赖；加密凭证放入 `worker` extra，Playwright 放入 `browser` extra |

依赖版本在 Phase 0 根据当前兼容版本锁定到构建配置；核心依赖保持最小，不为简单封装引入大型框架。

### 2.2 目标目录

```text
taiyiflow-pythonsdk/
├── pyproject.toml
├── README.md
├── AGENTS.md
├── plans/
│   └── 001-python-sdk-implementation.md
├── src/taiyiagent/
│   ├── __init__.py                 # 稳定公共出口
│   ├── agent.py                    # TaiyiAgent、配置与资源所有权
│   ├── session.py                  # AgentSession、会话状态与执行控制
│   ├── hooks.py                    # Stream/Tool/Permission/Session Hook
│   ├── models.py                   # 请求、事件、工具、检查点等协议模型
│   ├── errors.py                   # 公共异常层级
│   ├── transport/
│   │   ├── rest.py                 # REST 基础客户端与能力客户端
│   │   ├── websocket.py            # 对话 WS
│   │   ├── sse.py                  # SSE 与协议回退
│   │   └── protocol.py             # /api/v1/config 协议解析
│   ├── tools/
│   │   ├── dispatcher.py           # 权限与 Hook 链、工具结果回报
│   │   ├── plugins.py              # 插件注册与调用
│   │   ├── runtime.py              # 并发、取消、共享资源与 Outbox
│   │   └── processes.py            # 后台进程句柄与清理
│   ├── plugins/
│   │   ├── files.py
│   │   ├── search.py
│   │   └── shell.py
│   ├── skills/                         # SKILL 来源、供应、管理与同步
│   ├── browser/                        # 可选 Chromium 与网络/文件安全
│   ├── mcp/
│   │   ├── http.py                 # Streamable HTTP MCP
│   │   └── stdio.py                # 受控 stdio MCP 子进程
│   ├── collaboration/
│   │   ├── client.py               # 协同 WS、心跳、重连、任务事件
│   │   └── schedule.py             # 定时任务回调
│   └── worker/
│       ├── worker.py               # DigitalWorker 生命周期与任务路由
│       ├── tasks.py                # 幂等执行、状态回报与恢复对账
│       ├── subtasks.py             # 受控子任务
│       ├── auth.py                 # API Key/JWT/persistentToken
│       ├── credentials.py          # 独立加密凭证存储
│       ├── config.py               # YAML 配置与密钥引用
│       └── cli.py                  # Worker CLI
├── examples/
│   ├── minimal.py
│   ├── multi_session.py
│   ├── tool_takeover.py
│   ├── execution_control.py
│   ├── skills.py
│   ├── browser.py
│   └── worker.py
└── tests/
    ├── unit/
    ├── contract/                   # Java 用例与后端协议对照
    ├── integration/                # 默认跳过，显式配置后运行
    └── fixtures/
```

允许在实现时合并小模块，但不得把传输、会话、工具副作用和 Worker 状态机重新耦合为单体文件。

## 3. 公共 API 草案

Phase 1 冻结签名后再实现后续模块；如后端协议要求调整，应记录原因并同步 README 示例。以下为 Phase 1 冻结后的实际签名（2026-11-24 按代码校正早先草案中的 `new_session()`/`on_tool_execution()`/`on_lifecycle()` 等名称）。

### 3.1 最小流式对话

```python
import os

from taiyiagent import TaiyiAgent


async def main() -> None:
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"],
    ) as agent:
        session = agent.session()
        async for event in session.chat("你好，请介绍一下你自己"):
            if event.message_text is not None:
                print(event.message_text, end="", flush=True)
```

`chat()` 返回异步事件流；Hook 是同一事件流上的观察/扩展机制，不另建一条竞争消费通道。调用方可创建任务并发迭代多个会话，也可通过 `await session.wait()` 等待由其他消费者驱动的会话结束。

### 3.2 Java 到 Python 命名映射

| Java | Python 目标 API | 语义 |
|------|-----------------|------|
| `TaiyiAgent.builder().build()` | `TaiyiAgent(...)` | 构造时校验必填配置 |
| `newSession()` | `session(session_id=None)` | 新建隔离会话，可指定 `session_id` |
| `chat(...)` | `chat(...)` | 返回异步事件流（`SessionStream`） |
| `onStream()` | `on_stream()` | 注册流 Hook |
| `onToolExecution()` | `on_tool()` | 注册工具 Hook |
| `onPermission()` | `on_permission()` | 注册权限 Hook |
| `onLifecycle()` | `on_session()` | 注册会话 Hook |
| `pause()` / `cancel()` | 同名异步方法 | 服务端执行控制 |
| `attach()` / `resume()` | 同名方法，返回事件流 | 重接原执行或检查点，不主动新建 run |
| `retry()` / `repeat()` | 同名方法，返回事件流 | 明确创建新 run |
| `approve()` / `deny()` | 同名同步方法，返回 `bool` | 裁决本地待审批工具；未知或重复回执返回 `False` |
| `interrupt()` | 同名异步方法 | 仅取消本地执行与流资源 |
| `await()` | `wait(timeout=None)` | 避免 Python 关键字冲突 |
| `shutdown()` | `aclose()` / `async with` | 幂等释放会话、插件、MCP 与传输资源 |
| `worker.start()/stop()` | `start()/aclose()` | 明确生命周期与资源所有权 |
| `flowAdapter(FlowAdapter)` | `TaiyiAgent(flow_adapter=...)` | 19.4 补登（2026-12-02）：同步回调定制新执行首帧，attach/resume 不经过 |

### 3.3 模型与异常

- 模型至少覆盖 `ChatRequest`、`StreamEvent`、`ToolCall`、`ToolResult`、`RunContext`、`ResumableCheckpoint`、`AgentLoopControlResult`、Worker 任务与身份模型。
- Python 属性使用 `snake_case`，JSON 严格使用 `input_value`、`session_id`、`run_id` 等线上名称；未知入站字段保留前向兼容性，出站请求不得静默拼错字段。
- `StreamEvent.message_text` 只读取文本型 `data.chunk`；错误信息读取 `data.error`。
- 异常层级为 `TaiyiFlowError` 下的 `ConfigurationError`、`TransportError`（含 `AuthenticationError`、`ApiError`、Phase 12 新增的 `LicenseError` 及其子类 `LicenseExpiredError`/`LicenseTerminalLimitError`，以及 transport 层导出的 `StreamClosedError`）、`ProtocolError`、`SessionClosedError`、`SessionConflictError`、`ToolExecutionError`（含 `ApprovalTimeoutError`）、`RecoveryError`（含 `OutboxError`、`ReportConflictError`）；早先草案未列 `SessionConflictError` 与授权类异常。
- `ApiError` 保留 HTTP 状态码及结构化 `detail/code`；异常字符串默认不包含 Authorization、WS `__TOKEN__` 或敏感环境变量。

### 3.4 可观测性（15.3 新增，2026-11-29 登记）

**结构化日志辅助**（核心包，无可选依赖；从包根与 `taiyiagent.observability` 导出）：

```python
def setup_json_logging(
    level: str | int = "INFO",
    stream: TextIO | None = None,  # 默认 sys.stdout
) -> None: ...


class JsonLogFormatter(logging.Formatter): ...


class RedactingFormatter(logging.Formatter): ...  # Q13/L5 新增（2026-11-29）
```

- 语义：把 `taiyiagent` 命名 logger 的全部记录以 JSON 行输出到 `stream`，设置级别、`propagate=False`，替换该 logger 既有 handler；只影响 `taiyiagent` 命名空间，不触碰 root logger。只能由调用方或 Worker CLI 显式调用，库代码任何路径不得自动调用（决策 Q9/Q12）。
- 级别：字符串大小写不敏感（DEBUG/INFO/WARNING/ERROR/CRITICAL），非法值抛 `ConfigurationError`；也接受 `logging` 数值级别。
- 字段：`timestamp`（UTC ISO-8601 毫秒）、`level`、`logger`、`message`；有异常时附 `exception`；`session_id`、`run_id`、`tool_name`、`duration_ms` 仅在通过 `logging` 的 `extra=` 显式提供时输出（字符串字段做 `str()` 归一，`duration_ms` 归一为数值）。`message` 与 `exception` 复用 `errors.redact` 脱敏。
- Worker CLI 的 `configure_logging` 改为调用本辅助的薄包装（保留 `LOG_LEVEL` 环境变量语义与退出码 2）；CLI JSON 字段名由早先的 `time` 统一为 `timestamp`，属 0.1.0 发布前的字段名对齐，文档同步更新。
- `RedactingFormatter`（Q13/L5，2026-11-29 登记，包根导出 `__all__` 147→148）：`logging.Formatter` 的即插即用替代，`format()` 对消息与异常 traceback 文本统一过 `errors.redact`；供保留文本 handler 的调用方显式挂载，库代码不自动安装、不修改任何 `log.exception` 调用点（Hook/工具异常仍按原样传播，仅渲染层脱敏）。

**Worker 事件回调**（`taiyiagent.worker` 命名空间导出，与既有 `WorkerHook` 同处，不进包根）：

```python
class WorkerEventKind(StrEnum):
    CONNECTION = "connection"  # 协同连接状态变化
    TASK = "task"  # 任务状态变化
    OUTBOX = "outbox"  # Outbox 补传/死信/对账
    ERROR = "error"  # 错误事件（与 on_error 同源）


@dataclass(frozen=True, slots=True)
class WorkerEvent:
    kind: WorkerEventKind
    action: str  # 见下表
    detail: JsonObject  # 只含标识符与状态，不含令牌/凭证/业务结果正文
    occurred_at: str  # UTC ISO-8601 毫秒


class WorkerHook:
    # 既有五个观察点不变，新增统一事件观察点（默认空实现，向后兼容）：
    async def on_event(self, event: WorkerEvent) -> None: ...
```

- `action` 取值（首版冻结）：
  - `connection`：`connected`（含重连成功）、`disconnected`（连接断开进入重连等待）、`kicked`（detail 含 `reason`）、`refused`（`connection.error`，detail 含 `error` 类名与脱敏消息）。
  - `task`：`started`、`finished`（detail 含 `task_id`、`task_kind`、`state`）。与既有 `on_task_start`/`on_task_finish` 同源并发射，覆盖 primary 与 reserved 两条执行路径。
  - `outbox`：`flushed`（重连补传汇总，detail 含 `reported`/`pending`/`dead_letter`/`reconciled` 计数）、`flush_failed`（补传阶段异常，detail 含脱敏 `error`）。
  - `error`：`stage` 直接作为 `action`（`start`/`task`/`drain`/`report-outbox`/`hook`），detail 含 `error` 类名与脱敏消息；与既有 `on_error(stage, error)` 同源。
- 回调语义：观察者，不得改变执行语义；同步或异步回调均可（`maybe_await`）；回调异常只记 warning 日志，不进入 `on_error` 递归、不中断其他 hook、不影响任务与连接状态。事件对象不可变；`detail` 不携带令牌、credential headers 或工具结果正文。
- `disconnected` 需要 `CollaborationPlugin` 新增内部观察点 `on_connection_lost(handler)`（私有布线，模式与既有 `on_connection_ready` 一致，不新增包根导出）；在 `_run` 连接结束与心跳静默判定断开处触发，仅在先前处于 connected 状态时发射一次。
- 不新增 `DigitalWorker` 构造参数：事件通过既有 `worker_hooks` 列表分发。

## 4. 协议与行为对齐清单

### 4.1 对话与 REST

- WS：`/api/v1/run/{flow_id}/websocket`，鉴权使用 `Authorization: Bearer` 握手头（2026-12-03 起与 Java 双侧移除 `__TOKEN__` query，见 Phase 23）；路径段必须正确编码。
- 建连后 10 秒内发送首帧；首帧覆盖 Java `ChatRequest` 的全部线上字段。首帧之后服务端不再读取对话 WS，工具结果禁止经 WS 回传。
- SSE：`POST /api/v1/run/{flow_id}/stream`，支持 `event:`、多行 `data:`、封套 JSON、EOF 与错误响应，读取 `X-TaiyiFlow-Session-id`。
- `/api/v1/config` 的 `stream_protocol` 决定 AUTO 协议；显式配置优先，WS 连接失败按配置回退 SSE，不得在活跃执行中盲目切换并重复产生副作用。
- 事件常量完整覆盖 `message`、`heartbeat`、`error`、`close`、`custom`、`bytes`、`tool_call`、`file_written`、`client_tool`、`mcp_tool`、`built_in`。
- 工具结果走 `POST /api/v1/agents/client/call/result`。
- REST 覆盖会话、技能、记忆、配置、文件上传下载、MCP server、协同任务、定时任务与执行控制；统一处理 Bearer、动态 access token、credential headers、超时、空响应和结构化错误。

### 4.2 会话与 Hook

- 一个 `TaiyiAgent` 绑定一个 flow；会话拥有独立 `session_id`、连接、事件队列、RunContext、审批与取消状态。
- 有界队列提供背压；慢消费者、Hook 异常、取消和 agent 关闭均不得造成无界内存增长或孤儿任务。
- 工具调用顺序固定为：`PermissionHook -> before -> takeover 或内置插件 -> after -> REST 回报`。
- `takeover` 返回非 `None` 才接管；`before` 可修改或拒绝调用；`after` 可观察或修改结果。
- 不挂 Hook 时仍可消费事件并执行默认工具链；权限默认只读放行、写操作拦截。
- `ASK` 形成会话级等待；批准后才执行，拒绝/超时形成失败结果并回报；未知或重复回执返回 `False`。超时支持 0（永不超时）或 10–6000 秒。

### 4.3 执行控制与恢复

- `pause`/`cancel` 调用服务端控制接口；`interrupt` 只做本地取消。
- `attach` 重接活跃 run；`resume` 发现并恢复可续跑检查点，均不得主动创建新执行。
- `retry` 和 `repeat` 明确创建新 run，分别保留 Java 的续做和原输入模板语义。
- 默认恢复策略为 MANUAL；AUTO 按有界指数退避执行对账，顺序为 attach、checkpoint resume、确认执行丢失后的安全 start。
- 存在 waiting/pending/uncertain 工具副作用、平台不可达或状态不明时禁止自动 start。
- 未确认工具结果只进入专用瞬态 Outbox；补传不重新执行工具。Outbox 有条目、单条字节、总字节和重试上限，损坏记录隔离并告警。

### 4.4 插件、MCP 与进程

- 对齐 File、Search、Shell 的工具名称、参数和结果结构；路径穿越、符号链接逃逸、绝对路径、命令白名单和输出上限必须有测试。
- Shell 不使用 `shell=True`；工作目录不等于操作系统沙盒，文档必须明确部署者仍需最小权限隔离。
- 后台进程使用 SDK 私有句柄，支持 list/output/stop/cleanup、stdout/stderr 独立 offset、有界尾部缓冲和进程树清理；不得把句柄当作平台 taskId 或信任旧 PID。
- 会话取消与 agent/worker 关闭清理后台进程；pause/resume 不终止进程。
- Streamable HTTP MCP 与 stdio MCP 共用权限、Hook、并发、取消和结果回报链。
- stdio 配置解析不经过 shell，不解释引号/转义；命令与环境变量默认全拒绝，cwd 必须位于 workspace，限制 server 数、参数、帧、输出和进程寿命，敏感 env 不持久化、不记录日志。

### 4.5 协同与 DigitalWorker

- 协同 WS 默认关闭；启用后连接 `/api/v1/agents/client/websocket`，使用 `{type,event,payload}` 封套，握手传 client/device/instance 信息并等待 `connection.ready`，无 register 首帧。
- 实现心跳、入站静默检测、有界重连、任务下发/取消/快照、release push、session update 和踢出处理。
- Worker 默认把 remote/dialogue/schedule 任务路由到 flow 会话，自定义 task handler 优先；同 flow + session 串行执行。
- Worker 身份、角色、能力与认证主体绑定由使用方 SPI 校验/登记，SDK 不绕过第三方身份治理。
- 任务先成功回报 running 才执行；终态回报失败进入 `REPORT_UNKNOWN`，不得通过重跑任务修复。
- 重连只自动执行平台明确为 pending 且未取消的任务；dispatched/acknowledged/running 只对账，不重放。
- 审批默认平台通道；本地回调必须带平台审计。未配置必要审批适配器时写工具失败关闭。
- 持久令牌只放独立加密凭证存储；workspace、普通 state 目录、日志和异常不得保存长期凭证。
- 同一 workerId 仅单实例运行；SDK 不引入主备、选举或 fencing。跨进程恢复以平台状态为权威。
- 受控子任务保持 request mode 只能持平或降级、能力快照冻结、MCP 敏感配置不入快照、批量结果按索引聚合、创建响应丢失先查询再决定是否重试。

## 5. 分阶段实施

状态取值：待实施 / 进行中 / 待联调 / 已完成；「离线完成」与「待联调」同义（离线退出条件已满足，真实平台验收项待使用方执行），Phase 4/5 保留既有措辞。只有代码、测试和文档均达到退出条件才可标记已完成。

### Phase 0 — 协议核查与工程骨架

- 状态：已完成（2026-11-14，离线工程与协议核查）。
- 核查后端路由、请求/响应 schema、关闭码、工具事件和协同封套，形成与 Java 基线差异清单；不假设 Java 中所有注释都是最新协议。
- 核查结果：`SimplifiedAPIRequest` 相比 Java 基线新增长期/跨会话记忆、关联会话、AgentApp、客户端技能包/指令等字段，Python `ChatRequest` 已按后端补齐；工具结果确认使用 `call_id`、`error_message`，关闭码新增 4000 并与 Java 当前代码一致。
- Phase 6 补充差异：技能 ZIP 上传以后端 `agent_skill.py` 的 multipart 字段 `package_file` 为准，不复制 Java 当前的 `file`；后端不存在 Java `ScheduleClient.getRun()` 对应的 `GET /api/v1/agents/client/schedules/runs/{run_record_id}` 路由，Python 不提供该伪能力，仅实现已有的 runs 列表与 report 路由。
- 建立 `pyproject.toml`、src 布局、依赖 extras、Ruff/Mypy/Pytest 配置、包版本和 `__init__.py` 公共出口。
- 准备测试 fixtures、环境变量约定和默认跳过的 integration marker。
- 退出条件：包可在 3.12+ 安装（原为 3.11+，随 D4 调整）；空实现不伪装成功；质量命令可执行；协议差异已记录并消除歧义。

### Phase 1 — 模型、异常、配置与 Hook 契约

- 状态：已完成（2026-11-14，16 个模型/Hook 测试与 Ruff 通过）；依赖 Phase 0。
- 实现协议模型、alias 序列化、事件便捷属性、异常层级、Agent 配置校验和四类 Hook。
- 用 Java `ChatRequestTest`、`StreamEventTest`、`ToolCallTest`、`ToolResultTest`、`EventConstantsTest`、`CloseCodesTest`、`TaiyiAgentBuilderTest` 做对照。
- 冻结 `chat()` 异步迭代、Hook 调用线程/事件循环约束及会话关闭行为。
- 退出条件：协议 golden fixtures 往返序列化一致；未知入站字段兼容；敏感数据不会出现在模型/异常默认字符串中。

### Phase 2 — REST、WS、SSE 与协议解析

- 状态：已完成（2026-11-14，离线传输实现与模拟网络测试）；依赖 Phase 1。
- 实现异步 REST 基础客户端、动态 token、错误映射、上传下载、对话 WS、SSE、AUTO 协议解析及有界超时。
- 覆盖分片 WS 文本、错误 JSON、SSE 多行 data、连接失败回退、取消时连接关闭、base URL/路径编码和令牌脱敏。
- 退出条件：传输单测无真实网络依赖；所有连接可取消且资源释放；WS 不提供工具结果回传旁路。

### Phase 3 — Agent、多会话与最小可用版本

- 状态：待联调（2026-11-14，M1 离线实现、示例与核心测试通过，真实平台最小对话待使用方确认）；依赖 Phase 2。
- 实现 `TaiyiAgent`、`AgentSession`、SessionManager、RunContext、状态机、事件队列、Hook 分发、等待与幂等关闭。
- 完成 `examples/minimal.py` 和 `multi_session.py`，验证多会话并行、会话隔离、独立取消、慢消费者与 agent 关闭。
- 形成 **M1：核心对话可用**，仅声明此里程碑已覆盖的能力，不提前宣称 Worker 对齐。
- 退出条件：核心单测通过；最小示例只依赖三个环境变量；真实平台最小对话由使用方联调确认后标记完成。

### Phase 4 — 工具调度、审批与内置插件

- 状态：离线完成（2026-11-14，54 个测试、Ruff 和 Mypy 通过；真实平台工具调度与回报待使用方联调）；依赖 Phase 3。
- 实现 PluginManager、ToolDispatcher、执行上下文、权限策略、ApprovalBroker 和工具结果 REST 回报。
- 移植 File/Search/Shell 及后台进程管理，完成 sandbox、白名单、输出限制、取消和清理测试。
- 完成工具接管、拒绝、ASK 超时、Hook 修改、重复审批、回报失败等测试及示例。
- 退出条件：Java ToolDispatcher、ToolExecution、Approval、Plugins、Outbox 相关关键用例均有 Python 对照；危险默认配置失败关闭。

### Phase 5 — 执行控制、恢复与结果 Outbox

- 状态：离线完成（2026-11-14，71 个测试、Ruff 和 Mypy 通过；真实平台执行控制、检查点恢复与结果补偿待使用方联调）；依赖 Phase 4。
- 实现 pause/cancel/attach/resume/retry/repeat、检查点发现、断线对账、MANUAL/AUTO 恢复与有界内存/文件 Outbox。
- 覆盖多轮会话、断线、重连、执行丢失、不确定工具副作用、补偿重报、损坏记录隔离和重启补传。
- 完成 `execution_control.py` 示例。
- 退出条件：任何恢复路径都不会把“状态未知”当成“可安全重放”；恢复测试可证明不重复执行工具。

### Phase 6 — REST 能力全集与 MCP

- 状态：待联调（2026-11-14，离线实现与 89 个测试、Ruff、Mypy 验证通过；真实平台 REST 能力与真实 MCP 服务端待使用方联调）；依赖 Phase 2、4。
- 完成 Session/Skill/Memory/Config/File/Schedule/CollaborationTask/McpServer 客户端及统一 401 换牌重试接口；REST 会话入口为 `session_api`，保留 `sessions` 作为本地会话管理器。
- 实现 Streamable HTTP MCP 与 stdio MCP 生命周期、JSON/SSE 与换行/Content-Length 分帧、JSON-RPC 关联、`c_{server}_{tool}` 工具注册、安全策略、容量限制和取消清理；注册后统一进入 PluginManager/ToolDispatcher 链。
- 验证 initialize 单次执行、session header、响应 ID、取消/超时不重放 `tools/call`、pending 清理、默认命令/env 拒绝、符号链接逃逸、帧上限、manager 容量和进程关闭。
- 退出条件：能力端点与后端核查一致；每次换牌每个操作最多重试一次；MCP 取消不隐式重放 `tools/call`，敏感配置不持久化。离线条件已满足，真实端点和服务端行为待联调。

### Phase 7 — 协同插件与定时任务

- 状态：待联调（2026-11-14，离线实现与 97 个测试、Ruff、Mypy 验证通过；真实协同平台连接、任务和 release 待使用方联调）；依赖 Phase 4、6。
- 实现显式 `start()` 的可选协同连接、角色 query 握手、ready 后 recent 拉取、心跳/静默检测、有界退避重连、任务/cancel/release 事件和 SchedulePlugin。
- 验证默认无被动连接、动态 token 重连、重复任务版本过滤、pending-only 对账执行、分页、schedule ack、连接踢出和关闭时任务清理。
- 退出条件：Java CollaborationProtocol、CollaborationPlugin、SchedulePlugin 关键用例有 Python 对照；默认构造 Agent 不建立协同 WS。离线条件已满足，真实连接行为待联调。

### Phase 8 — DigitalWorker、认证与受控子任务

- 状态：待联调（2026-11-14，离线实现与 124 个测试、Ruff、Mypy 验证通过；真实 Worker 任务、审批、恢复、SSO/persistentToken、第三方身份系统与 MCP resolver 待使用方联调）；依赖 Phase 5–7。
- 实现 Worker SPI、身份校验/登记、任务路由与串行调度、状态回报、审批审计、恢复对账、观测 Hook。
- 实现 API Key/JWT/persistentToken、401 换牌、独立加密凭证存储、instance/state/workspace 隔离。
- 实现受控子任务、能力快照、MCP resolver、本地/远程投递、取消/超时和创建不确定性只读对账；创建异常不直接重试，本地执行复用 running 门控和终态回报链。
- 提供 YAML 配置、扩展动态加载、`taiyiagent-worker` CLI、Worker 示例与最小部署说明；配置只引用环境变量名称，不写入真实密钥。
- 形成 **M3：数字员工能力对齐候选版**，离线条件已满足，真实平台行为不由 mock 结果替代验收。
- 退出条件：Java WorkerRuntime、TaskExecutor、DigitalWorker、Auth、Subtask 关键用例有 Python 对照；真实平台任务、审批、恢复由使用方联调确认。

### Phase 9 — 发布质量与验收

- 状态：待联调（2026-11-14，离线发布质量门禁及 Python 3.11.18/3.13.7 实机验证完成；目标部署平台和真实环境验收待使用方执行）；依赖 Phase 3–8。
- [x] README 按实际实现更新，移除“规划中”状态；所有示例执行静态检查，API 文档与签名一致。
- [x] 在 Python 3.11.18 与 3.13.7 运行完整单测、契约测试、Ruff、Mypy、构建和 wheel/sdist 安装冒烟。
- [x] 进行并发/取消/资源泄漏检查、依赖与凭证泄露审查；真实环境联调单独记录，不用 mock 结果替代。
- [x] 明确版本号 `0.1.0`、当前变更和发布流程；未获明确授权不发布到包仓库。
- [x] 通过 Conda 独立环境完成 Python 3.11 实机安装运行，并修复协同静默超时与连接清理竞争导致的重复关闭。
- [ ] 由使用方在目标部署平台安装运行，并完成真实后端和第三方系统验收。
- 验证记录：两个 Python 版本各 124 个离线测试通过，分支覆盖率 78%；Ruff、67 个文件格式检查、43 个源码文件 Mypy strict、5 个示例 Mypy、`pip check` 和危险/凭证模式扫描通过；心跳关闭回归在 Python 3.11 连续通过 20 次。
- 发布物记录：`taiyiflow_sdk-0.1.0-py3-none-any.whl` 与 `taiyiflow_sdk-0.1.0.tar.gz` 均构建成功，并分别在 Python 3.11 独立虚拟环境完成安装、包/Worker 导入和 `taiyiagent-worker --help` 冒烟。
- 退出条件：发布物可全新安装；公开 API、文档、测试和实际行为一致；已知限制明确列出。离线条件已满足，完整发布验收仍受上述实机与真实联调项约束。

### Phase 10 — Java SDK 能力变更新增复刻（AA–AG 对齐）

- 状态：待联调（2026-11-14，已按 Java `cb9b303..1a3fcfa` 实际代码与 `taiyiflow-dev` 协议完成离线复刻，不迁移文档站、Spring Boot 或 Electron UI；真实环境验收待使用方执行）；依赖 Phase 0–9。
- [x] 协议底座：类型化 `/config`、默认 Flow 缺省解析、Flow Metadata 缓存与 features、工具 schema/首帧过滤、同步/异步 FlowRun、原始响应、流式上传和 workspace 传播。
  - 验证记录（2026-11-14）：Python 3.13.7 全量 141 个离线测试通过，Python 3.11.18 协议底座及相邻回归 59 项通过；Ruff、71 个文件格式检查和 45 个源码文件 Mypy strict 通过。覆盖提交未知不重交、超时/协程取消通知服务端、元数据 single-flight、恢复快照及 401 后流式上传完整重放。
- [x] 媒体与高价值工具：文档/图片/音频/视频理解、截图理解公共服务、Schedule/session_context/瞬态 todo、常用别名和可选 ask_user SPI；全部复用统一权限、Hook、取消与回报链。
  - 验证记录（2026-11-14）：Python 3.13.7 全量 150 个离线测试通过，Python 3.11.18 新增能力与相邻回归 39 项通过；Ruff、75 个文件格式检查和 48 个源码文件 Mypy strict 通过。验证业务 Flow 上传与专用 Flow 理解、文档同步/媒体异步、提交未知不重交、截图提示与坐标上下文、Todo 会话清理和交互取消；真实媒体 Flow 待使用方联调。
- [x] SKILL：本地/平台来源、过滤、摘要/全文、首帧包与名称、会话与恢复快照、只读/变更工具、ZIP 安全、显式同步和子任务最小继承。
  - 验证记录（2026-11-14）：Python 3.13.7 与 3.11.18 各 165 个离线测试通过；Ruff、84 个文件格式检查和 56 个源码文件 Mypy strict 通过。覆盖 workspace/user 来源覆盖、请求模式与工具类别过滤、平台内容分会话缓存与 single-flight、首帧/恢复快照不漂移、子任务包深拷贝继承、环境变量仅返回缺失名称、ZIP 路径/链接/扩展名/压缩炸弹阻断及同步默认 DISABLED；真实平台技能待使用方联调。
- [x] 浏览器：可选 Playwright 依赖，Chromium HEADLESS/REMOTE_CDP、17 个工具、会话/tab/ref 隔离、网络与文件安全、有界资源及关闭清理；默认 DISABLED，execute_js/下载/上传默认关闭。
  - 验证记录（2026-11-14）：Python 3.13.7 与 3.11.18 各 174 个离线测试通过；Ruff 和 60 个源码文件 Mypy strict 通过。覆盖默认禁用、17 工具注册、可信会话身份、HTTP(S)/私有地址与 host/CIDR 策略、CDP 新建上下文且不关闭外部 Browser、会话清理、DOM generation 引用失效、控制台边界、workspace 截图和超时失效；未下载或启动真实 Chromium，真实 HEADLESS/CDP 待使用方联调。
- [x] 装配与验收：Worker 配置、示例、README/AGENTS、契约与负向测试、Python 3.11/3.13 全量质量门禁和构建安装。
  - 验证记录（2026-11-14）：Python 3.13.7 与 3.11.18 各 175 个离线测试通过；Ruff、91 个文件格式检查、60 个源码文件与 7 个示例 Mypy strict 通过。Worker 默认关闭内置/媒体/SKILL/浏览器，媒体可独立启用，平台技能复用 Agent 客户端，远程 CDP secret 仅从环境变量解析且 repr 脱敏。
  - 发布物记录：`python -m build` 成功生成 wheel 与 sdist；两者分别在 Python 3.11.18 隔离虚拟环境完成安装、包/BrowserSettings/Worker 导入、`taiyiagent-worker --help` 与 `pip check` 冒烟，未安装 Playwright 时核心包可正常导入。sdist 首次安装命中 pip 旧构建缓存，禁用缓存并强制从当前 sdist 重建后通过；未下载或启动真实 Chromium。
- [x] 实现复核与最小修复（2026-11-14）：对照 Java ToolDispatcher、AgentSession、DigitalWorker 与 WorkerRuntime，修复 Worker 并发上限未限制已接收操作、排队任务取消后仍可能启动，以及平台审批 Hook 被默认本地 ASK 等待阻断；修复 `SessionStream.wait()` 吞掉调用方取消。新增权限覆盖、Worker 审批装配、并发/排队取消与调用方取消回归，不改变工具结果回报和恢复语义。
- [x] 文档规范整理（2026-11-14）：参照 Java SDK `docs` 的 VitePress 中文导航、本地搜索、Mermaid 与可配置 base，拆分快速开始、Agent/Session、Hook、插件、SKILL、浏览器、MCP、恢复、Worker、协同、部署、验收和协议页面；README 改为入口，不移植 Spring Boot 或虚构容器能力，继续标明真实平台待验收。
  - 验证记录（2026-11-14）：Python 3.13.7 全量 179 个离线测试通过；Ruff、106 个文件格式检查、60 个源码文件 Mypy strict、`python -m build` 和 VitePress 死链/站点构建通过。浏览器实测首页、中文导航、本地搜索、Mermaid 与深色主题，控制台无错误；真实平台与第三方系统仍待使用方验收。
- 安全边界：默认 Flow 不用于 Worker 派单缺省路由；媒体上传始终使用当前业务 Flow，理解使用服务端配置 Flow；提交结果未知不重交；技能文本不提权；远程浏览器不接管既有页面或关闭外部 Browser。
- 退出条件：上述离线代码、测试、示例与文档完成，真实媒体 Flow、Chromium/CDP、平台技能和部署环境仍单独标记待联调。

### Phase 11 — Java AH–AL 能力对齐复刻

- 状态：待联调（2026-11-21 完成三方调研与决策定案，见第 10 节；2026-11-22 全部批次 11.1–11.5 完成离线实施与验证，真实环境验收待使用方执行）；依赖 Phase 0–10。
- 对齐目标：Java `1a3fcfa..9f2ebf3` 的 AH–AL 五阶段及其实施缺陷修复（Java 计划 §十二，3 高/11 中/约 12 低）。直接对照 Java 代码，语义争议以 Electron 行为仲裁；Java 刻意严于 Electron 的加固项跟随 Java（决策 P4）。
- 配置入口：Java 三层（Builder/worker.yml/starter）映射为 Python **两层**——`TaiyiAgent`/`DigitalWorker` 构造参数 + worker YAML；同一配置项两层同时暴露，默认值与安全语义一致，安全相关项默认取更严格一侧（决策 P4）。Python 无 Spring starter 等价物，不虚构第三层。
- 继承 Java 决策点 10–16（决策 P1）：auto-loop 默认关闭按任务显式开启；watchdog idle 1200s（0=禁用）+ 工具期按注册表自动推导；notification.v1 最小实现 + REST 兜底，禁止"声明而不处理"；input/output_type 会话默认 chat/chat；文档工具按后端完整语义门控；取消契约落地后启用远程 detached、本地恒等待。
- 实施顺序：11.1（AH）→ 11.2（AI）→ 11.3（AJ）→ 11.4（AK）→ 11.5（AL）。AI 取消契约先于 AK detached；AH 请求快照先于其余批次的快照复用。每批独立验收，不以文件数量判断完成。

#### 11.1 首帧请求默认值与项目指令（对照 Java AH）

- 状态：待联调（2026-11-21 离线实施与验证完成；真实 Flow 字段行为验证待联调）。
- Python `ChatRequest` 字段已在 Phase 0 按后端补齐（含 `model` wire alias、relation_sessions、auto-loop、image_generation、group_id、agent_app_id、client_context_dir 等），本批不新增字段，聚焦默认值语义与规范化：
  - 新增 `RequestDefaults` 不可变值对象：请求级默认（request_type/reasoning/model/internet_search/knowledge_scopes/knowledge_docs/image_generation AUTO|ON|OFF/auto_loop/group_id/agent_app），fill-only-null 逐次覆盖；auto-loop 缺省显式 `false`；image AUTO 不下发字段；input/output_type 缺省 fill `chat`/`chat`。
  - `relation_sessions` 双轨语义对照 Java：会话级 API 规范化（strip 空白、保序去重、上限 5 截断、空收敛省略字段）；配置层默认值非法（空白项/超 5）fail-fast。
  - retry/repeat/自动重启复用 RunContext 请求快照（既有 deepcopy 基础），attach/resume 不重发选项、不因配置热更漂移；client_type 显式值跨 resume/retry 持久（对照 Java M3）。
- `ClientInstructionsLoader`：显式目录开关、**默认关闭**、不扫 home；加载 CLAUDE.md/AGENTS.md/.github/copilot-instructions.md 及 `.local.md` 变体（local 插在扩展名前），priority 20=project/25=local，排序 priority→发现序；单文件 >256KB（字节）整层跳过；总预算 1MB 按字符数累计（对照 Java UTF-16 `content.length()`，Python 用 `len(str)`），merged 头部不计预算，超限丢弃剩余层（不切片）；merged 头 `[Instructions from <相对路径> (<scope>, priority N)]`，只披露相对路径。
- REST 前置配套：`ModelsClient`（GET /agents/flows/{flow}/models）、`SessionGroupClient`（/agents/session-groups 族），与 model/group_id 默认值同批交付。
- 两层入口：构造参数 request 默认值 + worker YAML `request.*`、`instruction-directories`；Worker 派单参数透传 relation_sessions/group_id/model。对照 Java 核实：非子任务派单即 `session.chat(task.inputValue)`，relation_sessions/group_id/model 经 worker.yml `request.*` → RequestDefaults 成为 Agent 级默认值作用于每次派单对话，Java 无逐任务 payload 透传字段，Python 按同一语义实现。
- 退出条件：协议字段逐项对照测试；快照不漂移测试；instructions 披露边界与限长测试（256KB/1MB/丢弃剩余层）；两层配置一致性测试。真实 Flow 字段行为验证（后端 extra="allow" 不报错）待联调。
- 验证记录（2026-11-21）：Python 3.13.7 全量 213 个离线测试通过（新增 34 项：请求默认值/快照契约 9、instructions 边界 6、会话默认值与快照不漂移 7、Models/SessionGroup 路由 2、Worker request 两层一致性与派单透传 10）；Ruff check/format 与 62 个源码文件 Mypy strict 通过。覆盖 fill-only-null、chat/chat 与 auto-loop 显式 false、image AUTO 省略/ON/OFF 显式、relation_sessions 双轨语义、retry/repeat/执行丢失 restart 快照不漂移、attach/resume 不重发选项、instructions 默认关闭/相对路径披露/256KB 单文件跳过/1MB 字符预算丢弃剩余层、worker YAML 与构造层 to_wire 一致。client_type 本批保持默认 `cli`，device 默认切换属 11.5（决策 P2）。docs/agent-and-session.md 与 docs/digital-worker.md 已同步。

#### 11.2 执行可靠性与平台对账（对照 Java AI）

- 状态：待联调（2026-11-21 离线实施与验证完成，分 A–E 五个子批；真实通知投递、跨实例 resume 与长时长工具验收待联调）。
- **watchdog**：新增流空闲 watchdog，`stream_idle_timeout` 默认 1200s（0=禁用）；`tool_execution_timeout` 缺省自动推导 = 注册工具最大时长 + 60s 且 ≥31min，显式配置仅当更大才覆盖；工具注册声明最大时长（媒体 document/image 29min、audio/video 59min、子任务同步等待 1h）。两层可配，保留代次守卫。
- **平台死信对账**：`ToolCallRecordClient`（GET /agents/flows/{flow}/sessions/{sid}/messages/{mid}/tool-calls，run_id/via_client=true/order_by=created_at asc 过滤，limit 1000 分页）+ `PlatformResultReconciler` 三裁决：RECEIVED（全部 status∈{success,error}）删除、DISCARD_PAUSED（任一 client_paused）丢弃、UNKNOWN（缺记录/其他状态/查询异常）保留人工对账；混合场景只重放 outstanding（waiting+uncertain）条目，剔除已接收/暂停冻结 call_id；只分类不重放，状态未知不补报。
- **notification.v1 诚信**：消除当前"声明而不处理"虚标。实现最小 WS 事件集：deliver（delivery_id 去重 LRU 1000 后无条件自动 ack）、ack、read（**WS 用 delivery_id**）、fetch_recent（limit 1–100 + 可选 cursor）、recent 回放（仅 ack_at 为空才 ack）；`NotificationClient` REST 兜底 recent/markRead（**REST 用 notification_id**，易错点须有对照测试）。
- **agent_loop.resume.v1**：capabilities 增声明；resume_requested（notification_id/checkpoint_id/checkpoint_version>0）→ resume_notification_ack：accepted **仅首个流事件后**回执（CAS 防泄漏）、already_running、ignored_stale（版本回退/无匹配）、ignored_expired、ignored_stopped（Worker PAUSED/OFFLINE）、ignored_unsupported；入站处理原子认领，handler 异常移除认领使平台重投不被吞（对照 Java H2）；checkpoint_state/origin_available 观察回调；`agent_loop.persistence_*/agent_loop.event` CLI 隧道事件族显式排除并记录文档。
- **子任务取消契约**：远程取消维持服务端受理端点 + request_id 幂等，**禁止发起方本地 PATCH 终态**；在途工具登记 call_id、取消经中止链中止；abort/父会话暂停后迟到结果按代次 + 取消标记 + 状态短路不回传；resume/attach/restart 单点重置取消；pending-cancel 有界 LRU 登记（超容量驱逐最旧须 warn）+ 竞态三查（启动入口/running 回报后开流前/success 回报前）；建流准备窗口入口 + 监听注册后同步检查；轮询可被取消立即中断；工具上下文 taskId=call_id 透传（含 built_in 回退）。原文「executionId=call_id」系误称：Java 实现无 executionId 字段，实际为 `ToolExecutionContext.taskId(call.getId())`，Python 按 taskId 复刻（见验证记录）。
- 退出条件：时长比例缩放测试（媒体 29/59min、子任务 1h 不误判）；死信→平台查询→补报/完成/丢弃闭环测试；取消幂等/迟到短路/竞态守卫测试；capability 声明与入站处理一致性测试；watchdog 两层一致。真实通知投递、跨实例 resume 与长时长工具验收待联调。
- 验证记录（2026-11-21）：Python 3.13.7 全量 297 个离线测试通过（本阶段新增 84 项：A watchdog 时长推导/空闲/代次守卫，B 平台死信三裁决与 outstanding 重放，C notification.v1 WS 最小集 + REST 兜底 10 项，D agent_loop.resume.v1 入站/回执/Worker 接管 15 项，E 取消契约 13 项）；Ruff check/format（120 文件）与 64 个源码文件 Mypy strict 通过。docs/execution-control.md、docs/agent-and-session.md、docs/digital-worker.md、docs/collaboration.md 已同步。
- 与 Java 的刻意偏差（均已核对 Java 源码确认）：
  1. **H2 异常传播**：Java `DigitalWorker` 对 resume handler 异常 catch-all 吞掉（认领不释放，平台重投被吞）；Python `worker._resume_agent_loop` 让异常传播到 plugin，认领移除、平台可重投——按 H2 修复意图从严，不复制 Java 残留缺陷。
  2. **Java recoverStoredReport 缺陷**：Java 先 reconcile-with-records 再 buildResumeRequest→prepare→4 参 reconcile，部分接收检查点会自我冲突；Python `recover_report` 将已对账 Prepared 经 `_build_resume_request(prepared=...)` 直通，避免二次对账冲突。
  3. **恢复流消费者所有权**：Java resume 后 fire-and-forget（JVM 线程自消费）；Python 异步流必须有消费者，`_SessionExecution.resume_task` 持有 `_drain_resumed` 后台任务，aclose 统一取消并 gather，不留孤儿。
  4. **registerControl 同步重放**：Java 同步调用 control.cancel/pause；Python 将 `register_control` 改为 async 并在 `_run` 建流前 await 重放（单循环等价语义），避免创建无主后台任务。
  5. **executionId 误称**：见上条契约说明，Java 无 executionId，Python 透传 `task_id=call.id` 并激活 run_subtask `parent_task_id`。

#### 11.3 恢复并行化与权限语义（对照 Java AJ）

- 状态：待联调（2026-11-21 离线实施与验证完成，分 A–C 三个子批；真实高危命令矩阵与跨实例恢复验收待联调）。
- **恢复并行化**：`ResumeLeaseRegistry` per-checkpoint 进程内租约（键 session_id/checkpoint_id、默认 5min、原子获取/持有者释放/过期接管）；租约**贯穿整个恢复执行期**，流活动续租，终态/暂停/断连释放（对照 Java H1，不得获取后立即释放）；三条恢复路径（AUTO 对账、resume(checkpoint)、resume() 发现）统一受保护；RESUMING 建流 60s 无首个流事件按可恢复错误退避重试。
- Worker connection.ready 后先补传报告，再单飞并行恢复轮：每会话独立任务、单会话失败计 pending 不中断整轮，MANUAL 策略下同样生效（不改变 MANUAL 不自动 start 的边界）。
- 回调补偿口径：400 确定性拒绝不重试、tool_call_paused 丢弃。
- **AUTO 高危守卫**：`DangerousCommandGuard` 高危清单对照 Electron security.js（shutdown/reboot/killall/sudo/halt/poweroff/mkfs*、dd of=/dev/、rm 根/家/未展开变量、fork bomb、反向 shell、敏感文件、下载落盘、eval/env -S 嵌套、深层 shell -c 剥离），并跟随 Java H3 六类绕过加固（附着重定向 token、rm 无尾斜杠系统目录、裸家目录、eval/env -S 嵌套递归 ≤4 层、shell -c 剥壳 ≤32 层、管道动态源 base64/xxd/echo/curl/wget→sh）——此项刻意严于 Electron，文档记录。
- **opaque 命令策略**：静态不可解析（超 64KB/深度 4/候选 64/未闭合引号/heredoc/命令替换/变量展开/subshell/动态 env/尾随转义等）显式决策：AUTO 档仍过守卫，其余 ASK 附原因；显式 deny/ask 规则先于 AUTO 豁免。
- **PermissionGate 细粒度**：`PermissionSettings` 不可变（policy/rules/write_confirmation/browser_permission_mode/category_policies），默认 READONLY/CONFIRM/ASK；规则归一（非法 action→ASK、空选择器丢弃、deny>ask>allow）；决策顺序对照 Java：浏览器分支→READONLY 拒写→写确认（deny→DIRECT allow→ask）→显式 deny/ask→opaque→显式 allow→AUTO 守卫→非写 ALLOW→ASK；READONLY 浏览器写 DENY（跟随 Java，严于 Electron）；`PermissionResult.reason` 作为工具错误文本回传模型；规则仅配置层可改，技能正文/模型参数不得反向修改（防篡改测试）；保留 AUTO/CONFIRM/READONLY 三档兼容；OS 沙盒不伪装支持，文档明确差异。
- **审批超时语义**：超时返回显式 timeout 错误文案（工具名 + 等待时长 + 换方案提示，≠DENY）；0=永不超时维持；排队失效项清队。
- 退出条件：租约占用/续租/过期接管测试；并行恢复与失败隔离测试；高危命令 deny 矩阵逐项对照（含 H3 六类）；opaque 判定与豁免顺序测试；timeout≠DENY 测试；两层权限配置一致与防篡改测试。真实高危命令矩阵与跨实例恢复验收待联调。
- 验证记录（2026-11-21）：Python 3.13.7 全量 443 个离线测试通过（本阶段新增 146 项：A 租约/RESUMING 建流超时/Worker 单飞并行恢复与 connection.ready 顺序，B 高危守卫与 shell 静态分析 63 项含 H3 六类加固，C PermissionGate/规则归一/决策顺序/写确认/浏览器分支/类别覆盖/防篡改/审批超时文案/两层 YAML 一致 70 余项）；Ruff check/format（130 文件）与 70 个源码文件 Mypy strict 通过。覆盖租约原子获取/同持有者续租/持有者匹配释放/过期接管、三条恢复路径统一受保护且贯穿执行期、RESUMING 60s 建流超时退避、单会话失败不中断整轮、400 tool_call_paused 丢弃口径、opaque AUTO 仍过守卫且显式 deny/ask 先于豁免、timeout 显式文案（秒/毫秒两档）≠DENY、0=永不超时、排队失效清队、规则仅配置层可改（FrozenInstanceError/MappingProxyType 防篡改）、worker YAML permission 节与构造层 to_settings 一致。docs/agent-and-session.md、docs/execution-control.md、docs/digital-worker.md 已同步。
- 与 Java/Electron 的刻意偏差（均已核对源码确认）：
  1. **H3 六类加固严于 Electron**：附着重定向 token、rm 无尾斜杠系统目录、裸家目录、eval/env -S 嵌套递归（≤4 层）、shell -c 剥壳（≤32 层）、管道动态源（base64/xxd/echo/curl/wget→sh）——跟随 Java，security 模块 docstring 记录。
  2. **租约冲突退避重试**：Java Electron 锁冲突即放弃本轮；Python `_recover` 对租约占用按可恢复错误退避重试（进程内单实例语义下等待持有者完成更安全）。
  3. **RESUMING 建流超时实现**：Java 用调度器超时；Python 用嵌套 `asyncio.timeout`（AsyncExitStack 内层），`resume_establish_timeout=60.0`、0=禁用，超时按可恢复错误退避，不新建执行。
  4. **connection.ready 兜底**：Java flush 异常仅日志；Python catch-all 后 `_notify_error("report-outbox")` 上报诊断事件，恢复轮不受影响。
  5. **gate 接线**：`TaiyiAgent`/`DigitalWorker` 未显式传 `permission_hook` 时以 `PermissionGate(permission_settings or PermissionSettings(policy=permission_policy))` 作为 dispatcher 权限钩子；显式 hook 完全替代 gate（对照 Java AgentSessionImpl 组装）。Worker 的 gate 再经 `WorkerApprovalHook` 包装（policy 评估 30s 超时、ASK 走平台审批、LOCAL 强制审计）。
  6. **CancelledError 传播**：Java InterruptedException 恢复中断位；Python `asyncio.CancelledError` 按取消语义传播，不转为超时文案。
  7. **OS 沙盒不伪装**：与 Java 一致，工作目录限制不是操作系统沙盒；文档明确差异，不新增沙盒抽象。
  8. **ToolCategory 判定**：Java `ToolCategory.of` 仅 chrome 前缀归 BROWSER（computer 前缀不归类别，浏览器分支由 decideBrowser 直接按 BROWSER 类别覆盖处理）；Python 逐字复刻该顺序。`from_key` 用 strip+lower（Python StrEnum 值为小写，Java valueOf 为大写枚举名），语义等价。

#### 11.4 工具契约兼容与技能过滤（对照 Java AK）

- 状态：待联调（2026-11-21 离线实施与验证完成；真实 Electron schema 对照与 detached 平台续跑验收待联调）。
- **浏览器参数别名**：type append/press_enter↔clear/submit、select_option text↔label、read_text max_chars↔max_characters、screenshot input_value↔input；`path` **显式拒绝并提示**（会话 workspace 收紧维持，不静默忽略）；兼容层只做参数名映射，不放宽 URL/网络/execute_js 安全策略。
- `set_browser_type` 返回明确"不支持（Chromium-only）"结果，替代泛化未知工具错误，避免模型反复重试。
- **search_files 完整契约（纯 Python 实现，不依赖 rg）**：pattern 必填、caseSensitive 默认 true、isRegexp 默认 false（字面量）、includeHidden 默认 false、outputMode content/files_with_matches/count、offset 分页、maxResults 默认与上限 200、has_more/total_matches 窗口停数语义（非全量精确值，文档化）；SKIP_DIRS、隐藏文件、二进制扩展名 + 前 512 字节 NUL 探测、不跟随符号链接；自研 glob 翻译（`**/` 零目录匹配 + 花括号展开 + Java 式转义偏差跟随）；不解析 .gitignore（偏差记录）；输出沙盒相对路径；复用既有 Search handler 与权限链。
- **白板技能过滤**：SkillSupplier 按 tool_category↔available_tools 联动——whiteboard 类（metadata.tool_category 优先）要求至少一个非 whiteboard_open 的 whiteboard_* 工具才供应；available_tools 为 None 不过滤；browser/chrome 过滤与 elevated-risk 拒绝维持。
- **run_subtask 远程 detached**（依赖 11.2 取消契约）：wait_for_completion=false 且非本机目标时创建平台任务后立即返回（detached:true + 平台当前状态原样 + child/source 标识），不轮询终态，创建响应丢失仍走幂等对账；detached 不登记父执行取消链，父取消/SDK 关闭不取消其平台任务；子项显式布尔 false 覆盖顶层；本地恒等待维持；批量统计 detached 计为已受理成功；command_payload 携带 wait_for_completion。
- **model 继承**：能力快照新增 model（ChatRequest.model→features.model→子任务首帧）；子任务体恒不传 execution_mode（既有行为补对照断言）。
- 退出条件：Electron schema 参数别名落地对照测试；path 显式拒绝测试；search_files 契约与 glob/二进制/停数测试；白板过滤测试；detached 立即返回/对账/父取消不达/批量受理测试；本地等待与 execution_mode 不变量回归。真实 schema 对照与 detached 平台续跑验收待联调。
- 验证记录（2026-11-21）：Python 3.13.7 全量 464 个离线测试通过（本批新增 21 项：search_files 契约/glob 翻译 9、子任务 detached/路由/model 继承 8、白板过滤 2、浏览器别名与 path 拒绝/set_browser_type 2）；Ruff check/format（131 文件）与 70 个源码文件 Mypy strict 通过。覆盖别名按键存在生效（clear/submit 显式覆盖 append/press_enter、label 空串仍优先于 text、max_chars↔max_characters、input_value↔input）、screenshot 非空白 path 显式拒绝/空白静默忽略、set_browser_type 占位失败文案、search_files 三种输出形态/子目录与单文件根/offset 窗口/maxResults 200 硬上限与 0 重置/has_more 启发式/SKIP_DIRS 不受 includeHidden 豁免/二进制扩展名与 512 字节 NUL 探测/晚到 NUL 与非法 UTF-8 跳过/符号链接不跟随/沙盒逃逸拒绝/glob 零目录与嵌套花括号与 `[!a]`/`[]a]`/Java 式转义/未闭合 `{`/`[` 字面量、白板 metadata.tool_category 优先与 category 回退/whiteboard_open 不计能力/available_tools None 不过滤/browser-chrome 前缀联动、detached 立即返回平台原状态不轮询/子项 wait 键双向覆盖/本地恒等待/dispatched 状态走平台轮询/父取消只达等待中子任务/创建响应丢失与无效记录两种对账消息区分/model 经快照继承且子任务体不含 execution_mode/空白 model 归 None。docs/plugins.md、docs/browser.md、docs/skills.md、docs/digital-worker.md 已同步。
- 与 Java/Electron 的刻意偏差与对齐修正（均已核对源码确认）：
  1. **engine 标识**：search_files 输出 `engine: "python"`（Java 为 `"java"`），标识实际搜索引擎。
  2. **set_browser_type 文案**：失败文案为 "the Python SDK browser runtime"（Java 为 "the Java SDK browser runtime"），语义一致：Chromium-only、不重试。
  3. **_is_local 路由对齐修正**：Phase 8 原实现为 client/device OR 匹配且 delivery_policy 参与路由；本批对照 Java `SubtaskOrchestrator.targetsCurrentClient`（L348–358，Electron 同语义）重写——显式 target_client_id 必须等于本端（本端未知视为不匹配），device 仅在本端已知且不同时判不匹配，delivery_policy 不参与路由。修正前显式异 client 目标会被误判本地派发，detached 语义因此失真。
  4. **wait 标志归一**：子项键存在即覆盖根级（按键存在而非值判断），非布尔值按 `true`（对照 Java `bool()` 余量语义）。
  5. **.gitignore 不解析**：跟随 Java 的已记录偏差（Electron 解析 .gitignore），文档注明。
  6. **glob 转义跟随 Java**：`+()|^$` 按字面量转义（Electron 留作正则元字符），`**/` 匹配零层目录；search.py 注释记录。
  7. **窗口停数语义文档化**：has_more 为「窗口写满 maxResults」启发式，total_matches 累计到停止点（含 offset 跳过命中），非全量精确值；count 模式全量扫描。
  8. **search_files 独立 handler**：契约与既有 search/grep 输出形态不同，在同一个 SearchPlugin 内新增 `_search_files` handler（计划原文「复用既有 Search handler」按同插件同权限链落地，旧 search/grep 行为不变）；ToolCategory.FILE 已含 search_files，非写操作默认放行。
  9. **CancelledError 传播**：detached 创建窗口内父取消按 Python 取消语义传播 `asyncio.CancelledError`（与 11.3 偏差 6 一致），不转为 Java 式 cancelled 结果对象；已创建成功的 detached 平台任务不受父取消影响。

#### 11.5 配置矩阵收尾与生态配套（对照 Java AL）

- 状态：待联调（2026-11-22 离线实施与验证完成；真实配额预检、网关 401 矩阵与探针验收待联调）。
- **/config 配额消费**：max_parallelism_subtask（缺失→本地 4、0→禁用 run_subtask 供应、其余 min 且上限 32）、client_max_session_concurrency（缺省 3、显式 0 保留、**拉取失败回落 -1 不限**——跟随 Java 文档化偏差，不阻断后台任务）、agent_auto_loop_max_rounds（开启且未显式指定时回落）、max_input_tokens（服务端权威仅访问器不下发）、ontology（非布尔容忍）；FlowMetadata features graph_search/ontology 解析容忍，未知键不报错。
- **会话并发守卫**：仅在 chat() 新执行入口计数（CONNECTING/STREAMING/TOOL_CALLING/PAUSING/PAUSED/RESUMING/RESTARTING，DISCONNECTED 不算）+ 原子预留，达上限抛异常；resume/attach/retry/repeat 豁免。
- **/config 缓存**：一次失败不再永久缓存——失败负缓存 ~30s 后重试，成功永久缓存。
- **硬编码解除**：client_type 由 `"cli"` 改为 **`device` 默认** + 两层可配（决策 P2），单次请求显式值优先且跨 resume/retry 持久，文档化服务端按 client_type 合并内置技能的影响；协同 WS client-type=text 有意不变。Shell 命令超时两层打通（缺省 30s）；subtask 装配暴露（max_tasks 16/max_parallelism 4/timeout 1h）。
- **生态 REST 客户端**（六个薄客户端）：Intention（run/message 意图，404→None、403 抛出）、ClientDirectory（online-desktops/principals，派发前过滤 can_receive_task=false 文档化）、QuotaCredit（quotas usage/check、credits balance/check；4003 是 WS 关闭码非 HTTP）、PlatformProbe（/health、/api/health_check 与 /api/v1/version 均需登录态——2026-12-14 联调证实网关拦截匿名访问为 302/401，探针已改鉴权 `get`，见偏差记录 4 的更正）、AgentApp/AgentPlugin 只读目录（包下载支持 zip/tgz/tar.gz 三种格式，图标端点按需）。
- **口径项**：release.push 收而不报显式文档化（容器升级不适用）；knowledge retry/parse-record 不封装（服务账号恒 403 fail-closed，备选记录）；扫描 edit 补报归属过滤——**Python 无扫描补报链路，不适用**，显式记录；同工作区占用非阻断 WARN 可选实施（纯本地状态，无协议变更）。
- **Dashserv 网关身份部署文档**：X-App-Id 为 consumer 调用身份 code 非应用 code，enabled+app_code 校验、XEAI 禁用即 401、网关不可达错误传播非 401、credentialHeaders 直连说明。
- 两层配置矩阵全量一致性测试（含 knowledge-scopes/knowledge-docs 入口）；YAML 1.1 的 ON/OFF 布尔陷阱在模板与文档中加引号说明；不预留假配置开关（computer/chrome_session/whiteboard/桌面 prefs 显式标注后台不适用）。
- 退出条件：配额合并语义对照（含 0=禁用）；并发守卫状态集合与豁免测试；负缓存重试测试；两层配置全矩阵一致；新键容忍不报错；探针鉴权口径测试。真实配额预检、网关 401 矩阵与探针验收待联调。
- 验证记录（2026-11-22）：Python 3.13.7 全量 549 个离线测试通过（本批新增 85 项：/config 配额访问器与负缓存/auto-loop 回落 45、会话并发守卫 9、Worker shell/subtask 两层配置与配额合并 18、生态六客户端与门面 13）；Ruff check/format（135 文件）与 70 个源码文件 Mypy strict 通过。覆盖：五访问器边界（subtask 上限 32/0 禁用、并发缺省 3/显式 0/负值不限、auto-loop 0 有效、max_input_tokens 仅访问器、ontology 严格布尔）、成功永久缓存/失败 30s 负缓存/refresh bypass、并发守卫状态集合与 resume/attach/retry/repeat 豁免、冷启动复核与拉取失败回落不限、占用 WARN、shell 超时 YAML→build_worker→ShellPlugin 实例贯通、subtask 服务端 0 不注册 run_subtask（真实注册验证）/min 合并/拉取失败保留本地、六客户端路由与参数（404→None、403 抛出、required_credits>=1、owner_appid 省略、探针鉴权（2026-12-14 更正，见偏差记录 4）、installed_only 省略）、Worker 三门面。docs/agent-and-session.md、digital-worker.md（口径项与生态能力面）、plugins.md、collaboration.md、deployment.md（Dashserv 网关）已同步。
- 偏差与补充记录：
  1. **并发守卫冷启动竞争门**：Python `chat()` 是同步入口不能阻塞拉取 /config。首个孤立冷启动会话（无其他已放行执行态会话且配置未解析）直接放行不拉配置；第二个并发会话起在流建立前异步复核（锁内，拉取失败回落不限）。相对 Java 阻塞式入口的文档化偏差，保持离线测试零网络。
  2. **包下载/图标为后端权威补充**：agent-apps/{id}/download（zip/tgz/tar.gz）、agent-apps/{id}/icon、plugins/{id}/download 超出 Java 封装范围（Java 未封装），按后端路由补齐；插件无图标端点。
  3. **query None 过滤**：list/balance 参数过滤 None 后下发（对齐 Java appendQuery 跳过 null；httpx 会把 None 编码为空键）。
  4. **探针免鉴权实现**：RestClient 新增 `get_anonymous`，跳过 Authorization 与 401 换牌重试；`self.headers` 仍在重试循环内逐次求值，不影响令牌刷新。**2026-12-14 更正**：真实平台联调（FINDINGS V.2）证实网关对 `/health` 与 `/api/health_check` 匿名访问返回 302/401，`PlatformProbeClient` 两探针已改为鉴权 `get`（行为变更）；`get_anonymous` 保留为通用匿名能力，不再被探针使用。Java/Node 仓同日同改。
  5. **门面为属性**：六生态客户端在 TaiyiAgent 以属性暴露（与既有 models/memories 风格一致）；DigitalWorker 仅 client_directory/quota_credits/probes 三个（对照 Java 源码核实）。
  6. **shell 超时不参与看门狗推导**：与 Java 一致，shell 不声明工具时长；看门狗工具执行期仅消费显式注册时长（媒体/run_subtask）。
  7. **ontology 访问器严格布尔**：仅 `true` 返回 True；解析层容忍非布尔不报错（计划原文「非布尔容忍」按此两层语义落地）。

### Phase 12 — 后端 license 授权硬限制适配

- 状态：待联调（2026-11-22 离线实施与验证完成；真实授权环境拒绝矩阵验收待使用方执行）。此项为后端 `af3825849a..HEAD` 新增，Java SDK 尚未适配，Python 按后端权威独立补齐；依赖 Phase 2、6。
- 后端事实（taiyiflow-dev）：`/config` 新增 `license` 摘要（start_time/end_time、user_limit/user_count、terminal_limit=user_limit×3、expired、licensed）；授权到期硬阻断 REST run/SSE 返回 **403**（detail 为中文文案、无结构化 code），对话 WS 先发 `data.type="license_expired"` 错误事件（线上字段为 `data.type`，非 `error_type`，见本节偏差 1）再 **close 4003**；协同 WS 全局终端数超限发 `error_code="license_terminal_limit"` 连接错误事件后关闭；用户数上限仅拦新建用户入口，与 SDK 无关。
- 实现：
  - Config 模型新增可选 `license` 字段（前向兼容，缺失不报错），提供授权摘要访问器供使用方预检。
  - 错误识别按结构化信号：WS `data.type=license_expired`（SDK 经 `StreamEvent.error_type` 读取）+ 关闭码 4003、协同 `error_code=license_terminal_limit` 映射为明确的授权类错误（公共异常层级内扩展，保留 detail/code）；REST 403 无结构化 code，按状态码映射 ApiError 并文档化"不依赖本地化文案分支"的识别边界，建议使用方以 /config license 摘要预检。
  - 授权拒绝不得触发自动重试、换牌重试或恢复 start；文档说明授权到期/终端超限的运维处置。
- 退出条件：license 字段解析与缺失容忍测试；三类拒绝信号的错误映射测试；授权拒绝不重试/不恢复回归；文档同步。真实授权环境验收待使用方执行。
- 验证记录（2026-11-22）：Python 3.13.7 全量 560 个离线测试通过（本阶段新增 11 项：LicenseSummary 解析/缺失/容忍 3、error_type 解析 1、license error 事件 AUTO 不恢复且零 REST 调用 1、通用 error 事件回归 1、REST 403 不重试 1、不可恢复分类 1、WS close 4003 兜底 1、协同终端超限停止重连 1、协同通用 connection.error 1）；Ruff check/format（136 文件）与 70 个源码文件 Mypy strict 通过。docs/execution-control.md（License 授权硬限制 + 预检 + 运维处置）、agent-and-session.md（license() 访问器）、collaboration.md（on_connection_error）、digital-worker.md（授权拒绝不重连）已同步。
- 偏差与补充记录：
  1. **线上字段核实**：对话 WS 权威入口（endpoints.py）发 v2 error 事件 `data.type="license_expired"`（非 error_type 字段）后 close 4003；旧 dialogue/service.py 路径（顶层 error_code + 普通 close）不是 SDK 路由，不单独适配。StreamEvent 新增 `error_type` 属性读取 `data.type`。
  2. **4003 兜底不可恢复**：新增 `StreamClosedError(close_code)`；close 4003 在 `_nonrecoverable` 中判不可恢复。4003 同时覆盖权限/配额/模型 key 入口拒绝，一律不自动重试——相对此前 TransportError 可恢复的行为修正，不仅限 license。
  3. **协同分级处置**：`license_terminal_limit` 停止重连（置 closed，同 kicked 语义）并经 `on_connection_error` 回调 `LicenseTerminalLimitError`；其他 `connection.error`（如每用户终端上限，无 error_code）回调 `TransportError` 但保留既有重连行为，不扩大范围。
  4. **异常层级**：`LicenseError(TransportError)` 携带 code/detail，子类 `LicenseExpiredError`/`LicenseTerminalLimitError`；REST 403 保持 `ApiError`（无结构化 code，不做本地化文案分支），文档建议 /config license 预检。
  5. **websockets 13.1 弃用修正**：`ConnectionClosed.reason` 改读 `exc.rcvd.reason`（测试暴露的 DeprecationWarning）。
  6. **拦截点全量核查（2026-11-22，对照 taiyiflow-dev）**：`verify_license_active` 仅挂 `/run/{flow}`、`/run/{flow}/stream` 与两个 `/build` composer 端点（SDK 不调用 /build，命中亦为通用 ApiError 403）；attach/resume、执行控制、工具结果回报、协同任务回报无授权门控，在途执行可完成与回报；到期时 LLM 回答尾部追加警示文本（openai_wrapper，普通 message 文本非 error 事件）；`/version` 返回 `support`/`end` 授权字段（probes.version() 原样透传）；语音 dialogue 链路（dialogue/service.py 的 error_code + 普通 close）与新建用户配额 403 不在 SDK 范围。结论：SDK 相关拦截点已全部覆盖，无代码缺口。
  7. **对齐 Java 1830900 专门识别与到期预警（2026-12-01 补充实施）**：Java SDK 后续以 `LicenseExpiredException.isLicenseDetail`（后端两条中文常量精确等值）把 license 403 从通用 403 桶中独立识别，Python 跟随对齐——`errors.py` 新增 `LICENSE_EXPIRED_DETAIL`/`LICENSE_NOT_STARTED_DETAIL` 常量与 `is_license_detail`/`license_error_from_close_reason` 辅助；`AgentSession._as_license_error` 在 `_fail` 终态出口统一升级：REST/SSE 403 detail 精确匹配 → `LicenseExpiredError`，close 4003 reason 含授权文案 → `LicenseExpiredError`，其他 403/4003 保持 `ApiError`/`StreamClosedError` 不变（不重试语义不变，仅错误类型更可操作）；`DigitalWorker._load_subtask_quota` 复用已拉取 /config，`license.expired=true` 时经 `WorkerHook.on_error("license", ...)` 发非阻塞预警，不阻断启动。此前偏差 4 中"REST 403 保持 ApiError、不做本地化文案分支"的边界收窄为"不做子串/模糊分支，仅后端常量精确等值"（与 Java 同源，常量随后端 settings/utils.py 演进需同步）。新增/改造测试 6 项（403 已到期/尚未生效映射、非 license 403 反向、_as_license_error 分类矩阵含子串不误判与 1006 不误判、Worker 到期预警、无到期不预警）；全量 936 passed（49 deselected），Ruff/Mypy 全绿。docs/execution-control.md 拒绝矩阵与识别边界已同步。真实授权环境验收仍待使用方执行。

- 偏差与补充记录（续）：
  8. **对齐 Java 8275dca R4/R5 真实验收缺陷修复（2026-12-01 补充实施）**：逐项盘点 Java `8275dca`（R4 41 项真实验收 + R5 三批次）后，Python 需跟随的缺口为两项，其余已具备或不适用——
     - **上传契约（R4）**：`FileClient.upload` 的 `session_id` 由 multipart 表单字段改为 query 参数（后端 `agent_file.py` 声明为 FastAPI bare str，表单字段被忽略）；响应解析兼容 camelCase `flowId`（`UploadFileResponse.flow_id` 的 serialization alias）与 snake_case `flow_id`。媒体插件与 Worker `upload_artifact` 复用同一客户端一并生效。
     - **D-STATE 任务状态机（R5 批次 2）**：后端 `ClientCollaborationTaskStatus.can_transition` 严格校验 `dispatched → acknowledged → running → success`（带 expected_version 时）；`CollaborationTaskClient` 新增 `acknowledged()`/`progress()`（进度仅 `status_payload` 不带 `status`，后端 `update_client_collaboration_task` 对无 status 更新跳过流转校验）；`PlatformTaskReporter.running` 带 progress 走进度回报、不带保持 running 流转；`TaskReporter` 协议补 `acknowledged()` 默认回退 running（对照 Java default method）；执行器仍只回报 running（WS `task.ack` 已置 acknowledged，REST 重复回报或 dispatched 直跳 running 均 409）；定时任务无 acknowledged 生命周期沿用 running。
     - **已具备/不适用项（核实记录）**：新执行不伪造 message_id（session.py 已置空 + 新 subscription_id）；D-WS Bearer 头（2026-11-30 已实施）；D-TOOLS client_mcp_servers 绑定与 c_local_ 派生名（agent.py 已实施）；D-CAP 裸名/客户端形态名双接受（tools/dispatch.py 已实施）；pause_requested 受理与检查点终态化（Phase 17 已实施）；WorkspacePaths 首写祖先等于根合法（Python `_resolve_writable` 用 `is_relative_to` 含等值，语义已覆盖）；HTTP/1.1 固定（httpx 默认 HTTP/1.1，无 JDK h2c 升级问题）；Dockerfile mvnw install（Java 构建专属，不适用）。
     - 验证（2026-12-01）：改造/新增测试 5 项（上传 query 契约 + flowId alias、collaboration acknowledged/progress 载荷矩阵、reporter 进度不带 status、acknowledged→running 流转、schedule acknowledged 沿用 running）；全量 938 passed（49 deselected），Ruff check/format（202 文件）与 Mypy 76 源文件全绿。docs/agent-and-session.md、digital-worker.md 与 CHANGELOG 已同步。真实平台上传与任务流转验收待使用方执行。
  9. **对齐 Java R5 跟进 + 后端 9a77f158e6（2026-12-01 补充实施，Java 侧当时为未提交工作区变更，后于 `b6eb836` 提交）**：后端 `finish_client_call_result` 对 cancelled 记录返回机器码 `tool_call_cancelled`，并把 message_id 校验挪到终态判定之后（悬空锚点收尾会重绑在途记录的 message_id）。Python 跟随四项——
     - **回报分类**：`ToolResultReporter._classify` 对 400 `tool_call_cancelled` 与 `tool_call_paused` 同样 delete（直接丢弃不入队不重放，对齐 Electron `TERMINAL_REJECT_CODES`）。
     - **对账判定**：`ToolCallRecord` 新增 `cancelled`/`suspend_accepted` 属性；`PlatformResultReconciler.classify` 将 cancelled 归入 DISCARD_PAUSED；新增 `suspend_accepted(payload)`（waiting/uncertain 证明声明已受理、终态证明后续已解决；未知不关闭）。
     - **run/call 键兜底**：`PlatformResultReconciler` 可选注入 `SuspendedToolCallClient`，message 维度查不到记录时经 `GET /run/tool-calls/{run}/{call}` 兜底，仅 success/error/client_paused/cancelled/waiting/uncertain 确定性状态用于对账，其余（含查询失败）保持 UNKNOWN 不重放；`reconcile_outbox_dead_letters`（可选第三参）、`TaiyiAgent.reconcile_dead_letters`、`AgentSession.recover_report`、`CheckpointToolResultsAdapter.reconcile_with_records`（可选第六参）与 Worker `_connection_ready` 对账均已接入。
     - **挂起声明死信**：`reconcile_outbox_dead_letters` 对携带 `suspend` 的 CLIENT_TOOL_RESULT 死信改走 `suspend_accepted` 判定（此前按普通结果分类会把 waiting 误判 UNKNOWN 永留死信、或终态误删后重放声明）；声明本身绝不重放，最终结果走外部回填通道。
     - 验证（2026-12-01）：新增/改造测试 9 项（cancelled 回报丢弃、cancelled/混合 DISCARD_PAUSED 参数化 2 项、cancelled 死信丢弃、重绑兜底 cancelled、兜底非确定性状态 UNKNOWN、兜底查询失败 UNKNOWN、挂起声明死信 waiting 关闭/pending 保留、声明兜底受理 + 身份缺失不受理）；全量 947 passed（49 deselected），Ruff check/format 与 Mypy 76 源文件全绿。CHANGELOG 已登记。Java 侧对应变更已于 `b6eb836` 提交（2026-12-02 核对：cancelled 归 discard、`suspendAccepted` 判定与 run/call 键确定性状态兜底语义一致）；真实平台取消-重绑-对账场景待使用方联调。

### Phase 13 — 发布阻断项（P0）

- 状态：13.1–13.5 已完成离线实施（2026-11-24）；13.4/13.5 的真实后端运行待使用方联调，见第 7.2 节。
- 范围：2026-11-23 全面审查发现的工程、测试、文档、部署与安全缺口中「不修复不能交付使用方」的部分。Phase 13–16 的优先级定义：**P0** 发布阻断（联调前必须完成）、**P1** 生产就绪（Worker 部署前必须完成）、**P2** 质量提升（0.1.0 发布后 1–2 周）、**P3** 生态扩展（0.2.0 规划）。决策见第 11 节。

#### 13.1 Python 下界收尾（D4）

- 状态：已完成（2026-11-24）。
- 事实：2026-11-22 提交 `1a3c48a` 按 D4（任务服务计划 2026-11-21 拍板：SDK 仓与任务服务同升 3.12）把 `requires-python`、Ruff `target-version` 与 Mypy `python_version` 升到 3.12，仅改 `pyproject.toml`。代码没有 3.12 专属语法（3.11 可编译），升版动因是两仓一致。
- 遗留一（Ruff 门禁变红）：21 项 UP040（`TypeAlias` 未用 PEP 695 `type` 语法）与 2 项 UP047，分布在 `collaboration/client.py` 12、`transport/capabilities.py` 4、`worker/subtasks.py` 3、`skills/models.py` 2、`worker/config.py` 1、`agent.py` 1。按决策 Q2 在 Ruff 配置中忽略这两条规则，不改源码。
- 遗留二（产物过期）：`dist/` 为 2026-11-22 00:27 构建，wheel 元数据仍为 `Requires-Python: >=3.11`，此前 Python 3.11 的安装冒烟不再代表当前下界。需重建 wheel 与 sdist，并在 Python 3.12 干净虚拟环境完成安装、导入与 Worker CLI 冒烟（与 13.3 一并重建）。
- 已完成（2026-11-24）：AGENTS.md、README、docs/getting-started.md 与本文档基线表统一为 3.12+。
- 验证记录（2026-11-24）：Python 3.13.7（开发 `.venv`）与 3.12.13（uv 临时环境）各 560 个离线测试通过，Mypy strict 70 个源码文件通过，含分支覆盖率 82%；`ruff check .` 两个版本均为上述 23 项，`ruff format --check .` 对源码与测试全部通过。
- 实施记录（2026-11-24）：`[tool.ruff.lint]` 的 `ignore` 追加 `UP040`/`UP047`，源码未改；`dist/` 与 13.3 一并重建，wheel 元数据为 `Requires-Python: >=3.12`；Python 3.12.13 干净虚拟环境安装 wheel 后完成包导入与 Worker CLI 冒烟。
- 退出条件：两个版本 `ruff check .` 与 `ruff format --check .` 全绿；重建产物元数据为 `>=3.12`；3.12 干净环境安装冒烟通过。预估 0.5h。

#### 13.2 License 文件

- 状态：已完成（2026-11-24）。
- 现状：README 写 `License: TBD`，仓库无 `LICENSE`，`pyproject.toml` 无 `license` 字段与 classifier。
- 方案（决策 Q3）：MIT，与 `../taiyiflow-javasdk` 的 LICENSE 一致；新增 `LICENSE`，补 `pyproject.toml` 的 `license` 字段与 `License :: OSI Approved :: MIT License` classifier，更新 README。
- 实施记录（2026-11-24）：新增 `LICENSE`（MIT）；`pyproject.toml` 使用 PEP 639 的 `license = "MIT"` 与 `license-files`，README 已更新。
- 偏差：未添加 `License :: OSI Approved :: MIT License` classifier。PEP 639 下以 SPDX `license` 字段为准，wheel 元数据输出 `License-Expression: MIT`；`pip show` 的 License 字段取自同一来源。
- 退出条件：`pip show taiyiflow-sdk` 显示 License，wheel 与 sdist 元数据一致。预估 0.5h。

#### 13.3 sdist 内容治理

- 状态：已完成（2026-11-24）。
- 事实（2026-11-24 实测）：`taiyiflow_sdk-0.1.0.tar.gz` 压缩后 20.8MB，含 `docs/node_modules` 5823 个文件（49MB，含 darwin-arm64 的 esbuild 二进制）、`docs/.vitepress` 缓存、`plans/` 与 AGENTS.md。这些路径只被 `docs/` 下的嵌套 `.gitignore` 排除，hatchling 默认打包仓库内未被根 `.gitignore` 排除的全部文件。
- 方案（决策 Q11）：在 `pyproject.toml` 配置 sdist 排除 `docs/node_modules`、`docs/.vitepress`、`plans/` 与 `AGENTS.md`；`docs/*.md`、`examples/`、`Makefile` 与测试保留。
- 实施记录（2026-11-24）：`[tool.hatch.build.targets.sdist]` 配置上述四项 `exclude`。重建后 sdist 为 356074 字节、187 个条目，不含 `node_modules`、`__pycache__`、`plans/` 与 AGENTS.md；Python 3.12.13 干净虚拟环境从 sdist 安装通过。
- 退出条件：重建后 sdist 不含 `node_modules`、二进制与缓存；干净环境从 sdist 安装通过。预估 0.5h。

#### 13.4 真实联调脚本

- 状态：脚本已完成（2026-11-24）；真实后端运行待联调，第 7.2 节记录表待回填。`integration` marker 已注册、`integration` extra 已声明、`Makefile` 已有 `test-integration` 目标。「默认跳过」机制已落地（2026-12-02 核对更正）：`pyproject.toml` 的 `addopts = "-ra -m 'not integration and not slow'"` 使默认 `pytest` 与 `make check` 均排除 integration 与 slow 用例（后续验证记录中的 49 deselected 即此机制），`tests/conftest.py` 另做代理环境隔离；联调用例内环境变量缺失时再 `pytest.skip` 双保险。
- 方案：在 `tests/integration/` 新增脚本，与第 7.2 节检查项一一对应（清单见该表）。每个脚本使用 `@pytest.mark.integration`；`TAIYIFLOW_BASE_URL`、`TAIYIFLOW_API_KEY`、`TAIYIFLOW_FLOW_ID` 任一缺失时在用例内 `pytest.skip`，保证 `pytest` 与 `make check` 默认不访问真实网络；头部注释写明前置条件（环境变量、后端版本、Flow 配置）；只从环境变量读取配置，不输出凭证。
- 入口：沿用 `make test-integration`；单项用 `pytest -m integration -k minimal_chat`。不新增重复的 Makefile 目标。
- 实施记录（2026-11-24）：`tests/integration/` 新增 14 个脚本（minimal_chat、multi_session、media_understanding、tool_approval、execution_control、request_defaults、mcp_http、browser_tools、collaboration、worker_lifecycle、permissions_subtasks、notifications、quotas_probes、license_rejection），公共部分在 `support.py`，统一由 `conftest.py` 在环境变量缺失时跳过。`tests/`、`tests/unit/`、`tests/contract/`、`tests/integration/` 各新增空 `__init__.py` 作为包标记，使联调脚本可与单测同名。
- 退出条件：`pytest -m integration --collect-only` 列出全部脚本；未配置环境变量时全量 pytest 仍为跳过且不触网；真实后端上最小对话脚本通过后，在第 7.2 节对应行记录结论。预估 2–3 天。

#### 13.5 核心示例

- 状态：已完成离线实施（2026-11-24）；真实后端运行待联调。、multi_session、tool_takeover、execution_control（含 pause 与 `resume(checkpoint)`）、skills、browser、worker。
- 方案：新增 `media.py`（文档/图片理解）、`mcp_http.py`（Streamable HTTP MCP）、`collaboration.py`（启用协同连接、接收任务）、`recovery.py`（断线对账后的 attach 与 AUTO 对账，不重复 execution_control.py 已覆盖的 pause/resume）、`worker_with_tasks.py`（自定义 task handler）；同步 docs/examples.md。
- 实施记录（2026-11-24）：新增 5 个示例（`media.py`、`mcp_http.py`、`collaboration.py`、`recovery.py`、`worker_with_tasks.py`），docs/examples.md 已同步；`mypy examples` 12 个文件通过。
- 退出条件：示例通过 Ruff 与 Mypy，只依赖环境变量；真实后端运行纳入第 7.2 节联调。预估 1 天。

### Phase 14 — 生产就绪项（P1）

- 状态：14.1–14.4 已完成离线实施与本地验证（2026-11-24）；CI 实际运行待仓库推送后确认，容器接入真实平台后的停机行为待联调。

#### 14.1 Worker 部署

- 现状（2026-11-24 核实）：`worker/cli.py` 已注册 SIGINT/SIGTERM 并在 `finally` 调用 `worker.aclose()`；`DigitalWorker` 已有 `drain_timeout`（默认 30 秒），`aclose()` 先 drain 再关闭。缺健康检查、容器与进程管理样例、结构化日志。
- 关闭顺序验证：以测试证明「停止接收新任务 → drain 等待在途任务 → 回报终态 → 关闭连接 → 清理资源」，drain 超时经既有诊断事件上报；不重复新增信号处理。
- 健康检查（可选，默认关闭）：`GET /health` 返回 200 与 JSON 状态（连接状态、在途任务数、Outbox 深度、最近心跳时间）；配置项 `health_check.port`（0 为禁用），默认仅监听本机回环地址，响应不含令牌与凭证。
- 容器与进程管理：`Dockerfile`（`python:3.12-slim`、安装 worker extra、非 root 用户）、`docker-compose.yml` 示例、systemd unit 示例；可参照 `../taiyiflow-javasdk` 的 Dockerfile 与 deploy 目录。
- 日志：由 Worker CLI 配置结构化 JSON 日志输出到 stdout，支持 `LOG_LEVEL`；库代码不配置全局 logging，logger 名 `taiyiagent.worker`；令牌与 credential 字段脱敏。格式化辅助函数归 15.3。
- 实施记录（2026-11-24）：
  - 关闭顺序：`aclose()` 调整为「停止接收 → drain → 关闭协同连接」，`_connection_ready` 在已关闭时不再重新上线；顺序用例在 `tests/unit/test_worker_runtime.py`。
  - 启动期停止：`run_worker` 此前在启动连接期间不响应停止信号，SIGTERM 要等到连接超时才生效。现启动与停止信号并行等待，信号先到即取消连接并以状态 offline 退出。
  - 健康检查：新增 `worker/health.py` 的 `HealthServer` 与配置 `health_check.port`（默认 0 为禁用）/`health_check.host`（默认仅回环地址）；`GET /health` 固定返回 200 与 `status`（ok/degraded/stopping）、连接状态、在途任务数、Outbox 深度、`last_heartbeat_at`，响应不含令牌与凭证。`last_heartbeat_at` 此前在 `start()` 时即被置为当前时间，现仅在连接成功或收到入站帧后更新。
  - 日志：CLI 入口统一配置 JSON 行输出到 stdout，级别由 `LOG_LEVEL` 控制，logger 名 `taiyiagent.worker`；库代码不配置全局 logging。
  - 入口偏差：`taiyiagent-worker` 改为 `taiyiagent.worker_entry:main`（薄包装，内部仍调用 `worker.cli:main`）。原入口在未安装 `worker` extra 时抛 `ModuleNotFoundError: cryptography`，现输出安装提示并以状态码 2 退出。
  - 部署样例：`Dockerfile`（多阶段、`python:3.12-slim`、uid/gid 10001 非 root 用户）、`.dockerignore`、`docker-compose.yml`（健康检查、SIGTERM、45 秒停止宽限期）、`deploy/worker.yml`、`deploy/worker.env.example`、`deploy/taiyiflow-worker@.service`；`deploy/worker.env` 加入 `.gitignore`。
- 验证记录（2026-11-24）：Podman 构建镜像并运行容器，进程以 uid 10001 运行，回环地址发布端口的 `/health` 返回 200、其他路径 404，`podman stop` 后容器退出码为 0，日志为 JSON 且不含 API Key；本机进程冒烟：启动期 SIGTERM 约 0.05 秒后以状态码 0 退出，平台不可达时约 15 秒后以状态码 2 退出并报告连接超时。以上均为平台不可达场景。
- 未验证：带在途任务的 drain 与终态回报（仅单测覆盖）、systemd 单元在真实 systemd 上的运行、compose 实际启动（仅 `docker-compose config` 校验）、编排平台对 `/health` 固定 200 的就绪探测用法。
- 发现（未修改）：Worker 处于 PAUSED 时若协同连接稍后就绪，`_connection_ready` 会调用 `online()` 覆盖暂停状态；是否与 Java SDK 一致尚未对照。
- 退出条件：`docker build` 成功且容器 `/health` 返回 200；`SIGTERM` 后 Worker 在超时内退出、无孤儿进程；日志为合法 JSON 且无敏感信息。预估 2–3 天。

#### 14.2 CI/CD 流水线

- 现状：`.github/workflows/` 只有 `docs.yml`（push main 的 `docs/**` 变更与手动触发，不覆盖 PR）。
- `ci.yml`（push main 与 PR）：矩阵 Python 3.12/3.13（决策 Q6）× macOS、Ubuntu；步骤为安装 `.[dev]` → `ruff check . && ruff format --check .` → `mypy src` → `pytest -m 'not integration' --cov` → 覆盖率门禁（含分支覆盖率不低于当前实测 82%）→ `pip-audit`。
- `build.yml`（tag `v*`）：安装依赖 → `python -m build` → 干净虚拟环境安装 wheel 并导入 → 上传 artifact；发布到 PyPI 为可选步骤，凭证使用 GitHub Actions secret，不写入仓库。
- `docs.yml` 增加 PR 触发（只构建，不部署）。
- 实施记录（2026-11-24，用户指令范围「Phase 13+14 含 CI」）：新增 `ci.yml`（push main、PR、手动触发；`test` 作业为 Python 3.12/3.13 × Ubuntu/macOS 矩阵，依次执行 Ruff check/format、`mypy src`、`pytest -m 'not integration' --cov --cov-fail-under=82`；`audit` 作业执行 gitleaks 与 `scripts/audit_dependencies.py`）、`build.yml`（tag `v*` 与手动触发；版本一致性检查、构建、干净虚拟环境安装 wheel 与 sdist、SBOM、上传 artifact；`publish` 作业仅在 tag 推送且仓库变量 `PUBLISH_TO_PYPI == 'true'` 时发布）；`docs.yml` 增加 PR 触发，只构建不部署。
- 验证记录：三个 workflow 通过 YAML 解析检查，本地已逐一执行其中的 Ruff、Mypy、pytest、构建、安装与审计步骤。GitHub Actions 实际运行记录（2026-12-02 经 API 核对回填）：首跑 `872e73f` audit 失败（gitleaks 许可）与二跑 `93b5b5e` docs pdoc 失败均已修复（见下方两条修复记录）；`ee0613c`（2026-11-29）CI success；`7e3283c`（2026-12-01）CI failure 系「Python 3.13 on macos-latest」单作业 cancelled（其余三矩阵作业与 audit 均 success，非代码缺陷）；最新 `6929c97`（2026-12-02 推送）CI 与 docs 工作流均 success，四矩阵作业与 audit 全绿。`build.yml` 尚无 tag 触发运行（0.1.0 未发布）。
- 使用方配置：PyPI 发布需仓库变量 `PUBLISH_TO_PYPI`、`PYPI_API_TOKEN` secret 与 `pypi` environment；GitLab 远端不执行这些 workflow。
- CI 首跑修复（2026-11-29）：GitHub Actions 首次实际运行（run 46225472745，提交 `872e73f`）中 `audit` 作业失败——`gitleaks/gitleaks-action@v2` 对组织所属仓库（含公开仓）强制要求 `GITLEAKS_LICENSE` secret，报「missing gitleaks license」。修复：`ci.yml` 改为直接下载开源 gitleaks CLI（固定 v8.30.1，linux_x64 官方 release 资产）执行 `gitleaks git --redact --exit-code 1 .`，不再依赖 action 与许可 secret；`docs/deployment.md` 同步。四个 test 矩阵作业该次运行结果见 GitHub Actions；本地沙盒禁止 curl 下载外部文件，gitleaks CLI 本地复扫未执行，密钥扫描以 CI 实际运行为准。
- CI 第二跑修复（2026-11-29）：docs 工作流（run 46237776509，提交 `93b5b5e`）build 作业在「Generate API reference (pdoc)」步骤失败。根因：`docs` extra 仅含 pdoc，而 `scripts/build_api_docs.py` 显式让 pdoc 导入 `taiyiagent.worker`（依赖 `cryptography`，属 `worker` extra）与 `taiyiagent.otel`（依赖 `opentelemetry-api`，属 `otel` extra）；本地验证一直使用装有 dev extra 的 `.venv` 故未暴露，CI 干净环境 `pip install -e '.[docs]'` 后 pdoc 导入即 `ModuleNotFoundError`。修复：`docs` extra 增加自引用 `taiyiflow-sdk[otel,worker]`，核心包依赖保持最小不变。已用 Python 3.12 干净虚拟环境按 CI 同款命令复现失败并验证修复后 pdoc 生成成功（JsonValue 递归别名解析警告为已知无害项）。
- 退出条件：PR 提交后 CI 自动运行；tag 触发构建。新增或修改流水线须用户明确指令。预估 1 天。

#### 14.3 安全合规基线

- `SECURITY.md`：漏洞报告渠道、响应时限、安全边界声明。
- `pip-audit`：与 14.2 的 CI 步骤共用，critical 阻断；本地提供 `make audit`；可选以 `safety` 作为补充。
- 构建时生成 CycloneDX SBOM（`cyclonedx-py`），随发布物归档。
- CI 用 `gitleaks` 扫描提交历史，防止密钥泄露。
- 对权限链、凭证存储、路径沙盒做一次独立审计并记录结论。
- 实施记录（2026-11-24）：新增 `SECURITY.md`（报告渠道为 GitHub Security Advisory 私密漏洞报告，需仓库管理员开启「Private vulnerability reporting」；确认 3 个工作日、评估 10 个工作日、修复 90 天）；新增 `audit` extra 与 `scripts/audit_dependencies.py`（`pip-audit`，仅 CRITICAL 使退出码非 0），`make audit` 与 `make sbom`；`build.yml` 在构建时生成 CycloneDX SBOM；本地 2026-11-24 审计 Python 3.12 环境（dev + audit）无已知漏洞。`gitleaks` 未在本地运行。
- 独立审计结论（权限链、凭证存储、路径沙盒，2026-11-24）：
  - 已确认符合设计：File/Search 经 `resolve()` 后做根目录包含判断，拒绝符号链接逃逸；Shell 不使用 `shell=True`；stdio MCP 默认拒绝；后台进程句柄为私有注册表；凭证存储为 AES-256-GCM、文件权限 0600；健康检查响应不含敏感信息。
  - 已复核（H、M 级为本人读码确认）：
    - H1 未分类工具按非写操作处理：`PermissionPolicy.is_mutating` 使用固定工具名单，MCP 工具、自定义工具与 `run_subtask` 不在名单内，READONLY 策略下直接放行。与 Java SDK 行为一致，属继承的设计边界而非移植偏差。
    - M1 Shell 子进程继承完整环境变量，包含进程内已有的密钥。
    - M2 Shell 命令白名单只比对 `argv[0]`；AUTO 策略的高危守卫对 `find -exec`、`git -c alias…`、`python -c` 无覆盖。
    - M3 `redact()` 只覆盖 `__TOKEN__=`、`Authorization: Bearer` 与 `api_key` 形式，`access_token=`、JSON 内的 `"api_key"`、Basic、URL userinfo 不在覆盖范围；persistentToken 刷新以 GET query 携带令牌，异常链可能带出 URL。
    - M4 项目指令目录只做词法校验，解析时跟随符号链接。
    - M5 HTTP MCP 服务地址无目标限制。
  - 审计代理结论（未逐条复核）：M6 浏览器网络策略的主机命中会跳过 IP 规则，存在 DNS 重绑定窗口；L1 凭证存储读取时不校验文件权限且未使用 AAD；L2 取消或暂停后落下的工具结果不回报（既有设计）；L3 `before` Hook 改写后的参数不再过权限检查；L4 审批裁决只按 call ID 关联，不绑定会话；L5 插件管理器 `log.exception` 输出原始 traceback；L6 路径检查与使用之间存在 TOCTOU，`list_files` 的 stat 跟随符号链接。
  - 以上发现均未修改，是否加固及与 Java SDK 的对照待决策；`SECURITY.md` 已声明其中 Shell 环境、READONLY 未分类工具、HTTP MCP 与脱敏范围四项边界。
- 加固决策（2026-11-29，决策 Q13，方案 B）：逐项三方复核完成（Python 读码 + Java 对照 + Electron 仲裁 + 离线守卫探针实测）。关键修正与补充：H1 的「与 Java 一致」属实，但 Electron READONLY 为只读白名单（名单外 deny），Java/Python 为写操作黑名单（名单外放行），即 Java 本身已宽于 Electron；M2 实测确认 `find . -exec rm -rf / {} +`、`git -c alias.x='!rm -rf /' x`、`find / -delete` 三类载荷通过 AUTO 守卫（`python -c` 内嵌删除已被拦截），缺口为三方共有；M3 中 persistentToken 走 GET query 是第三方 xeai SSO 协议约束（该端点不在后端仓库，Java 同样 query 携带），SDK 不能单方面改 POST，但 `redact()` 不覆盖 `persistent_token=` 且 `_exchange()` 的 `raise … from exc` 会把含完整 URL 的 httpx 异常留在异常链，构成实际可触发的令牌泄露路径。定案范围：本轮修 M3+L5、M4、L1（仅 load 权限告警，AAD 后续项）、L6（仅 `list_files` lstat）；H1/M2 转跨 SDK 对齐提案；M1/M5/M6/L2/L3/L4 维持与 Java 一致，SECURITY.md 补齐边界声明。
- Q13 实施记录（2026-11-29，四批次离线完成，未提交）：
  - 批次 1（M3+L5）：`errors.redact` 扩展覆盖 `access_token`/`persistent_token` 键值（含 `-` 变体与 JSON 引号形式）、`Authorization: Basic`、URL userinfo（`scheme://…@` → `scheme://***@`），既有三类覆盖保持不变；`worker/auth.py _exchange()` 全部失败分支改 `from None`，消息只含 HTTP 状态码或异常类型名，不再把携带令牌 URL 的 httpx 异常挂入异常链；新增 `observability.RedactingFormatter`（包根导出，`__all__` 147→148，第 3.4 节已登记），供文本 handler 显式挂载，库内 9 处 `log.exception` 调用点不改（异常传播语义不变，渲染层脱敏）。
  - 批次 2（M4）：`instructions.py` 配置根改 `expanduser().resolve(strict=True)`（不可解析即跳过），`_discover` 读取前 `resolve(strict=True)` 并复查对已解析根的包含关系，指向目录外的文件/子目录链接被跳过；目录内链接与链接根本身正常加载，披露路径仍为相对名。
  - 批次 3（L1）：`worker/credentials.py` load 与 `_read_key` 前检查 POSIX 权限位，宽于 0600（group/other 任意位）记 warning（只披露文件名与八进制模式，不含全路径与秘密值），不拒绝读取；非 POSIX 跳过。AAD 未做（密文格式迁移，登记后续项）。
  - 批次 4（L6）：`plugins/files.py _list_files` 改 `lstat` + `stat.S_ISDIR/S_ISREG`，符号链接（含断链与目录链接）只报自身名字、`directory=False`、`size=0`；TOCTOU 完整修复不做，SECURITY.md 声明。
  - 文档：SECURITY.md 保护清单更新（lstat、指令目录、凭证权限告警、脱敏新覆盖面），边界声明由 4 条扩为 12 条（M1/M2/M5/M6/L2/L3/L4/L6/AAD/文本 handler/SSO query 约束逐项登记，H1/M2 标注跨 SDK 提案）；docs/api.md（148 项 + RedactingFormatter 行）、observability.md（RedactingFormatter 用法）、migration-from-java/troubleshooting/deployment 的脱敏范围描述同步；CHANGELOG [Unreleased] 补修复与新增条目。
  - 测试：新增 `tests/unit/test_security_hardening.py` 36 用例（redact 参数化 16 + 结构保留 3 + 换牌异常链 4 + RedactingFormatter 3 + 指令目录 5 + 凭证权限 3 + list_files lstat 1 + 导出边界 1）。
  - 验证：全量 836 passed / 47 deselected（40 integration + 7 slow），Ruff check 全绿、`ruff format --check` 197 文件通过、Mypy strict 75 个源码文件通过。跨 SDK 提案（H1 READONLY 白名单化、M2 守卫补 find/git alias 类）已于 2026-11-29 提交 Java 仓（提交 `377dfac`，`.github/prompts/proposal-taiyiflowJavaSdk-cross-sdk-security-alignment.prompt.md`，含 Java fc769db 基线离线探针复测证据），D1/D2/D3 已于 2026-11-29 按推荐 A/A/A 定案，Python 先行跟随实施（见下条），Java 已于 `ee3571a` 落地并于 2026-12-02 核对一致。
- H1/M2 跟随实施（2026-11-29，D1/D2/D3 按推荐 A/A/A 定案后按 P4 模式先行落地；Java 侧已于 `ee3571a` 落地，2026-12-02 逐项核对语义一致：READONLY_TOOLS 19 项白名单、git 配置注入键集合（`alias.*`、`core.pager/editor/sshCommand/fsmonitor`、`diff.external`、`filter.*.clean/smudge/process`、`credential.helper`）、find `-exec/-execdir/-ok/-okdir/-delete` DENY 矩阵与 Python 完全一致；Electron 的 READONLY 本就是白名单制无需改动，M2 守卫补盲经实测 `security.js` 当日尚未同步，已于 2026-12-02 在 Electron 仓补齐并验证，见第 9 节）：
  - H1（D1-A/D3-A）：`hooks.py` 新增 `READONLY_TOOLS` 白名单（19 项，按 SDK 实际注册只读工具收编，桌面专有 terminal_capture/terminal_read/get_sso_token 不引入）与 `PermissionPolicy.is_read_only()`（浏览器/桌面前缀沿用只读后缀白名单）；`PermissionPolicy.decide()` READONLY 分支改 fail-closed；`MUTATING_TOOLS` 补 `run_subtask`（CONFIRM ASK、ask/plan 禁用，均收紧）；`security/gate.py` READONLY 白名单 DENY 置于显式 allow 规则匹配之后（allow 可豁免），黑名单内写工具维持原「只读模式禁止执行该工具」消息与位置；`plugins/manager.py _visible` READONLY 目录过滤同步 `is_read_only`，ask/plan 过滤维持 `is_mutating`；gate 类注释偏差清单改写。CONFIRM 未分类放行语义不变（不移植 Electron confirm 桶）。
  - M2（D2-A 保守粒度）：`command_guard.py` 新增 `_indirect_execution_message`（插入 destructive 之后）：`find`/`gfind` 含 `-exec/-execdir/-ok/-okdir` 或 `-delete` 一律 DENY；`git -c`/`-c<value>`/`--config-env[=]` 注入键（`alias.*`、`core.pager/editor/sshCommand/fsmonitor`、`diff.external`、`filter.*.clean/smudge/process`、`credential.helper`）DENY，`!` 前缀 alias 体按现有守卫递归复查（复用 MAX_DYNAMIC_NESTING 预算）；`_dynamic_execution_message`（eval/env -S）嵌套检查联动接入间接执行判定。不扩解析器。
  - 测试：`test_permission_gate.py` +8（未分类 DENY 参数化 4、白名单 19 项逐一 ALLOW、allow 豁免、deny/ask 规则仍优先、CONFIRM/AUTO 黑名单回归、类别覆盖、AUTO 端到端间接执行）、`test_command_guard.py` +22（deny 矩阵 17 载荷含 -execdir/-ok/--config-env/大小写/gfind 变体、良性反例 5、消息断言、alias 递归、eval 嵌套）、`test_plugins.py` +1（目录可见性三档对照）。
  - 文档：SECURITY.md H1/M2 边界声明撤销并移入保护清单（黑名单边界改写为 CONFIRM 未分类语义）；docs/hooks.md 策略表加未分类列 + 白名单清单 + 迁移提示 + 决策顺序更新；docs/plugins.md Shell 段补间接执行拦截；CHANGELOG [Unreleased] 新增「变更（破坏性收紧）」节（READONLY 白名单化迁移指引 + run_subtask 入黑名单）与 M2 修复条目。
  - 验证：全量 892 passed / 47 deselected（40 integration + 7 slow），Ruff check/format 全绿（197 文件）、Mypy strict 75 源码文件通过。破坏性收紧随下一个 minor 发布（0.x 阶段口径见 docs/versioning.md）。
- H1/M2 三端核对复核（2026-12-02，Electron M2 补盲后 Python↔Electron 逐项读码核对，结论：Python 无需改动）：
  - 核对对象修正：Electron 守卫实现位于 `src-electron/agent-runtime/security.js`（命令分析在同目录 `shell-command-analysis.js`），此前记录中的 `utils/security.js` 路径不准确，以本条为准。
  - M2 三项逐项一致：① find `-exec/-execdir/-ok/-okdir/-delete` DENY 矩阵——Electron `indirectExecutionMessage` 与 Python `command_guard._indirect_execution_message`（L582 注入键清单、L627–631 `-c`/`--config-env=` 解析）语义等价；② git `-c`/`--config-env` 可执行键注入——Electron `gitConfigInjectionMessage`（security.js L932）键集合与 Python 完全一致，`!` alias 体双侧均递归复查；③ eval/env -S 嵌套递归——Electron L1028 递归接线修复 vs Python `MAX_DYNAMIC_NESTING=4` 有界递归 + `shell_analysis._unwrap_env` 对 `-S` 标记 dynamic-env opaque（AUTO 档 opaque 仍过守卫），实现路径不同、拒绝语义等价。
  - H1/D1-A/D3-A 复核一致：`hooks.py` READONLY_TOOLS 19 项 fail-closed 白名单、`is_mutating` 黑名单保留给 CONFIRM 与 ask/plan 过滤（含 run_subtask）、`gate.py` 白名单 DENY 位于显式 allow 规则之后（豁免通道）、`docs/hooks.md` 迁移指引与决策顺序描述与实现一致。
  - 两处表面差异核实为合理偏差（非缺口，登记备查）：① Electron `analyzeShellCommand` 接受结构化 `{command, args}` 而 Python gate 只分析 `extract_command` 文本——Python `ShellPlugin.execute` 只消费字符串 `command`（非字符串直接报错，不消费 args 数组），守卫分析的正是真实执行内容，无绕过面；`shell_analysis.analyze()` 已预留 `structured_command/structured_args` 入参，18.2 扩展执行面时须同步接线 gate 分析。② Electron `guardLoaderEnv`（LD_PRELOAD/NODE_OPTIONS 类加载器 env 守卫）不移植——Python Shell 子进程 options 仅 cwd/stdout/stderr/start_new_session，无 env 参数通道、无注入面；18.2 引入显式 env 后须重新评估该守卫的适用性。另 `extract_command` 不识别 camelCase `rawCommand`，但执行面同样不接受该拼写（安全失败而非绕过），与 Q18=B 不引入 rawCommand 的定案一致。**两项接线提醒均已于 2026-12-02 随 18.2 闭环**：① gate 新增 `analyze_command_arguments` 结构化优先分析；② 显式 env 引入后注入面成立，`guard_loader_env` 已按 Electron 键清单移植并接入 AUTO 档（见 18.2）。
  - 测试证据：`tests/unit/test_command_guard.py`（逐项对照 Java Deny 矩阵 + M2 22 用例）、`test_permission_gate.py::test_auto_guard_denies_indirect_execution_end_to_end`（`find -exec rm -rf /`、`find / -delete`、`git -c alias.x='!rm -rf /'` 拒绝，`find . -name '*.py'`、`git -c color.ui=always status` 放行）、`test_readonly_allow_rule_exempts_unclassified_tool`（D3-A 豁免）、`test_extract_command_semantics`（数组 command JSON 拼接语义锁定）。相邻面顺带核对正常：watchdog `derive_tool_timeout`（媒体 1740/3540s、子任务 3600s，`test_watchdog.py` 覆盖）、技能安全链（slug/frontmatter/归档穿越/符号链接/压缩比）。
  - 结论：三端 H1/M2 对齐闭环维持（Java `ee3571a` 已核对、Electron 补盲 281 守卫用例 + 1735 回归 passed 未提交、Python 既有实现无需改动）；本条为纯核对记录，无代码与测试变更。
- 退出条件：上述文件与 CI 步骤就位，审计结论记入本文档；Q13 范围内四项加固完成离线实施与验证。预估 1–2 天（审计）+ 2–3 天（Q13 加固）。

#### 14.4 工程化（决策 Q8，整体 P1）

- `scripts/release.sh`：检查 main 分支与干净工作区 → 更新 `pyproject.toml` 版本 → 更新 `CHANGELOG.md` → 完整质量门禁 → 构建 wheel、sdist 与 SBOM → 干净虚拟环境安装验证 → 创建 tag `v{version}` → （可选）`twine upload`；发布流程写入 docs/deployment.md。
- `CHANGELOG.md`（Keep a Changelog 格式，记录 0.1.0）、`CONTRIBUTING.md`（开发环境、代码风格、PR 流程、测试要求）、`.github/ISSUE_TEMPLATE/bug.yml` 与 `feature.yml`、`.github/PULL_REQUEST_TEMPLATE.md`。
- `SECURITY.md` 与 `pip-audit` 只在 14.3 登记，不重复。
- 实施记录（2026-11-24）：新增 `scripts/release.sh`（参数 `<version> [--tag] [--upload]`；默认为演练模式，校验与构建完成后还原版本文件，不留改动；`--tag` 提交版本文件并创建 annotated tag；`--upload` 另做 `twine check` 与上传；脚本不推送）、`CHANGELOG.md`（Keep a Changelog 格式）、`CONTRIBUTING.md`、`.github/ISSUE_TEMPLATE/bug.yml`、`feature.yml`、`.github/PULL_REQUEST_TEMPLATE.md`；发布流程写入 docs/deployment.md。
- 验证记录：在仓库的一次性副本中以 Python 3.12.13 走通守卫检查（非 main、工作区不干净、tag 已存在、非法版本号）、演练模式与 `--tag` 模式；`--upload` 未执行。本仓库未运行发布脚本。
- 退出条件：发布脚本在本地走通到「创建 tag」之前的各步（不发布）；工程文件齐备。预估 1 天。

### Phase 15 — 质量提升项（P2）

- 状态：已完成离线实施与本地验证（15.1–15.5 于 2026-11-29 完成）；真实平台下的长时间运行与可观测性行为仍待使用方验收；0.1.0 发布后 1–2 周窗口。

#### 15.1 测试基础设施

- Golden fixtures：`tests/fixtures/` 目前为空，契约数据内联在 `tests/contract/`。提取 `chat_request_full.json`、`stream_events/`（11 类事件各一个样本）、`tool_call_result.json`、`collaboration_envelope.json`、`config_full.json`（含 license），契约测试改为从文件加载，并提供 `tests/fixtures/README.md`。Java SDK 当前没有 JSON fixture 文件，「与 Java 共享」不作为前提，README 只约定后端协议变更时的更新方式。预估 1 天。
- 协议鲁棒性测试：Phase 2 已声明覆盖 WS 分片文本、错误 JSON 与 SSE 多行 data；2026-11-24 检索未见 BOM、CRLF 与非法 UTF-8 相关用例。补齐 SSE 帧解析（空 event、超长帧、非法 UTF-8、BOM、CRLF 与 LF）、WS 分片（超大文本分片、二进制帧、空帧、乱序关闭）、JSON 容错（未知字段、null、类型错误、嵌套深度），用参数化测试覆盖。预估 1–2 天。
- 覆盖率提升：含分支覆盖率从当前 82% 提升到 85% 以上。重点按实测补齐 `worker/cli.py` 58%、`skills/archives.py` 60%、`skills/tools.py` 60%、`worker/tasks.py` 63%、`browser/runtime.py` 66%、`skills/manager.py` 66%、`plugins/runtime.py` 66%；`errors.py`（97%）与 `tools/outbox.py`（87%）已达标，不列为重点。预估 2–3 天。
- 实施记录（2026-11-29，离线完成）：fixtures 实际落在 `tests/contract/fixtures/`（15 个 JSON + README，加载 helper 为 `tests/contract/fixtures.py`），既有契约测试改为文件加载并新增 `test_golden_fixtures.py`；`tests/unit/test_protocol_robustness.py` 66 个参数化用例覆盖 BOM/CRLF/非法 UTF-8（httpx 替换行为已固定并注释）/截断帧/WS 关闭语义；覆盖率 82.3% → **85.21%**（新增 101 用例：`test_skills_lifecycle.py` 50、`test_worker_tasks_coverage.py` 31、`test_worker_support_coverage.py` 20），全量 764 passed / 35 skipped，Ruff 全绿。`browser/runtime.py` 仍 66%（依赖真实 Chromium，属待联调范围，离线不强补），达标结论含该模块拖累。

#### 15.2 文档补齐

- API 参考：用 `pdoc` 生成并在 CI 部署，`docs/api.md` 作为入口。预估 0.5 天。
- Java→Python 迁移指南 `docs/migration-from-java.md`：命名映射（扩展第 3.2 节）、API 差异（Builder→构造参数、同步→异步）、配置映射（Java 三层→Python 两层）、迁移陷阱（`await` 与 `wait`、`shutdown` 与 `aclose`、异常层级差异）、代码示例对照。预估 1 天。
- 故障排查 `docs/troubleshooting.md`：连接、审批、恢复、工具、Worker、授权六类问题，每项含症状、可能原因、诊断与处置。预估 1 天。
- 部署运维：扩展 docs/deployment.md（systemd、Docker、K8s 探针、日志收集、监控告警、升级与回滚）。预估 1 天。
- 实施记录（2026-11-29，离线完成）：
  - API 参考：新增 `docs` extra（`pdoc>=14,<17`）与 `scripts/build_api_docs.py`（生成到 `docs/public/api/`，gitignore + sdist 排除，`make docs-api`）；`docs/api.md` 入口含稳定 API 边界（包根 145 项导出）、分组速查与异常层级树；`docs.yml` 增加 Python 3.12 + pdoc 生成步骤，触发路径扩展至 `src/taiyiagent/**`。Pydantic 注入 BaseModel 派生类 docstring 的 mkdocs admonition 死链已处理：`WireModel` 补正式 docstring + 生成脚本剥离残留块（输出死链 0）。pdoc 对递归 TypeAlias `JsonValue` 的注解解析警告不影响生成，未改协议代码。
  - 迁移指南：命名映射与第 3.2 节一致并按实际代码校正（Hook 签名含 `session_id`、`WorkerIdentity` 必填 `display_name`、`WorkerAuth` 工厂方法）；含三层→两层配置映射表、10 条迁移陷阱、`package_file` 与无 `getRun()` 两处有意协议差异。
  - 故障排查：六类齐备；关闭码 4000–4009、license 三类拒绝信号、`report_unknown` 禁止重跑、fail-closed 审批等语义与代码/既有文档核实一致。
  - 部署运维：deployment.md 新增 K8s 部署（单实例 Recreate、就绪探针检查 `connected`、停止宽限、目录分离，含 YAML 样例）、日志收集与监控告警（7 项信号表）、升级与回滚（排空→切换）、平台支持矩阵（Windows 实验性标注，16.1 的 README/deployment 文档部分随之完成）。
  - 验证：VitePress `docs:build` 死链检查通过（api.md 用 `<script setup>` 导入 `withBase` 解决 SSR 下 `$withBase` 不可用）；Ruff check/format 全绿（179 文件）、Mypy strict 72 文件通过、全量 764 passed / 35 skipped。侧边栏/README/getting-started 链接已更新。`docs.yml` 的 pdoc 步骤当时尚未在 GitHub Actions 实际运行（后续二跑失败与修复见 14.2 CI 第二跑修复记录；`6929c97` 起 docs 工作流已 success）。

#### 15.3 可观测性（决策 Q9：日志与事件回调留 P2，OTel 移至 16.6）

- 状态：已完成离线实施与本地验证（2026-11-29）；真实平台下的事件与日志行为待使用方联调确认。
- 实施记录（2026-11-29）：
  - 登记：第 3.4 节冻结 `setup_json_logging` / `JsonLogFormatter`（包根导出，`__all__` 145→147）与 `WorkerEvent` / `WorkerEventKind` / `WorkerHook.on_event`（`taiyiagent.worker` 命名空间导出，不进包根）及 `action` 取值表。
  - 日志辅助：新增 `src/taiyiagent/observability.py`；只配置 `taiyiagent` 命名 logger（级别、`propagate=False`、替换 handler），不触碰 root；`message`/`exception` 复用 `errors.redact`；`session_id`/`run_id`/`tool_name`/`duration_ms` 仅经 `extra=` 提供时输出并做类型归一。Worker CLI `configure_logging` 改为薄包装（保留 `LOG_LEVEL` 语义与退出码 2），CLI 字段 `time`→`timestamp`，deployment/digital-worker 文档与既有 CLI 测试同步。
  - 事件回调：新增 `worker/events.py`（frozen dataclass + StrEnum）；`WorkerHook.on_event` 默认空实现向后兼容；发射点覆盖 connection（connected/disconnected/kicked/refused）、task（started/finished，primary 与 reserved 两路径）、outbox（flushed 计数汇总/flush_failed）、error（与 `on_error` 同源，stage 作 action）。回调异常仅记 warning，不递归 `on_error`、不影响执行；detail 全部脱敏且不含结果正文。
  - 布线：`CollaborationPlugin` 新增内部观察点 `on_connection_lost`（socket 结束与心跳静默两处触发，仅先前 connected 时发射一次；观察者异常吞掉记日志）；`DigitalWorker.start` 布线 `on_connection_lost`/`on_connection_error`。`FakeCollaboration` 测试替身补齐两个新观察点。
  - 测试：新增 `test_observability.py`（10 用例：命名空间隔离、脱敏、extra 字段、数值级别、handler 替换、formatter 独立复用）、`test_worker_events.py`（11 用例：四类事件、重连、primary 路径、Outbox 计数与失败、观察者异常隔离、同步回调、导出边界）、`test_collaboration.py` 增 2 用例（未建连不发 lost、静默断开与观察者异常不破坏重连）。
  - 文档：api.md 增可观测性分组与 Worker 事件行（147 项）；deployment.md 日志字段表更新 + `setup_json_logging` 用法 + 事件表与 AlertHook 示例；digital-worker.md 同步。发现并修复 15.2 遗留缺口：pdoc 只传包目录时不遍历未被包根 import 的子模块，`build_api_docs.py` 显式追加 `taiyiagent.worker`/`taiyiagent.collaboration`/`taiyiagent.observability`，Worker API 现出现在参考中（admonition 死链仍为 0）。
  - 验证：全量 787 passed / 35 skipped（净增 23 用例）、覆盖率 85%（门槛 82%）、Ruff check/format 全绿、Mypy strict 74 文件通过、pdoc 重建 + VitePress `docs:build` 死链检查通过。
- 结构化日志辅助：`taiyiagent/observability.py` 提供 `setup_json_logging(level, stream)`（决策 Q12，避免与标准库 `logging` 同名），只能由调用方或 Worker CLI 显式调用，库代码不配置全局 logging；字段为 `timestamp`、`level`、`logger`、`message`、`session_id`、`run_id`、`tool_name`、`duration_ms`；敏感字段复用既有脱敏逻辑。签名与字段语义见第 3.4 节；Worker CLI `configure_logging` 改为其薄包装，CLI 字段 `time` 统一为 `timestamp`。
- Worker `on_event` 回调：连接状态变化、任务状态变化、Outbox 事件、错误事件，供使用方实现告警。已登记为 `WorkerHook.on_event(WorkerEvent)` + `WorkerEventKind`/`WorkerEvent`（`taiyiagent.worker` 命名空间导出，见第 3.4 节）；不新增 `DigitalWorker` 构造参数，经既有 `worker_hooks` 分发；`disconnected` 依赖 `CollaborationPlugin` 内部新增 `on_connection_lost` 观察点。
- 预估：原含 OTel 合计 2–3 天，OTel 移出后重估为 1 天（日志辅助 + 事件模型与发射点 + 测试与文档）。

#### 15.4 性能基准

- `benchmarks/`：`bench_event_throughput.py`（1000 事件/秒的流式消费延迟分布）、`bench_tool_dispatch.py`（100 个并发工具调用的调度延迟）、`bench_session_concurrency.py`（50/100/200 会话并行的内存与 CPU）、`bench_outbox.py`（10000 条 Outbox 记录的写入与补传）。
- 结果记入 `benchmarks/RESULTS.md`，标注硬件、OS 与 Python 版本，只做趋势参考，不做绝对门禁。预估 2 天。
- 选型定案（2026-11-29）：不引入 `pytest-benchmark`/`asv`，采用独立可执行脚本 + 共享 `benchmarks/support.py`。理由：四个目标均为宏观场景（延迟分布、tracemalloc 内存、CPU 时间、万条级 Outbox），微基准计时器不适配；独立脚本不增加 dev 依赖、不进 `pytest` 默认收集，`make bench` 统一入口。脚本只依赖核心包与标准库，本地假流/假 REST（httpx MockTransport）驱动，不访问真实网络。
- 测量口径：事件吞吐用假流按 1000 事件/秒节流，测「生产者 yield → 消费者收到」端到端延迟分布（p50/p95/p99/max）与实际吞吐；工具调度测 Permission→before→takeover→插件→after 全链 100 并发批次的单调用延迟与批次墙钟；会话并发对 50/100/200 并行会话测 tracemalloc 峰值内存与进程 CPU 时间；Outbox 对 FileReportOutbox 测 10000 条写入（含 fsync）、重启加载与经 ToolResultReporter 的补传（假 REST），容量上限显式调高到 10000 并如实标注。RESULTS.md 记录环境（CPU/OS/Python）与运行日期，注明非门禁。
- 状态：已完成离线实施与本地验证（2026-11-29）。
- 实施记录（2026-11-29）：
  - 交付：`benchmarks/support.py`（假流布线、假 REST、延迟分布统计、环境标注）+ 四个基准脚本 + `benchmarks/README.md`（口径与运行方式）+ `benchmarks/RESULTS.md`（Apple M4 / macOS 27.2.1 / Python 3.13.7 首次基线）；`make bench` 入口；CONTRIBUTING 增性能基准一节；CHANGELOG `[Unreleased]` 登记；sdist 排除 `benchmarks/`；Ruff `src` 根加入 `benchmarks` 使 support 按第一方分组。
  - 基线结果：事件吞吐 1000.1 事件/秒、p50 0.068ms / p99 7.9ms；工具调度 100 并发批次约 1ms、单调用 p50 0.006ms；会话并发 50/100/200 峰值内存 1.10/2.14/4.28 MiB（约 21 KiB/会话，近似线性）；Outbox 10000 条写入 7.0s（fsync）、重启加载 1.25s、补传 11.6s。
  - 基准发现并修复真实缺陷：`InMemoryReportOutbox._update` 每次状态变更全量重算所有条目序列化尺寸（O(n)），万条积压下补传退化为 O(n²)，首次运行 600 秒超时；改为增量记账（旧尺寸差值），语义不变。修复后同规模补传 11.6s，Outbox/恢复/对账相关 61 用例与全量门禁通过。
  - 验证：全量 782 passed / 40 deselected（integration），覆盖率 85.39%（门槛 82%）、Ruff check/format 全绿（190 文件）、Mypy strict 74 文件通过；四个基准脚本本地实际运行并记录。基准不进 pytest 收集与 CI 门禁。

#### 15.5 长期运行测试

- `tests/unit/test_long_running.py`，标记 `slow`：1000 次会话创建/关闭循环（`tracemalloc` 查内存泄漏）、100 次 WS 连接/断开/重连、10000 条 Outbox 写入后的容量控制、30 分钟模拟持续事件流；全部使用本地假服务。
- `slow` marker 须注册并默认排除，`pytest` 与 `make check` 不运行，`make stress` 触发。预估 1–2 天。
- 状态：已完成离线实施与本地验证（2026-11-29）；真实平台长时间运行行为仍属使用方验收范围。
- 实施记录（2026-11-29）：
  - 交付：`tests/unit/test_long_running.py` 7 个 `slow` 用例覆盖四个场景——①1000 次会话 chat→drain→aclose 循环，20 次预热后 tracemalloc 快照对比（增长阈值 2 MiB，远低于按 15.4 基线约 21 KiB/会话的泄漏量级），并断言 `sessions._sessions`/`resume_leases._leases`/`approvals._pending`/`_resume_drains` 清空与无孤儿任务；②100 次 WS 断线重连：`websockets.asyncio.server.serve` 本地回环假服务，首段以 1001 异常结束、重连段走 attach 补发并 close，AUTO 恢复经假 REST（checkpoints 空 + session status executing）走 attach 路径，断言 200 次连接、start/attach 首帧各 100、消息零丢失；另附 100 次连接拒绝用例验证 `StreamConnectionError` 无泄漏；③10000 条 Outbox 写入（容量显式调高并如实标注）后第 10001 条拒绝、重启加载完整、`flush_now` 经假 REST 全部 REPORTED 且字节记账归零，另附默认容量 1000 上限用例；④模拟 30 分钟持续事件流：虚拟时钟 10 事件/秒共 18000 事件（16200 消息 + 1800 心跳）+ close，走真实事件管线与 watchdog，断言零丢失零心跳丢弃；另附慢消费者变体（队列容量 8、5000 消息）验证背压下消息零丢失、仅心跳可丢弃。
  - 布线：`pyproject.toml` 注册 `slow` marker 且 `addopts` 默认 `-m 'not integration and not slow'`；`make stress` 新目标，`make test-offline`、CI Test 步骤与 `scripts/release.sh` 门禁表达式同步改为排除 slow；CONTRIBUTING 增「长期运行测试」一节，docs/verification.md 增 slow 章节并强调不能替代真实平台长时间运行验收；CHANGELOG `[Unreleased]` 登记。
  - 验证：`pytest -m slow` 7 passed（约 47s，其中 Outbox 万条 fsync 写入+补传约 38s）；默认 `pytest` 782 passed / 47 deselected（40 integration + 7 slow），确认 slow 不进默认路径与 CI；Ruff check/format 全绿（191 文件）、Mypy strict 74 文件通过。

### Phase 16 — 生态扩展项（P3）

- 状态：16.1–16.6 已全部完成离线实施与本地验证（2026-11-29）；0.2.0 规划。16.1 已随 15.2 完成；16.6 已于 2026-11-29 完成离线实施与本地验证；16.2–16.5 为文档与示例交付，同日完成（Notebook 真实内核运行与后端版本对照属使用方验收范围）。

#### 16.1 Windows（决策 Q7：实验性支持）

- 现状：Shell 与进程管理已有 `os.name` 分支兜底；Windows 下进程清理只 `process.kill()` 主进程，不杀进程树；CLI 的 `add_signal_handler` 在 Windows 不可用，只能靠 `KeyboardInterrupt` 退出。未做任何验证。
- 方案：在 README 与 docs/deployment.md 标注「Linux/macOS 优先，Windows 实验性支持」并写明上述差异；不进 CI 必过矩阵，不做专门改造。
- 状态：已完成（文档标注随 15.2 交付：README「平台支持」段与 docs/deployment.md「平台支持矩阵」，2026-11-29 复核确认无遗漏）。

#### 16.2 Jupyter / Notebook

- 提供 `examples/jupyter_notebook.ipynb`；文档说明 Notebook 中直接使用 `async for`，无需 `asyncio.run`；如有需要再提供 `display_events(session)` 渲染辅助。预估 0.5 天。
- 实施口径（2026-11-29 定案）：Notebook 内联「最小事件渲染」单元格（`async for` + `IPython.display` 增量刷新），不新增库级 `display_events` API（计划原文为可选项，避免为单一场景扩公共 API）。文档落在 docs/getting-started.md「在 Jupyter / Notebook 中使用」与 docs/examples.md，说明 ipykernel 事件循环、禁用 `asyncio.run`、跨单元格持有 agent 与最终 `aclose()`。
- 状态：已完成离线实施（2026-11-29）。交付 `examples/jupyter_notebook.ipynb`（7 单元格：环境说明、创建 agent、流式对话增量刷新、多会话 `asyncio.gather` 并行、`aclose()` 收尾）；getting-started.md 与 examples.md 相应章节就位；CHANGELOG `[Unreleased]` 登记。Notebook 在真实 Jupyter 内核中的运行属使用方验收范围，离线仅校验 ipynb 结构合法与示例签名同实际 API 一致。

#### 16.3 同步用法

- 文档给出「最小同步包装」模式：外层普通函数用 `asyncio.run` 驱动，内部 `async with TaiyiAgent(...)` 与 `agent.session()`。是否提供 `taiyiagent.sync` 模块留待 0.2.0 评估，当前不实现。
- 实施口径：文档落在 docs/getting-started.md「在同步代码中使用」，示例 `chat_once()` 包装函数；明确「一次 `asyncio.run` 内完成创建到关闭」的资源所有权约束与「已有事件循环内不可调用」的边界。不实现 `taiyiagent.sync`。
- 状态：已完成离线实施（2026-11-29）。getting-started.md「在同步代码中使用」含 `chat_once()` 示例与两条边界说明；CHANGELOG `[Unreleased]` 登记。

#### 16.4 协议版本说明

- 短期方案：文档说明 SDK 0.1.x 对应的后端版本，后端出现不兼容变更时更新文档。`/config` 的 `protocol_version` 与 `/api/v1/version` 的 `sdk_min_version` 需后端配合，不作为 SDK 侧承诺。预估 0.5 天。
- 实施口径：docs/protocol.md 新增「协议版本与兼容性」一节。已核实后端 `/api/v1/version` 返回 `version`/`main_version`/`package`/`support`/`end`（`endpoints.py get_version`），无 `sdk_min_version`；`/api/v1/config` 无 `protocol_version`。文档给出 `agent.probes.version()` 自查方式与已知差异清单入口，声明 SDK 不做运行时版本协商。
- 状态：已完成离线实施（2026-11-29）。protocol.md「协议版本与兼容性」一节就位（含后端版本字段实况与自查方式）；CHANGELOG `[Unreleased]` 登记。真实后端版本对照属使用方联调范围。

#### 16.5 版本策略

- `docs/versioning.md`：遵循 SemVer 2.0.0；0.x 阶段 minor 版本可含破坏性变更并在 CHANGELOG 标注；1.0 后严格 SemVer；废弃 API 予以标记并至少保留一个 minor 版本。CHANGELOG 本体见 14.4。预估 0.5 天。
- 实施口径：新增 docs/versioning.md（SemVer、0.x 例外、包根 `__all__` 兼容边界、废弃流程 `DeprecationWarning` + CHANGELOG「废弃」条目 + 至少保留一个 minor、可选 extra 与核心依赖策略、升级建议链接 deployment 升级与回滚）；接入 sidebar「参考」组，docs/api.md 与 CHANGELOG 头部链接。
- 状态：已完成离线实施（2026-11-29）。docs/versioning.md 就位；sidebar「参考」组、docs/api.md 相关文档与 CHANGELOG 头部链接已接入（本轮补齐：此前文件已写但三处链接缺失）；VitePress `docs:build` 死链检查通过。

#### 16.6 OpenTelemetry（自 15.3 移入）

- 状态：已完成离线实施与本地验证（2026-11-29）；真实平台与真实 collector 下的端到端遥测行为待使用方联调确认。
- 实施记录（2026-11-29）：
  - 依赖：`otel = ["opentelemetry-api>=1.20,<2"]`；`dev` extra 追加 `opentelemetry-sdk>=1.20,<2` 与 `taiyiflow-sdk[otel,worker]`。核心包与 `taiyiagent/__init__.py` 不导入 otel；未安装 extra 时导入 `taiyiagent.otel` 抛 `ConfigurationError` 并给出安装命令（子进程 Blocker 测试验证）。
  - 模块：新增 `src/taiyiagent/otel.py`（241 行）——`setup(agent=None, *, tracer_provider=None, meter_provider=None, worker=None) -> OtelIntegration`、`OtelIntegration`（span/metric 辅助 + `_detach` 列表 + 幂等 `aclose()`）、内部 `wrap_mcp_client` 与 `current_ws_integration`。`TaiyiAgent` 未新增构造参数，包根 `__all__` 保持 147 项不变。
  - 布线：`TaiyiAgent._otel` / `_otel_ws_integration`（`aclose()` 末尾自动 `otel.aclose()`）；`AgentSession._start_stream` 建 `session.chat` span，`_finish`/`_fail`/`_stop_local` 经 `_end_otel_chat` 终结并记 `chat_duration`；`_recover` 每次尝试记 `ws_reconnect_count`；`ToolDispatcher.dispatch` 外层包裹 `tool.execute` + `tool_duration`（覆盖完整 Permission→before→takeover/插件→after 链）；`WebSocketStreamClient.stream` 的 `ws.connect` span 只覆盖建连、成功即结束（属性用客户端持有的 `self._flow_id`，`ChatRequest` 无 flow_id 字段）；`StreamableHttpMcpClient.call_tool` 与 `StdioMcpClient.call_tool` 的 `mcp.call` span 手动管理（避免与上下文管理器双重结束）；`TaskExecutor.execute` 外层包裹 `worker.task`。
  - `outbox_depth` 为 ObservableGauge，回调读 `agent.outbox.list_all()` 长度；仅 `setup(agent=...)` 注册，worker-only setup 不注册；detach 后回调返回空（OTel API 无回调移除接口，以 `agent._otel` 判空实现停止读取）。
  - 安全：span/metric 属性只含标识符与状态；异常经 `redact` 后写 `exception` 事件 + `StatusCode.ERROR`，`CancelledError` 记 `cancelled=true` 并原样传播。
  - 测试：新增 `tests/unit/test_otel.py`（765 行，18 用例）——setup 参数校验与互斥、aclose 幂等与 agent 自动解除、chat 成功/错误/interrupt 三路径、重连计数、Outbox gauge 与 detach 后停读、工具全链/失败/取消、ws.connect 成功与拒绝（断言脱敏后不含令牌）、HTTP 与 stdio MCP span 及错误、worker.task 成功与失败、worker setup 布线与解除、核心导入不依赖 otel、未安装 extra 报错。
  - 文档：新增 `docs/observability.md`（三层能力总览、JSON 日志字段表、Worker 事件表、OTel 安装与 setup 签名、五 span/四 metric 清单、OTLP/Jaeger 接入示例、七条边界）；接入 sidebar「集成与部署」组；`docs/api.md` 增 `taiyiagent.otel` 分组与相关文档链接；`docs/deployment.md` 修正「不内置 metrics 导出」过时表述；`docs/getting-started.md` 与 README 补 `otel` extra 与文档入口；CHANGELOG `[Unreleased]` 登记；`scripts/build_api_docs.py` 显式追加 `taiyiagent.otel` 使 API 参考覆盖该命名空间。
  - 已记录边界（文档同步标注）：MCP 需显式 `wrap_mcp_client`；SSE 无 `ws.connect`；Worker primary 路径不经 TaskExecutor 故无 `worker.task`；Worker 内部 `_new_agent` 不继承 otel；`DigitalWorker.aclose()` 不自动解除（需显式 `integration.aclose()`）；SDK 不创建 exporter、不设全局 provider。
  - 验证：`pytest tests/unit/test_otel.py` 18 passed；全量 `pytest` 800 passed / 47 deselected（40 integration + 7 slow）；Ruff check/format 全绿、Mypy strict 75 个源码文件通过；VitePress `docs:build` 死链检查通过。
- 可选 extra `otel`；`TaiyiAgent(otel_tracer=...)` 或 `taiyiagent.otel.setup(agent)` 集成。
- 关键 span：`session.chat`、`tool.execute`、`ws.connect`、`mcp.call`、`worker.task`；关键 metric：`chat_duration`、`tool_duration`、`ws_reconnect_count`、`outbox_depth`。核心包不引入相关依赖。
- 实施口径（2026-11-29 定案，公共 API 变化先登记后实施）：
  - extra `otel = ["opentelemetry-api>=1.20,<2"]`；`dev` extra 追加 `opentelemetry-sdk>=1.20,<2`（测试用 InMemory exporter，CI 无需改动）。核心包与 `taiyiagent/__init__.py` 不导入 otel 模块，未安装 extra 时导入 `taiyiagent.otel` 抛 `ConfigurationError` 并提示安装方式。
  - 入口 `taiyiagent.otel.setup(agent=None, *, tracer_provider=None, meter_provider=None, worker=None) -> OtelIntegration`；`TaiyiAgent` 不新增构造参数（计划两方案取 `setup()`，避免核心签名耦合可选依赖）。`OtelIntegration.aclose()` 幂等解除全部布线；`agent.aclose()` 自动调用。重复 setup 同一 agent 抛 `ConfigurationError`。
  - 内部布线（私有属性，模式同 15.3 `on_connection_lost`，不新增包根导出）：`TaiyiAgent._otel`（integration 引用，aclose 时清理）；`AgentSession._start_stream` 创建 `_otel_chat_span`（`session.chat`，含 attach/resume/retry/repeat 全部流），`_finish`/`_fail`/`_stop_local` 终结并记 `chat_duration`；`_recover` 每次重连尝试记 `ws_reconnect_count`；`ToolDispatcher._otel`（`tool.execute` span 覆盖完整 Permission→before→takeover/插件→after 链，`tool_duration` 毫秒）；`WebSocketStreamClient._otel`（`ws.connect` span 只覆盖建连，成功后立即结束）；`StreamableHttpMcpClient._otel` 与 `StdioMcpClient._otel`（`mcp.call` span 覆盖 `call_tool`，属性 `mcp.method=tools/call`、`mcp.transport`、`mcp.tool`）；`TaskExecutor._otel`（`worker.task` span 覆盖 `execute()` 全程，属性 task_id/task_kind，终态记 state）。
  - `outbox_depth` 为异步 ObservableGauge，回调读 `agent.outbox.list_all()` 长度；仅 setup(agent) 时注册，worker-only setup 不注册。
  - span/metric 属性只含标识符与状态（session_id、run_id、tool 名、task_id、state、execution_mode），不含令牌、credential headers、消息正文或工具结果正文；异常经 `record_exception` + `StatusCode.ERROR`，`CancelledError` 记 `cancelled=true` 后按取消语义原样传播。
  - `worker.task` 覆盖 DigitalWorker 的 reserved 执行路径（`TaskExecutor.execute`，含 detached 子任务）；primary 路径不经 TaskExecutor，文档标注该边界。`setup(worker=...)` 布线 `worker._executor`；worker 内部 `_new_agent` 创建的会话 agent 不自动继承 otel（文档标注）。
  - 文档：docs/observability.md（OTel 集成、span/metric 清单、Jaeger/OTLP 接入示意、边界）；测试 `tests/unit/test_otel.py`（InMemorySpanExporter/MetricReader，覆盖五类 span、四个 metric、未安装报错路径、aclose 幂等、异常与取消、核心导入不依赖 otel）。

### Phase 17 — 工具挂起（SUSPEND）与检查点终态对齐

- 状态：部分联调通过（2026-11-30，17.1–17.5 全部完成离线实施与本地验证；同日真实平台闭环已验证：网关 JWT+结果令牌外部回填 12/12 PASS、Python 登录态标准脚本 `test_tool_suspend.py` 2/2 PASSED，详见第 7.2 节 #15；2026-12-01 Phase 17.6 SDK 封装通道 `agent.external_tool_results` 真实网关 JWT 闭环复验 14/14 PASS（含 `external_base_url` 双路由补参）；同日服务账号分支（x-app-id→Dashserv）真实网关闭环复验 14/14 PASS（专用 consumer 夹具 tyfsvc/tyfsvc2，经用户确认方案 A 创建并保留））。协议权威为后端 `../taiyiflow-dev` `b4aefdb596`（工具挂起结果回填与恢复，`01722c4093` 起含五轮审查修复；设计文档 `doc/backend/design/工具挂起结果回填与恢复实施计划.md` 与 `doc/backend/api/工具挂起结果回填与外部回调.md`）。Java SDK 主体尚无 SUSPEND 实现（仅 `fc769db` 修复用户暂停检查点识别），本阶段按后端权威独立补齐（同 Phase 12 模式），Java 落地后核对语义一致性。
- 实施记录（2026-11-30）：
  - 17.1：`ToolSuspendPayload`（extra=forbid，wire 仅 result/response/deadline，deadline ISO 8601 校验）、`ToolSuspendAck`、`ToolResult.suspended(...)` 工厂与 `is_suspend`；`ToolResult.success` 改 `bool | None`（破坏性，CHANGELOG 迁移指引已登记）；reporter 挂起载荷与 ack 解析、`tool_call_success_required`/`invalid_suspend_payload`/`invalid_approval_rule` 400 类不重试；result_token 走统一脱敏链。
  - 17.2：`SessionState.SUSPENDED` 新终态；`_produce` 按 `pause_reason` 三态区分（tool_suspend→SUSPENDED、user→PAUSED 跟随 Java fc769db、network→既有恢复路径），close 不再无条件判完成；`agent_loop_waiting` 消息处理；`StreamEvent.tool_call_status`（脱敏 suspend_metadata + approval_tally 前向兼容）；`is_tool_suspend_checkpoint`/`is_agent_loop_waiting`/`checkpoint_pause_reason` 事件属性。
  - 17.3：`transport/suspended.py` `SuspendedToolCallClient`（submit_results/list_waiting/get/decide，submission_id≤64、call_id/correlation_id 二选一、limit 1–200、驳回 comment 必填≤2000）；模型 `SuspendedToolResultItem`/`SuspendedToolResultSubmitResult`/`ApprovalTally`/`WaitingToolCall`/`ToolDecisionResult`；`agent.suspended_tools` 门面；外部入口按 Q16=B 仅 docs/protocol.md 协议说明。
  - 17.4：waiting run 状态不视为执行丢失、不触发安全 start（`_validate_checkpoint` 拒绝 waiting 租约恢复、`_usable_checkpoint` 只认 ready/paused，与后端 resumable 返回集一致）；`ResumableCheckpoint` 增 `pause_reason`/`resume_stage`/`requires_user_resume`；挂起 ack 不入 Outbox；既有 test_recovery/test_resume_loop 的 waiting 样例按后端返回集语义修正为 ready。
  - 17.5：Worker `_ADOPTABLE_STATES` 纳入 SUSPENDED（resume_requested reason=tool_results_ready 推送可采纳）；docs/protocol.md「工具挂起（SUSPEND）协议」节（含外部回填 x-app-id/X-Taiyi-Result-Token 说明）、docs/plugins.md「挂起工具（SUSPEND）」用法与示例（环境变量读取 result_token、不打印）；CHANGELOG 登记；联调脚本 `tests/integration/test_tool_suspend.py`（2 用例）与第 7.2 节 #15 行。
  - 验证：新增契约/单测 39 个（test_suspend_protocol 13 + test_suspended_client 15 + test_suspend_session 11）全通过；全量 `pytest -m 'not integration and not slow'` 931 passed / 47 deselected；Ruff check/format 全绿；Mypy strict 76 源码文件通过；integration 收集 42 项（含新增 2 项）默认跳过不触网。
- 范围决策（2026-11-29 用户确认）：Q14=A 全量对齐（17.1–17.5）；Q15=A Java `fc769db` 用户暂停检查点识别同源缺口并入 17.2；Q16=B 外部系统回填入口（`/external/agent-loop/tool-results`，x-app-id / X-Taiyi-Result-Token）不封装 SDK 客户端方法，仅在文档给出协议说明。**2026-12-01 用户改案 Q16=A**：Java 侧已落地 `ExternalToolResultClient` + `Builder.externalCredential`，Python 跟进封装，新增批次 17.6。
  - 17.6（2026-12-01，Q16=A 改案）：`transport/suspended.py` 新增 `ExternalToolResultClient`（`submit_with_result_token` / `submit_as_service_account`，`POST /api/v1/external/agent-loop/tool-results`；`submission_id` 必填≤64 不自动生成——外部重试必须复用同一 id，对齐 Java SubmitRequest；结果令牌只走每请求 `X-Taiyi-Result-Token` 头，一次性传入，不进凭证供应器/日志/异常/workspace）；`TaiyiAgent` 增 `external_credential` 供应器参数（缺省回退 agent 自身凭证；无有效凭证快速失败 `ConfigurationError`，匿名请求会被网关 jwtauth 401 拦截）与 `agent.external_tool_results` 门面（独立 RestClient，不共享 agent 的 on_unauthorized SSO 换牌链——外部凭证刷新归供应器自身）；`agent.aclose()` 关闭该独立客户端；包根与 transport 导出。模型复用 `SuspendedToolResultItem` / `SuspendedToolResultSubmitResult`（对齐 Java 决策 D3：独立客户端共享 Submit 模型）。文档：docs/protocol.md 外部入口节改为 SDK 封装说明（保留网关 JWT 路由协议事实）、docs/plugins.md 引用更新；CHANGELOG 登记。验证：respx 单测（令牌头/服务账号/无凭证快速失败/校验/401 result_token_invalid/409 结构化 code/供应器每次取新值/凭证与令牌不进异常文本）+ 全量门禁。真实网关 JWT 闭环此前已用临时 harness 12/12 PASS（第 7.2 节 #15），SDK 封装后的真实联调待使用方复验。**实施完成（2026-12-01）**：新增 `tests/unit/test_external_tool_results.py` 10 用例全过；全量 `pytest -m 'not integration and not slow'` 957 passed / 49 deselected；Ruff check 全绿、format 项目源码全绿（仅 docs/node_modules 第三方与 .snz1dp 临时探针脚本不在治理范围）；Mypy strict 76 源码文件通过。**同日真实网关 JWT 闭环复验通过（14/14 PASS，第 7.2 节 #15）**：复验发现门面固定用 agent base_url 无法表达「agent 走 composer SSO 路由 + 外部回填走后台 JWT 路由」的双路由组合，补 `TaiyiAgent.external_base_url` 参数（缺省沿用 base_url，向后兼容）与 1 个单测（11 用例全过），docs/protocol.md 示例同步改为双路由写法。状态：离线实施、本地验证与真实网关 JWT 闭环复验完成；服务账号分支（x-app-id→Dashserv）真实网关闭环复验完成（2026-12-01，14/14 PASS，第 7.2 节 #15）。

  - 17.7（2026-12-01 登记，Java `bc2baa8`/`568225e`/`c396989` 对齐复刻，TS-D/TS-7 真实验收跟进）：Java 侧 SUSPEND 主体已落地并完成真实平台验收，本批次按行为移植三块缺口——① 网关双通道地址推导（Java `c396989` ServiceEndpoints）：`transport/service_endpoints.py` `resolve_service_base_url`（尾段 `/taiyi/composer` → `/taiyi/backend`，显式优先、非网关复用、去尾斜杠），`TaiyiAgent` 增 `service_base_url` 参数与 `agent.service_base_url` 属性，`external_tool_results` 基址优先级 `external_base_url` > `service_base_url`（含推导）> `base_url`（既有显式 `external_base_url` 用法不变，向后兼容）；`WorkerConfig.service_base_url`（yml `service-base-url`）、`DigitalWorker(service_base_url=...)` 与 CLI 透传至 `_new_agent`。② Worker 挂起任务闭环（Java `bc2baa8` TS-D）：`RunContext` 增 `waiting_call_ids`/`uncertain_call_ids` 观察集（`tool_call_status` waiting/uncertain 增删、`agent_loop_waiting` 整体替换，仅观察不回填恢复请求）；`AgentSession.attach_waiting(run_id)` 被动收养（仅 IDLE 且无 run 身份，置 SUSPENDED，无流无重放，cancel 仍达服务端）；`interrupt()` 对冻结态（PAUSED/SUSPENDED）为 no-op（对齐 Java interruptLocally frozen 短路，保持服务端冻结）；`AgentSessionTaskHandler` 执行循环 SUSPENDED 与 PAUSED 同走等待唤醒（任务保持 RUNNING 不回报终态，冻结期零平台进度），`WorkerHook.on_task_waiting(task_id, waiting_call_ids)` 本地单次通知（防重、观察者异常隔离）；`resume_agent_loop` 对 SUSPENDED 会话不再回 already_running（平台 resume 通知即唤醒源，走 checkpoint 恢复）；冻结任务 cancel 发起远端取消；重启对账 `adopt_waiting_task`（running 的 agent-session 任务快照只读探查 `tool-calls/waiting`，命中被动收养，零重放零回报，探查失败 fail-closed 留待下轮）。③ stop() 本地脱离与收养终态回报（Java `568225e` TS-7 缺陷修复）：`TaskControl.detach()`（默认回退 cancel）+ `TaskDetachedError` + `TaskExecutor.detach_all()`（drain 前本地脱离，REPORT_UNKNOWN 不回报终态，平台任务保持 RUNNING）；`DigitalWorker.aclose()` 改先 detach 再 drain（冻结任务不自行结束，等 drain 会死锁；用户取消仍走 task.cancel 通道）；`TaskExecutor.complete_adopted(task, result, error)`（幂等、绝不重执行）+ 收养会话终态观察（平台 resume 驱动到 DONE/ERROR 后单次回报，WAITING 再冻结继续观察，DISCONNECTED 等传输态留待恢复轮次）+ `on_task_finish` 通知。测试按 Java 对照场景移植（冻结保持 RUNNING、stale resume、Hook 单次零进度、观察者异常隔离、重启对账零重放、非 waiting 不触碰、detach 不报终态、收养单次 success、地址推导 8 场景）；文档 docs/protocol.md（双通道推导）、docs/digital-worker.md（service-base-url、on_task_waiting、stop 语义）、CHANGELOG（2026-12-01 文档收尾补齐：docs/digital-worker.md 运行模型三条与最小 worker.yml 注释、docs/deployment.md Hook 清单、docs/protocol.md 基址优先级、deploy/worker.yml 注释示例、CHANGELOG 17.7 三条新增均已落地）。**实施口径**：Python `SUSPENDED` 即 Java `WAITING`（既有 17.2 命名，不改名）；`attach_waiting` 不采纳过期快照 call_ids（Java 同源注释：防误触发漏事件冻结兜底）；`detach_all` 后 runner.cancel() 的 CancelledError 按既有取消链传播，不产生终态回报。
- 17.7 状态：离线完成、待联调（2026-12-01）。离线实施与本地验证完成：新增 `tests/unit/test_worker_suspend_adopt.py` 12 用例（冻结保持 RUNNING、stale resume、Hook 单次零进度、观察者异常隔离、重启对账零重放、非 waiting 不触碰、detach 不报终态、收养单次 success、地址推导等对照场景）；全量 `pytest -m 'not integration and not slow'` 970 passed / 49 deselected，Ruff check + format 全绿，Mypy strict 77 源码文件通过。实施中修复 `AgentSessionTaskHandler._SessionControl.wait_resume()` 死锁（resume 事件触发后等待旧流消费完，而旧流在等 resume 返回；改为事件触发即返回、由 run loop 驱动 `session.resume()`，平台 resume 先行时等待新流消费完再落终态检查）。真实平台挂起-回填-恢复闭环（含 Worker 冻结/收养/detach 路径）待使用方按第 7.2 节 #15 联调，联调通过前不宣称验收完成。
  - 17.8（2026-12-01 登记并实施，Java `bc4ab4d`/`d6aa402` 对齐复刻，R5 AI-2 验收跟进）：Java 侧 17.7 对齐基线（`c396989`）后新增两笔代码修复，本批次按行为移植——① NotificationClient 路径纠正（Java `bc4ab4d`）：`transport/capabilities.py` `NotificationClient._BASE` 由 `/api/v1/agents/client/notifications` 改为 `/api/v1/client/notifications`（后端权威 `api/v1/client_notification.py` 前缀 `/client/notifications`，桌面端 `notification-sync.js` 同源；旧路径后端不存在，重启未读拉取与 REST 已读此前必然 404）；`tests/unit/test_notifications.py` 路由同步。② attach 冻结快照不误判 DONE（Java `d6aa402` D-AI2-SNAPSHOT）：`StreamEvent` 增 `is_run_snapshot`/`run_status`/`snapshot_checkpoint`（后端 `services/agent_loop/events.py` `_run_snapshot` attach 权威态：`run_status` + 最新 checkpoint）；`RunContext` 增 `snapshot_run_status`/`snapshot_checkpoint_resumable`/`snapshot_consumed` 与 `is_snapshot_resumable`/`consume_snapshot()`（ready 判定：run_status=ready 且 checkpoint status=ready、requires_user_resume 非真、waiting/uncertain 数组均空；吸收快照 checkpoint id/version；`begin()` 重置）；`session._produce` server close 分支在挂起观察之后增快照兜底——快照可恢复时走 `_disconnected("attach-snapshot-resumable")`（MANUAL 落 DISCONNECTED 可继续 attach→resume，AUTO 直接检查点恢复），`_start_stream` 仅 `execution_mode=="resume"` 消费快照（Java restart 模式在 Python 对应 start 模板路径，`begin()` 已重置，语义等价）。**实施口径**：Java `isEmptyArray` 对 null/非数组/空数组均判空放行，Python `_is_empty_array` 同语义（畸形非数组值不阻断冻结快照兜底，对照 Java diff 核对后修正并补 1 用例）；Java RunContextTest +7 / AgentSessionRecoveryTest +3 按行为移植为 `test_protocol_robustness.py` +8（ready 可恢复/running 不可恢复/waiting 不可恢复/用户暂停不可恢复/无 checkpoint 不可恢复/非数组 call_ids 放行/consume 消费/begin 重置）与 `test_recovery.py` +3（attach ready 快照落 DISCONNECTED、running 快照仍 DONE、resume 消费快照后 DONE）。文档：docs/protocol.md「attach 快照恢复语义（run_snapshot）」节、docs/execution-control.md「attach 到冻结快照不误判完成」、docs/collaboration.md 通知路径纠正、CHANGELOG 修复两条。
- 17.8 状态：离线完成、待联调（2026-12-01）。全量 `pytest -m 'not integration and not slow'` 981 passed / 49 deselected（+11 对照用例），Ruff check + format 全绿（156 文件），Mypy strict 77 源码文件通过。真实平台 attach→resume 冻结快照闭环（Java R5 AI-2 场景 13/13）待使用方联调；通知 REST 兜底真实路径验证随 Worker 重启对账联调一并执行。
  - 17.8 补丁（2026-12-01，快照兜底死循环修复）：本地 AUTO 恢复复现发现两处叠加缺陷——① `session._produce` server close 的快照兜底分支未限定 `execution_mode=="attach"`，resume 流权威 `run_finished=true` close 被陈旧快照标志误判为「仅订阅结束」，反复 `_disconnected→resume` 死循环（服务端 checkpoint 列表未及时消费时必现）；② `RunContext.update` 收到新 run_snapshot 时未重置 `snapshot_consumed`，早前 resume 消费过的标志会让后续 attach 的冻结 ready 快照误判不可恢复而错 settle DONE。修复：兜底分支加 attach 模式守卫（resume 流 close 一律权威终态，不依赖对端消费 checkpoint）；新快照到达即重置 consumed（新观察取代旧观察）。回归用例 +3：`test_recovery.py::test_auto_attach_to_ready_snapshot_resumes_checkpoint`（AUTO attach 冻结快照恰一次 resume 后 DONE）、`test_auto_resume_close_is_done_even_if_checkpoint_still_listed`（checkpoint 仍列出时 resume close 权威 DONE）、`test_protocol_robustness.py::test_fresh_snapshot_supersedes_consumed_one`。全量 984 passed / 49 deselected，Ruff/Mypy 全绿。Java 侧同源缺陷核对结论（2026-12-01，对照 `0a75f3a` HEAD 逐行核查）：**缺陷① Java 不存在**——`startExecution` 在 resume/restart 模式入口即 `runContext.consumeSnapshot()`（AgentSessionImpl L603-605），resume 流权威 close 时 `isSnapshotResumable()` 已为 false，不会误入快照兜底；Python 的 attach 模式守卫与之语义等价。**缺陷② Java 存在**——`RunContext.update(StreamEvent)` 的 `isRunSnapshot()` 分支（L124-141）更新 snapshotRunStatus/snapshotCheckpointResumable 但不重置 `snapshotConsumed`；`update(ResumableCheckpoint)`（L236）与 `adoptExecution` 也不触碰快照字段。触发链：resume 消费快照（consumed=true）→ 流异常断连 → AUTO recover 探测 run 仍 active → attach（不 begin、不重置）→ 服务端冻结 ready 快照到达但 consumed 仍 true → `isSnapshotResumable()`=false → close `run_finished=true` 误判 DONE。与 Python 修复前完全同源。**提案已提交**（2026-12-01，用户确认仅提案不改 Java 代码）：Java 仓 `6f72f70`，`proposal-taiyiflowJavaSdk-ai2-snapshot-consumed-reset.prompt.md`（编号 D-AI2-CONSUMED，建议最小修复=快照分支重置 consumed，决策点 D1 推荐 A）。**双侧实施完成（2026-12-02 核对定案）**：Java 已按 D1=A 于 `1db654b` 实施最小修复（`RunContext.update(StreamEvent)` 快照分支入口 `snapshotConsumed=false`，864 项回归通过，提案文档 `a3c8cd3` 标注双侧完成）；与 Python 17.8 补丁语义一致——Python 额外的 attach 模式守卫系 `_produce`/`begin()` 时序需要，提案已认可为等价实现，Python 代码无需改动。
  - 17.9（2026-12-01 登记，Java `0a75f3a` 对齐复刻，R5 AI-4 取消契约验收跟进 D-AI4-CANCEL）：后端 REST PATCH 的 status 枚举不含 cancelled（`ClientCollaborationTaskUpdate` 仅 acknowledged/running/success/failed/offline，PATCH cancelled 必 422），取消终态确认的权威通道是协同 WS `task.status(status=cancelled)`（后端 `_resolve_feedback_status` 允许 cancelled 并幂等落库）。Python 同源缺口：`PlatformTaskReporter.cancelled` 现走 REST PATCH，真实平台必 422 后进入 REPORT_UNKNOWN 无限重试。本批次按行为移植——① `CollaborationPlugin.send_task_status` 增可选 `status_payload` 参数；socket 缺失时抛 `TransportError`（与 `_send_envelope` 实际投递条件一致，以 socket 存在性为准，不依赖 connected 握手标志），不再静默返回 False 让终态确认被丢弃；② `PlatformTaskReporter` 增 `CancelledStatusSender` SPI（`set_cancelled_status_sender`），非 schedule 任务 cancelled 回报改为：REST 只读快照幂等短路（已 cancelled 且 cancel_request_id 一致不重发）→ `require_mutable` → 发送器发 WS `task.status(cancelled, status_payload={cancel_request_id})`；发送器未接线或 WS 不可用抛异常 → TaskExecutor 记 REPORT_UNKNOWN，`connection.ready` 后 `flush_unknown_reports` 补传；`_report_task` 移除 cancelled 分支；schedule 任务仍走 ScheduleClient REST report（后端 schedule report 接受 cancelled，不变）；③ `DigitalWorker` 构造期为默认 `PlatformTaskReporter` 接线发送器（闭包引用 `self._collaboration`，start() 前为 None 时抛异常进入补偿路径，与 Java 构造期接线语义一致）。**实施口径**：Java `IllegalStateException` 在 Python 对应 `TransportError`（传输不可送达语义）；`CollaborationTaskClient.cancelled()` REST 方法保留（Java 侧同样保留，仅 reporter 不再调用），文档标注后端 422 边界。测试按 Java `PlatformTaskReporterTest` 对照移植（WS 通道送达与幂等短路、无发送器抛错、发送器失败传播、schedule 路由不变）+ 插件 status_payload/不可送达抛错用例；既有 `test_reporter_failure_and_cancelled_payloads` 等 REST cancelled 用例按新通道改写。文档：docs/execution-control.md 执行方确认通道、docs/collaboration.md、docs/protocol.md 已知后端差异、CHANGELOG 修复条目。真实平台取消契约闭环（Java R5 AI-4 场景 7/7 + 重复取消幂等 + pending cancelled_before_dispatch）待使用方联调。
  - 17.10（2026-12-01 登记并实施，Java `ee3571a` 对齐跟进）：Java 仓在 17.9 基线（`0a75f3a`）后新增 `ee3571a`（R5 批次 4–5），逐项核对 Python 差距——① **D-AK3-RECONCILE 同源缺口，Python 已跟随修复**：`worker/subtasks.py` `_task_list` 原只读 `items`/`tasks`，后端 `ClientCollaborationTaskPage` 分页字段是 `data`（`api/v1/schemas.py` L4929-4934），创建响应丢失后的对账在真实平台恒失败（任务已创建却报 unknown 不收养）；修复为 `data` 优先、items/tasks 保留为旧格式回退，对照 Java `reconcilesLostCreateResponseWithBackendDataPage` 移植 `test_subtask_reconciles_lost_create_response_with_backend_data_page`。② H1/M2 安全对齐：Python 已于 14.3 先行实施（READONLY 白名单 + find/gfind -exec/-execdir/-ok/-okdir/-delete + git -c/--config-env 注入键含 filter.*.clean|smudge|process），与 Java `ee3571a` 落地语义一致，无需改动。③ BrowserRuntime.scroll int[]→List 为 Java Playwright 驱动序列化特有问题，Python 走 CDP JSON 数组无此缺口。④ 其余为 Java 验收报告与文档同步，无代码面。
- 17.10 状态：离线完成（2026-12-01）。全量 994 passed / 49 deselected（+1 对照用例），Ruff/Mypy 全绿。D-AK3-RECONCILE 对账修复的真实平台闭环归入 7.2 #9（detached 子任务对账）待联调。
- 17.9 状态：离线完成、待联调（2026-12-01）。全量 `pytest -m 'not integration and not slow'` 993 passed / 49 deselected（+9 对照用例：reporter WS 通道送达与幂等短路、无发送器抛错、发送器失败传播与终态短路、终态冲突、插件 status_payload/不可送达抛错、Worker 构造期接线、`_matches_terminal` cancelled 顶层 cancel_request_id 优先/空值回退嵌套 payload 两例；既有 `test_reporter_failure_and_cancelled_payloads` 拆分为 failure 脱敏 + cancelled WS 通道用例），Ruff check + format 全绿（156 文件），Mypy strict 77 源码文件通过。`CancelledStatusSender` 从 `taiyiagent.worker` 导出。**实施口径补充**（对照 Java `matchesTerminal` 逐行核对后修正）：cancelled 幂等短路的 cancel_request_id 判定为顶层字段优先、顶层缺失/空串时才回退 `status_payload.cancel_request_id`（后端 cancelled_before_dispatch 快照顶层可能为空）；原实现 `dict.get(key, default)` 在顶层键存在但为空串时不回退，与 Java `isEmpty` 语义不一致，已修正并补 2 用例。真实平台取消契约闭环（Java R5 AI-4 场景 7/7 + 重复取消幂等 + pending cancelled_before_dispatch）待使用方联调，联调通过前不宣称验收完成。
  - 17.11（2026-12-03 登记并实施，联调 #4 执行控制发现的会话死锁与终态缺口修复）：真实平台执行控制联调暴露三类叠加缺陷，本批次离线修复——① **本地 pause 受理后的终态化缺口**（Java `finalizeUserPause`/`handleStreamClose` PAUSING 分支同源）：`pause()` 返回 `pause_requested` 后会话停在 PAUSING，服务端 `agent_loop_checkpoint_created`（pause_reason=user）到达或流 close 到达时 Python 均未终态化 PAUSED，被误读 DONE 或悬挂；修复为 `_produce` 检查点分支与 server close 分支各补 PAUSING 终态化（close 分支覆盖跨实例 checkpoint 事件丢失场景）。② **单事件循环死锁**：工具分派原在生产者循环内 `await`，工具等待审批时生产者无法继续读流；消费者在 `on_event` 回调里调用 `pause()`/`cancel()` 时控制调用又在等生产者观察服务端检查点/close，互相等待永久挂起。修复为工具分派并发化（`asyncio.create_task` + `_tool_tasks` 集合 + `_run_tool_dispatch` 包装：异常走 `_fail` 终态、CancelledError 传播、finally 归还 watchdog 配额），生产者不再被审批等待阻塞；`_stop_local`/`_finish`（非冻结态）/`_fail`/`_start_stream` 统一取消在飞分派任务不留孤儿；server close 与 EOF 路径先 `gather` 在飞分派完成 REST 回报再终态化/恢复（保住「工具结果必须回报」契约与 `_automatic_recovery_safe` 判定）。③ **并发化引入的三处时序回归**（全量门禁定位后修复）：工具观察（`_tool_execution_observed`/TOOL_CALLING）改为分派前同步标记（`agent._observe_tool_call`），防止「工具事件+立即 EOF」时分派任务未运行导致 AUTO 误判可安全 restart；审批注册竞态——消费者读到工具事件立即 `approve(call_id)` 时并发分派尚未注册审批，生产者在入队工具事件前有界让步（`ApprovalBroker.has_pending`）确保审批先注册；`StreamIdleWatchdog._reschedule` 对已结束的 `asyncio.Timeout` 容错（分派晚于流终态完成时不再抛 `Cannot change state of finished Timeout`）。`close_nowait` 语义修正：终止标记追加在已排队事件之后而非清空队列（pause/cancel/interrupt 不吞掉消费者未读的检查点事件），队列饱和且无心跳可丢时替换最旧事件保证 close 必达；事件入队保持既有阻塞背压语义（慢消费者不丢消息，`test_long_running` 5000 消息契约不变）。回归用例 +2：`test_suspend_session.py::test_local_pause_requested_checkpoint_finalizes_paused`、`test_local_pause_requested_close_without_checkpoint_finalizes_paused`；既有 `test_tools.py::test_tool_event_is_visible_before_approval_completes`、`test_recovery.py::test_observed_tool_call_prevents_automatic_restart`、`test_session.py::test_backpressure_drops_heartbeats_but_preserves_events` 在新并发语义下全部保持通过。
- 17.11 状态：离线完成并真实平台复验通过（2026-12-03）。全量 `pytest -m 'not integration and not slow'` 1168 passed / 49 deselected（+2 对照用例），Ruff check + format 全绿，Mypy strict 77 源码文件通过。真实平台执行控制闭环（消费者回调内 pause/cancel、pause_requested→PAUSED 终态）已按 7.2 #4 复验通过：标准脚本 3/3 PASSED + 定向 harness 2/2 PASS（回调内 pause→PAUSED→resume 同 run 至 done；回调内 cancel→CANCELLED），详见 7.2 #4 行。Java 侧 `finalizeUserPause`/`handleStreamClose` 已含 PAUSING 分支（fc769db 链），②③ 为 Python asyncio 单循环特有缺口，Java 多线程模型无同源问题，无需提案。

#### 17.1 挂起生产者：协议模型与回报链

- `ToolSuspendPayload` 模型（wire 字段 `result`/`response`/`deadline`，`result` 内 `correlation_id`≤128 缺省 uuid、`result_token`、`approvers`≤64、`approval` 规则 any/all/quorum、`notify`）；出站校验对齐后端 extra=forbid 与 1MB 上限；`result_token` 只出现在回报载荷，不落日志/事件/Outbox 明文（沿用脱敏链）。
- `ToolResult` 增加挂起构造（`ToolResult.suspend(...)` 或等价工厂，success 可省略）；reporter 载荷携带 `suspend`；ack 解析 `suspend:{correlation_id,deadline,notify,todo_url?}`；新错误码 `tool_call_success_required`/`invalid_suspend_payload`/`invalid_approval_rule` 进结构化错误层与死信分类（400 不重试）。
- 非流式请求 SUSPEND 后端一律降级 error：SDK 文档标注该边界，不做本地降级。
- 验证：fixture 对照后端 schema 逐字段；重复挂起幂等 ack；敏感字段脱敏测试。

#### 17.2 会话状态机：检查点终态三态区分（含 Java fc769db 同源修复）

- `session._produce` 现状只按 close 判 DONE，不识别 `agent_loop_checkpoint_created`（Java `fc769db` 已修的同源缺口）。本批按 `pause_reason` 三态区分：`tool_suspend` → 新挂起态（SUSPENDED，含 checkpoint_id/correlation 元数据）；`user` → PAUSED（跟随 Java fc769db 语义）；`network` → 既有恢复路径。close 事件不再无条件判完成。
- 处理 `agent_loop_waiting` 消息（resume 后结果未齐再次挂起等待）；`tool_call_status` 事件携带的脱敏 `suspend_metadata` 与 `approval_tally` 进事件模型（前向兼容）。
- `requires_user_resume=false` 的 waiting 检查点不进入用户可见「可恢复」语义；SDK 不对其发起 checkpoint resume。
- 验证：假 WS 服务回放 checkpoint_created + close 序列，断言三态与事件流终止语义；对照 Java fc769db 测试场景移植。

#### 17.3 回填 / 查询 / 投票 REST 客户端

- `POST /run/sessions/{sid}/tool-results`（登录态回填，success/error 终态、幂等）；`GET /run/tool-calls/waiting`（limit≤200 分页）；`GET /run/tool-calls/{run_id}/{call_id}`（含 suspend_metadata 与 tally）；`POST /run/tool-calls/{run_id}/{call_id}/decisions`（approve/reject，驳回 comment 必填≤2000，同人同决定幂等、改投 409）。
- 模型：`WaitingToolCall`、`ToolCallDetail`、`ApprovalTally`、`ToolDecisionResult`；错误码层对齐（404/409/400 结构化 code）。
- 外部入口原按 Q16=B 仅文档说明（docs/protocol.md 增补）；2026-12-01 改案 Q16=A 后由 17.6 封装 `ExternalToolResultClient`。
- 验证：respx 对照后端路由/schema；幂等与 409 分支；comment 校验。

#### 17.4 恢复对账对齐

- reconciler 识别 `waiting` run 状态：不视为执行丢失、不触发安全 start；`tool_results_ready` 的 `resume_requested`（既有协同通道）驱动 attach。
- checkpoint adapter：`/run/checkpoints/resumable` 只回 paused/ready（waiting 不在返回集），SDK 侧不得对 waiting 检查点发起租约恢复；`pause_reason`/`resume_stage`/`requires_user_resume` 字段进 checkpoint 模型。
- Outbox 边界：挂起 ack 属瞬态确认，不入 Outbox 重放；deadline 到期由后端 worker 按失败回填，SDK 不做本地超时重报。
- 验证：对账状态机测试补 waiting 分支；损坏/未知状态 fail-closed 回归。

#### 17.5 Worker / 协同收尾与文档

- Worker 侧复用既有 `resume_requested`（reason=tool_results_ready）与 `notification.deliver`（category=tool_approval / tool_approval_resolved）通道，核对默认任务路由在挂起恢复下的串行语义；不新增主备/选举抽象。
- 文档：docs/protocol.md 挂起协议节（含外部回填协议说明）、docs/tools.md 挂起工具用法、示例（环境变量配置、不打印 result_token）；CHANGELOG 登记；联调脚本与记录表增挂起场景（标记待联调）。
- 验证：受影响测试 + 全量门禁（pytest / ruff / mypy）；真实平台挂起-回填-恢复闭环属使用方联调范围。

### Phase 18 — Electron 工具契约差距补齐（2026-12-02 定案实施）

- 状态：**18.1–18.4 已于 2026-12-02 完成离线实施与本地验证**（全量 `pytest -m 'not integration and not slow'` 1037 passed、Ruff check+format 全绿、Mypy strict 77 文件无问题）。Q17–Q21 已于 2026-12-02 按推荐定案（A/B/A/B/B，见第 13 节）：纳入 18.1–18.4，18.5/18.6 不纳入（口径已登记 docs/mcp.md「与桌面端的范围边界」节）。依据：2026-12-02 对 Electron `src-electron/agent-runtime` 全部工具注册面（`register-all.js` + `src/utils/mcp-builtin-tools.js`）与 Python 插件/工具实现的离线读码核对。
- 核对总结论：工具注册面主干已对齐——File/Search、媒体理解 4 件套、SKILL 5 件套、浏览器 18 个工具名、schedule 6 件套、session_context、todo_write、ask_user（含 images/qrcode）、run_subtask、H1/M2 安全守卫（三端闭环）均有对应实现。差距集中在**工具参数契约深度**，而非功能面缺失。
- 明确排除（不构成缺口，不纳入本阶段）：
  - 桌面定位性排除：`taiyiflow-computer__*` 桌面控制 11 工具、terminal_capture/terminal_read、get_sso_token（Python 有 worker/auth.py 自有凭证链）、白板工具、内置浏览器 UI/录制器、element-ref 用户选区桥、notebook-runner（16.2 只交付示例）、tunnel 隧道、cli-tools 内置运行时解析、release.push（收而不报已文档化）。
  - 已定案刻意偏差：11.3/11.4/11.5 各偏差记录与 SECURITY.md 边界声明（H3 六类绕过加固、CONFIRM 无 confirm 桶、search_files 不解析 .gitignore 与 glob 转义、set_browser_type Chromium-only、浏览器 path 拒绝与别名映射、租约冲突退避、扫描补报链路不适用等），维持不变。

#### 18.1 read_file 读取能力（P1，✅ 2026-12-02 完成）

- 原状：整文件 UTF-8 读取（1MB 上限），非 UTF-8 直接解码失败，无按行读取、无编码探测、无二进制友好返回。中文环境 GBK 文件实际不可读，影响最大。
- 已实施（对齐 Electron file-tools 契约）：`start_line`/`end_line` 按行读取、`max_bytes` 上限（与构造层取小）、GBK/Big5/UTF-16/32（含 BOM）自动编码转换（`encoding` 标记）、二进制识别（首 512 字节 NUL 且无文本 BOM → `binary: true` 空 content 不报错）、`total_lines`/`total_bytes` 元数据、UTF-8 字符边界安全截断（`truncated: true`）。workspace 限制与符号链接守卫不变。实现：`plugins/files.py`（`_decode_text`/`_looks_binary`/`_safe_truncate`）。
- 验证：`tests/unit/test_file_read_contract.py` 22 passed——编码矩阵（UTF-8/GBK/Big5/UTF-16 含 BOM）、二进制文件、行窗口边界与越界、UTF-8 安全截断（不切半个多字节字符）、路径穿越与符号链接回归。

#### 18.2 shell_exec 参数面（P1，✅ 2026-12-02 完成；Q18=B 不引入 rawCommand）

- 原状：仅 `command` 字符串经 `shlex.split`，无结构化 args、无显式 env、无 stdin、无按调用 timeout；`workingDirectory` 参数名为 `cwd` 无别名。
- 已实施：`command + args` 结构化数组（args 提供时 command 须为单个可执行名，argv 字面量不经 shell 再解析）；显式 `env`（与进程环境合并，敏感 env 脱敏链不变）；`stdin`/`stdinPrompt`（互斥；stdinPrompt 经既有 `UserInteractionHandler` SPI 收集，未配置时安全失败，不新建交互通道）；按调用 `timeout`（正数上限 6000s）/`taskName`/`expectJson`；`workingDirectory`/`working_directory`/`cwd` 三拼写等价（前者优先）。实现：`plugins/shell.py`（`_resolve_argv`/`_merge_env`/`_resolve_stdin`/`_call_timeout`）。
- **gate 接线（14.3 提醒项闭环）**：`security/gate.py` 新增 `analyze_command_arguments`，结构化 `command+args` 优先走 `analyze(structured_command=..., structured_args=...)`，argv 字面量不再被当 shell 文本重新分词；字符串形式回退既有 `extract_command` 文本分析。
- **guardLoaderEnv 重新评估结论（14.3 提醒项闭环）**：18.2 引入显式 env 后重新评估——`_merge_env` 仅做类型/NUL/`=` 校验，LD_PRELOAD/NODE_OPTIONS/PYTHONPATH 类加载器变量可绕过命令文本分析在白名单命令之外加载任意代码，注入面成立，**已移植** Electron `guardLoaderEnv`：`security/command_guard.py` 新增 `guard_loader_env`（键清单与 Electron 一致：bash_env/env/node_options/node_path/perl5opt/rubyopt/git_config_parameters + git_config_/git_ssh/ld_/dyld_/python/perl5 前缀，大小写不敏感），`gate.py` AUTO 档在命令守卫之后对显式 `env` 追加该检查（含 opaque 分支），DENY 提示切换确认模式；CONFIRM 档保持 ASK 不受影响。验证：`tests/unit/test_loader_env_guard.py` 6 passed（键矩阵、AUTO DENY、良性 env 放行、CONFIRM ASK、opaque 命令叠加）。
- rawCommand：按 Q18=B 不引入（「不使用 shell=True」安全底线），docs/plugins.md 已标注与 Electron 的刻意差异。
- task_delete/task_cleanup 语义分离（Q19=A）已实施：`task_delete` 必须携带 `process_handle`/`handle`，仅删单个已结束任务，运行中拒绝；`task_cleanup`（别名 `process_cleanup`）批量清理语义不变。
- 验证：`tests/unit/test_shell_contract.py` 等 shell/进程相关 200 passed——args 元字符字面量不经 shell、env 注入与脱敏、stdin 送达、按调用 timeout 取消链、后台句柄语义与既有进程管理回归。

#### 18.3 SKILL 工具标识面（P1，✅ 2026-12-02 完成）

- 原状：`skill_fetch` 仅 `name`（+`file`），`skill_create` 仅 `slug/content/scope`，`upload/delete` 仅 `name`；模型按 Electron 习惯传 `slug`/`skill_dir` 会失败。
- 已实施：`skill_fetch/upload/delete` 支持 `skill_dir > slug > name` 三级优先级（`_identifier`，均大小写不敏感，经既有 `SkillDefinition.matches`）；`skill_create` 增 `overwrite`（默认 false 报错，true 原子替换）与友好名称自动 slug 推导（`_create_slug`/`_slugify`：显式 skill_dir/slug 严格校验，友好名 NFKC 归一化推导，纯中文名回退稳定 `skill-<sha256 前 12 位>` 目录）；frontmatter `name` 不再要求等于目录名——`SkillDefinition.slug` 缺省改为 `relative_dir or name`（本地技能以目录名为标识），`manager.create` 移除 name==slug 校验。`skill_upload` 增 `display_name`/`summary`/`version` 可选透传（后端 `agent_skill.py` multipart 契约原生支持，`SkillClient.upload_archive` 同步扩展）。`display_name` 作为 create 参数不单独接受（frontmatter name 即展示名，创建结果返回 `display_name`），与 Electron 语义等效。
- 验证：`tests/unit/test_skill_identifier_contract.py` 8 passed + 既有 skills/lifecycle 67 passed + skill/worker/subtask/hooks/permission 相关回归 367 passed——三级优先级矩阵、覆盖控制、中文名目录推导、legacy slug/name 用法回归、upload 元数据透传与只读来源拒绝。

#### 18.4 write_file mode 与 file_edit 冲突诊断（P2，✅ 2026-12-02 完成）

- write_file 已实施：`mode: create/overwrite/append`（create 已存在报错、append 追加且总大小仍受限、默认 overwrite 兼容不变；原子写与 workspace 守卫语义保持）。
- file_edit 已实施：三类冲突（STALE_CONTENT/MATCH_NOT_FOUND/AMBIGUOUS_MATCH）结果携带 `prefetched_read`（当前全文 + encoding/total_lines/total_bytes/sha256）、`nearest_excerpt`（old_string 首行最近命中 ±2 行带行号摘录，无命中回退首个非空行锚点）、`retry_hint.recommended_args`（path/old_string/new_string/最新 expected_sha256_before；AMBIGUOUS_MATCH 附 replace_all=true）。二进制文件不附 prefetch（保守回退既有冲突结构）。
- 验证：`tests/unit/test_file_write_edit_contract.py` 7 passed——三 mode 行为、append 尺寸限制、STALE_CONTENT 推荐参数直接重试成功、MATCH_NOT_FOUND 摘录行号、AMBIGUOUS_MATCH replace_all 重试、CRLF 自适应与 prefetch 原文保真回归。

#### 18.5 MCP 传输与管理面（Q20=B 定案不纳入，✅ 口径已登记 docs/mcp.md）

- legacy SSE 型 MCP：Electron `server_type` 支持 streamable_http/sse/stdio 三种；Python 仅 Streamable HTTP + stdio（计划范围即两类）。推荐 B 不补（生态已迁 Streamable HTTP），docs/mcp.md 登记边界；使用方有存量 SSE 服务时再立项。
- MCP 管理工具 7 件套（mcp_list_servers/list_tools/toggle_server/toggle_tool/add/edit/delete）：Electron 为模型可操作 CRUD 面；Python 为编程式配置（构造参数/Worker YAML）。推荐 B 不纳入（SDK 配置权在部署者，运行时动态增删涉及持久化与多实例一致性），docs/mcp.md 登记口径。

#### 18.6 负载感知节流（Q21=B 定案暂缓，✅ 口径已登记 docs/mcp.md）

- Electron tool-throttle + system-load-monitor 按系统负载分级延迟工具调度（如 0.85→300ms）；Python 无负载感知节流，仅有并发上限。推荐 B 暂缓，登记后续项；Worker 长驻场景出现实际资源争抢时再评估。

#### 实施与验收口径

- 每批独立验收：受影响测试 + 全量 `pytest -m 'not integration and not slow'` / Ruff check+format / Mypy strict 门禁；契约变更同步 docs/tools.md、docs/plugins.md、docs/skills.md 与 CHANGELOG。
- 全部新增参数可选、既有调用行为不变（向后兼容）；不引入新外部依赖；不改变权限/Hook/并发/取消/回报链顺序。
- 真实平台联调沿用第 7.2 节既有条目，不新增外部系统依赖；离线完成前不宣称验收。

### Phase 19 — 三端 2026-12-02 增量对齐（2026-12-02 登记，实施中）

- 状态：**✅ 离线完成（2026-12-02）**——19.1（1092 passed）、19.2（1102 passed）、19.3（1108 passed）与 19.4（1116 passed）均已完成离线实施与本地验证（Ruff/Mypy 全绿）；Q22/Q23 已定案 B/B（第 14 节）。依据：2026-12-02 Phase 18 提交（`d4c1589`）后对三仓最新提交的离线读码盘点——Java `cee51a3`/`568225e`/`d83c3f8`、Electron `ff1c50e2`（2026-12-02 14:01）、后端 `f1ad807588`/`1357b4b074`/`431014d673`/`4671696f6d`/`892e4e52d9` 等。发现 4 项真实代码差距（19.1–19.4）与 2 项后端新能力决策点（Q22/Q23，第 14 节）。
- 已核对无需改动的项（本轮盘点结论，防止重复排查）：`package_file` 上传字段名（capabilities.py + 契约测试已对齐 Java `cee51a3` D-SKILL-UPLOAD 半边）；guardLoaderEnv（18.2 已移植，含 opaque 分支接线，与 Electron `ff1c50e2` 接线语义一致）；eval/env -S 嵌套递归预算（`MAX_DYNAMIC_NESTING=4` 两侧一致）；find `-exec/-execdir/-ok/-okdir/-delete` DENY 矩阵；D-AI2-CONSUMED（Java `1db654b` 已按 Python 语义修复）；`license_terminal_limit` 停止重连（Python 有、Java 协同插件无 connection.error 处理，Python 为超集）；Worker stop() detach/收养终态回报（17.7 已复刻 Java `568225e`）；后端 memory_compression、`is_target_dispatchable` 等修复均为服务端内部语义，SDK 无涉。
- 实施顺序：19.1 → 19.2 → 19.3 → 19.4（安全绕过面优先）；每批独立验收，口径同 Phase 18（受影响测试 + 全量门禁 + 文档/CHANGELOG 同步）。

#### 19.1 M2 git 配置注入守卫矩阵扩充（P1，✅ 2026-12-02 离线完成）

- **实施记录（2026-12-02）**：`security/command_guard.py` 三层矩阵落地——`_GIT_INJECTION_KEYS` 17 固定键 frozenset 精确匹配（原前缀匹配收紧为精确，`core.pageroff` 等良性近似键不再误拦）、`_GIT_INJECTION_SECTIONS` 三整段前缀（`alias./credential./pager.`）、`_GIT_INJECTION_SUBKEYS` 8 子键族正则（键已按首个 `=` 截断，去除旧正则的 `(?:=.*)?` 冗余尾巴）；`--config-env` 分离/附着两形式识别 `from_env`，命中注入键直接拒绝（消息含「值由 --config-env 从环境变量读取、无法静态核实」），`!` 复查仅走 `-c` 路径。测试按 Java `DangerousCommandGuardTest` 行为移植：31 条 DENY 矩阵（含大小写、附着 `-c`、credential URL 子键）+ 9 条良性近似键 ALLOW + 7 条 `--config-env` DENY（断言消息含 `--config-env`/`无法静态核实`）+ 良性 `--config-env` ALLOW + 无 `!` 前缀直拒断言，共 +49 用例。**跨 SDK 更新**：Java 已于 `a80fcd2`（2026-12-02 17:32，G-1/G-2）自行跟随 Electron 落地同语义矩阵，无需另提对齐提案，三端（Electron `ff1c50e2` / Java `a80fcd2` / Python 本批）语义一致；注意 Java 提交信息中「GIT_CONFIG_COUNT/KEY/VALUE」措辞与其代码不符，实际代码为 git 配置键三层矩阵（GIT_CONFIG_* env 拦截属 guardLoaderEnv，Python 18.2 已覆盖）。门禁：`pytest -m 'not integration and not slow'` **1092 passed**（1043 + 49）、Ruff check/format、Mypy strict 全绿。CHANGELOG「破坏性收紧」条目含迁移指引；SECURITY.md、docs/hooks.md、docs/plugins.md 矩阵口径同步。
- 原状：Electron `ff1c50e2`（2026-12-02）将 `security.js` 的 git `-c/--config-env` 注入键矩阵大幅扩充，Python `security/command_guard.py` 停留在旧矩阵（6 固定键 + `alias.` 前缀 + `credential.helper` 单键 + `filter.*` 1 族），AUTO 档存在真实绕过面（如 `git -c core.hooksPath=...`、`git -c pager.log='sh -c ...'`、`git -c credential.<url>.helper=...` 当前放行）。Java 侧盘点时未跟随（其 `ee3571a` 为旧矩阵；后于 `a80fcd2` 补齐，见上）。
- 目标（对齐 Electron `ff1c50e2` 语义）：
  - 固定键扩至 17 个：现有 6 键之外新增 `core.askpass`、`core.gitproxy`、`core.hookspath`、`core.alternaterefscommand`、`sequence.editor`、`interactive.difffilter`、`gpg.program`、`gpg.ssh.program`、`sendemail.sendmailcmd`、`uploadpack.packobjectshook`、`instaweb.httpd`、`man.cmd`（以 Electron 实际清单为准逐项核对）。
  - 整段前缀拦截：`alias.` / `credential.` / `pager.` 三段全拦（现仅 `alias.` 前缀 + `credential.helper` 单键）。
  - 子键族正则扩至 8 族：`diff.*.textconv/command`、`difftool.*.cmd`、`mergetool.*.cmd/path`、`browser.*.cmd/path`、`man.*.cmd/path`、`merge.*.driver`、`tar.*.command` + 既有 `filter.*.clean/smudge/process`。
  - `--config-env` 语义区分：值从环境变量读取、argv 不可见，`!` 前缀复查无效，命中注入键**直接拒绝**（Electron fromEnv 分支），不再与 `-c` 同路径处理。
- 跨 SDK：涉及三端一致性，按 14.3 惯例向 Java 仓提对齐提案（或登记为既有 H1/M2 提案的增量批次），Python 按 P4 模式先行跟随实施。
- 验收：DENY 矩阵逐键用例（含大小写、`--config-env` fromEnv、良性键放行、CONFIRM 档 ASK 不受影响）+ 既有守卫/权限回归；SECURITY.md 与 docs/plugins.md 同步矩阵口径。

#### 19.2 媒体理解 validation 阶段结构化收口（P1，✅ 2026-12-02 离线完成）

- **实施记录（2026-12-02）**：① `transport/capabilities.py` 新增模块级 `validate_files(files, limits=None, allowed_extensions=None)`（对齐 Java `FileClient.validateFiles`：空批/超数量/非普通文件/空文件/超限/扩展名白名单，`lstat` NOFOLLOW 语义），包根与 `transport` 显式导出；`FileClient.upload_many` 改先整批预检再上传（原逐文件校验）。② `plugins/media.py`：`_media_result` 的 config 拉取/flow 选择/路径解析/扩展名检查/业务 Flow 缺失/批量预检全部纳入 validation 守卫块（`_MediaOperationError("validation", paths, uploaded, exc)`），`document()` 同步收口（外层兜底由裸 `ToolResult.fail(redact(exc))` 改为 validation 结构化结果）；`_upload` 保留 flow_id 守卫 + `validate_files` 前置（直接调用也零上传），删除与 `validate_files` 重复的 count 检查（消息统一为 "Upload file count exceeds once_max_file_count"）。③ 语义核对：workspace 内符号链接经 `resolve(strict=True)` 解析为真实路径后使用，与 Java `WorkspacePaths.resolveExisting`（`toRealPath`）一致，`validate_files` 的 NOFOLLOW 检查为纵深防御（TOCTOU 窗口），越界链接在路径解析阶段拒绝——测试矩阵按此语义修正（symlink 用例改为越界链接 DENY）。④ 测试 +10：媒体批量预检零上传（第 2 文件空）、config 不可达结构化失败、validation 参数矩阵 5 例（超限/越界链接/目录/坏扩展名/超数量）、document 预检零上传与不支持扩展名前置拒绝、upload 阶段部分回执保留、`upload_many` 批量预检与空批断言。门禁：`pytest -m 'not integration and not slow'` **1102 passed**（1092 + 10）、Ruff check/format、Mypy strict 全绿。CHANGELOG「修复」条目、docs/plugins.md 媒体失败载荷三阶段口径（validation/upload/understanding）同步。真实媒体 Flow 联调沿用 7.2 既有条目。
- 原状：Java `cee51a3`（2026-12-02）D-MEDIA-VALIDATION 将 `/config` 拉取、路径解析、扩展名检查与**上传前批量本地预检**（超限/空文件/非普通文件）全部纳入 `MediaOperationException(failed_stage="validation")`，`document()` 同步收口。Python 差距：
  - `plugins/media.py` 中 config 拉取/路径解析/扩展名错误落入外层兜底 `ToolResult.fail(redact(exc))`，**无 `failed_stage`、无 `uploaded_files` 结构化载荷**（`_MediaOperationError` 守卫未覆盖这些前置步骤）。
  - 尺寸/空文件校验在 `_upload` 循环内逐文件执行（`files.upload → _validate_upload`），第 2 个文件非法时第 1 个已上传；Java 先全量 `validateFiles` 预检再上传，失败时**零上传**。
- 目标：前置步骤（config/路径/扩展名）与上传前批量预检统一纳入 `failed_stage="validation"` 结构化失败（含已上传文件回执语义与 Java 对齐）；预检提前到任何上传动作之前，任一文件非法则整批零上传；`document()` 同步收口。
- 验收：validation 阶段用例矩阵（config 失败、坏扩展名、超限/空文件/非普通文件、多文件部分非法零上传）+ 既有媒体 understanding 阶段用例回归；docs/plugins.md 媒体失败载荷说明同步。

#### 19.3 attach/resume 恢复请求回填 client_mcp_servers（P2，✅ 2026-12-02 离线完成）

- **实施记录（2026-12-02）**：① `models.RunContext` 增 `client_mcp_servers: dict[str, Any] | str | None` 字段，`begin()` 深拷贝快照（Java `RunContext.begin` 逐项对齐，None 重置语义一致）。② 快照捕获点：`agent._prepare_tool_supply` start 路径在 client_mcp_servers 派生（`{local: definitions}` + `c_local_` 名转换）之后写入 `session.run_context.client_mcp_servers`（深拷贝）——与 Java「begin 在 prepareNewStart 之后」时序等价；Python `chat()` 的 `begin()` 早于 `_prepare_tool_supply`（既有架构差异），故快照在 supply 装配完成后补写，attach/resume 分支不改写快照（回放语义）。③ 回填三路径：`session._recovery_request`（attach/resume 共用）、`agent._prepare_tool_supply` attach/resume 分支（覆盖直接构造恢复请求的调用方）、`session._template_request`（retry/repeat/执行丢失安全 restart 共用模板）均深拷贝回填。④ **后端掩盖范围已离线核实**（`processing/process.py` + `agent_loop/resume_stream.py`）：`execution_mode=resume` 走 `_stream_agent_loop_execution → stream_agent_loop_checkpoint`，从落库 origin_message 恢复 `available_tools`/`client_mcp_servers`（`graph.set_client_mcp_servers(origin_message.client_mcp_servers)`），**恢复首帧的同名字段被忽略**；attach 走 `attach_agent_loop_run` 纯订阅，不消费工具字段。即后端行为掩盖此缺口，本项为协议完整性对齐（首帧字段与 Java 一致），不改变平台侧实际绑定；真实 attach/resume 行为核实项已登记 7.2 #4。⑤ **既有偏差登记（不改）**：Python `_template_request` 不回放 `available_tools` 快照（Java `startFromTemplate` 回放），fresh run 由 `_prepare_tool_supply` 按当前插件重新派生——工具集在 retry/repeat 时可能随插件注册变化而漂移，属既有语义，本批仅补 client_mcp_servers 回放不扩大改动面；若后续要求 fresh run 工具集冻结，另立决策点。⑥ 测试 +6：resume 首帧回放（含 available_tools 定义对象形态）、attach 快照权威（运行中 unregister 插件不影响恢复首帧）、retry/repeat 模板回放、执行丢失 restart 回放、无本地工具时字段省略（to_wire 不含 client_mcp_servers）、`RunContext.begin` 深拷贝隔离与 None 重置；`test_agent_flow_capabilities` 既有快照复用用例补 client_mcp_servers 断言。门禁：`pytest -m 'not integration and not slow'` **1108 passed**（1102 + 6）、Ruff check/format、Mypy strict 全绿。CHANGELOG「修复」条目、docs/execution-control.md 恢复首帧字段口径同步。
- 原状：Java `RunContext` 快照 `clientMcpServers` 且 `recoveryRequest()` 在 attach/resume/restart 三条路径均回填；Python `RunContext` **无该字段**，`_recovery_request` 与 `_prepare_tool_supply` 的 attach/resume 分支只回填 `available_tools`/skill 包，恢复首帧 `client_mcp_servers` 恒为空（`ChatRequest` 模型有字段但恢复路径不填）。
- 影响待核实：后端 `resume_stream.py` 会从落库 origin_message 恢复 `client_mcp_servers`，可能掩盖此缺口；协议对齐上 Python 首帧确实少发字段。7.2 核实记录仅登记「D-TOOLS 绑定已实施」（start 路径），恢复路径未覆盖、无对照测试。
- 目标：`RunContext` 增 `client_mcp_servers` 快照（深拷贝语义对齐 Java），`_recovery_request` 三路径回填；补恢复首帧字段对照测试；在 7.2 #4 登记 attach 路径真实行为核实项（后端掩盖范围联调确认）。
- 验收：恢复请求 fixture 对照（attach/resume/retry/repeat 首帧含 client_mcp_servers）+ 既有恢复/Outbox 回归。

#### 19.4 FlowAdapter 请求定制钩子（P2，✅ 2026-12-02 离线完成）

- **实施记录（2026-12-02）**：① **签名定案**：`TaiyiAgent(flow_adapter=...)` 可选同步回调 `Callable[[ChatRequest], ChatRequest | None]`（Java `FlowAdapter.customize` 为 void 就地修改；Python 扩展允许返回 `ChatRequest` 替换请求，返回 `None`/无返回值保留就地修改；不引入 async 形式与抽象层）。② 调用点两处覆盖四路径：`session.chat()`（chat）与 `session._template_request()`（retry/repeat/执行丢失安全 restart 共用模板）；时序对齐 Java `AgentSessionImpl`——`request_defaults.apply_to` 之后、`_apply_identity` 与 `execution_mode="start"` 装配之前（回调内 `execution_mode` 尚未赋值）。attach/resume 恢复请求（`_recovery_request`）不经过定制。③ 返回替换对象时 `session_id` 重新固定为当前会话（防跨会话串写）；返回非 `ChatRequest`/`None` 类型抛 `ConfigurationError`；回调异常向调用方传播、请求不发出（会话保持原状态）。④ 测试 +8（`tests/unit/test_flow_adapter.py`）：chat 就地修改且优先于 defaults、message_id 透传（Java R4 同源场景）、retry/repeat 快照重建后逐次定制、返回替换对象 session 重固定、非法返回类型报错、回调异常不启动、执行丢失 restart 定制、attach/resume 双路径不调用、无 adapter 行为不变。门禁：`pytest -m 'not integration and not slow'` **1116 passed**（1108 + 8）、Ruff check/format、Mypy strict 全绿。⑤ 文档同步：docs/agent-and-session.md（参数表 + flow_adapter 小节）、docs/migration-from-java.md 命名映射、3.2 映射表补登 `flowAdapter → flow_adapter`、CHANGELOG「新增」。无 API 破坏（新增可选参数）。
- 原状：Java 公共 API `flowAdapter(FlowAdapter)` 函数式接口在 chat/retry/repeat 发送前定制 `ChatRequest`（其 R4 验收用它测 message_id 透传）；Python `chat()` 可传完整 `ChatRequest`，但 retry/repeat 从快照重建请求后**无任何定制钩子**。3.2 命名映射表未列此项，属未登记的 API 面差距。
- 目标：最小实现——`TaiyiAgent` 构造参数增可选 `flow_adapter` 回调（`Callable[[ChatRequest], ChatRequest | None]` 或等价 async 形式，签名实施时定案），在 chat/retry/repeat 出站前统一调用；3.2 映射表补登 `flowAdapter → flow_adapter`。不引入新抽象层。
- 验收：三路径定制生效用例（含 retry/repeat 快照重建后定制、返回 None/原对象语义）+ 既有 chat/retry/repeat 回归；docs 与 README API 面同步。

#### 实施与验收口径

- 同 Phase 18：每批受影响测试 + 全量 `pytest -m 'not integration and not slow'` / Ruff check+format / Mypy strict；契约变更同步文档与 CHANGELOG；新增参数可选、向后兼容；不改变权限/Hook/并发/取消/回报链顺序。
- 19.1 为安全收紧（只会更严不会更宽），破坏性收紧按 CHANGELOG 迁移指引惯例登记；19.3/19.4 涉及公共 API 面，实施前在本节确认签名。
- 真实联调沿用 7.2 既有条目（19.3 在 #4 追加核实项），不新增外部系统依赖。

### Phase 20 — Schedule 链路与安全守卫对齐（2026-12-02 登记，Java `a78c9c8`/`ce58518` 差距审查跟随，✅ 离线完成）

Java 差距审查（`review-taiyiflowJavaSdk-schedule-security-gap.prompt.md`，S-1~S-13/G-1~G-3）中 G-1/G-2 已由 Phase 19.1 覆盖（Java `a80fcd2` 同源）；本阶段跟随 S 系列在 Python 侧全量落地。**用户定案（2026-12-02）**：范围 B（创建侧+执行侧全量 S-1~S-13）、路由来源 A（TaiyiAgent 复用自身 client_id/device_id/client_type 作为默认 ScheduleRoute）、command 模式 A（复用 ShellPlugin 工具链边界，D3 同 Java）。S-7（worker/starter 默认装配 registerSchedules）按 D1 建议保守口径：Python `ScheduleTools` 已随 `TaiyiAgent` 内置插件注册（携带受信路由），DigitalWorker 不额外默认装配独立 schedule 注册面。

#### 20.1 Schedule 创建/更新链路对齐（S-1~S-4 + Java 审查修复，✅ 2026-12-02 离线完成）

- **实施记录**：`ScheduleTools`（plugins/runtime.py）重写——① S-1：`session_mode`/`timeout_seconds`/`mcp_server_ids`/`skill_names` 收敛进 `metadata_payload` 并从顶层移除（后端顶层静默丢弃）；空值/null 为清除语义；② S-2：`reasoning`/`model` 运行策略快照写入 metadata（缺省从会话 RequestDefaults 读取，显式参数覆盖）；③ S-3：update 先 GET saved 合并 `existing.metadata_payload` 再 PATCH（pydantic 整体替换语义），`ScheduleClient.get()` 已有；并发覆盖窗口为跨 SDK 共性风险，代码注释记录边界；④ S-4：新增 `ScheduleRoute`（client_type/client_id/device_id，`ScheduleRoute.worker()` 工厂映射 cli），包根导出；`TaiyiAgent` 构造期以自身身份接线默认路由（定案 A）；create/update/list/toggle 强制覆盖 LLM 传入的路由字段（不可伪造），**缺 route 或 route 不完整时 create/update 直接拒绝**（避免平台缺省派往 desktop），只读操作不受影响。审查修复同源跟随：existing 终态校验（入参优先 + saved 兜底，显式 null 清除 session_id 的矛盾态 PATCH 前拒绝）、timeout_seconds 取整并接受数字字符串、参数存在但类型非法一律报参数错误（不静默清除已保存值）。
- 测试：`tests/unit/test_schedule_tools.py` 16 用例（metadata 收敛/清除、快照、读合并写、路由覆盖与拒绝、终态校验、类型拒绝、取整）。

#### 20.2 working_directory 兜底与互斥调度参数清理（S-5/S-6，✅ 2026-12-02 离线完成）

- create 缺 working_directory 时以 agent workspace 兜底；schedule_type 切换时清理互斥调度参数（once↔interval↔cron 的 run_at/interval_seconds/cron_expr），对齐 Electron schedule-tool-handle.js。测试并入 test_schedule_tools.py。

#### 20.3 schedule 执行侧 metadata 消费与 request_mode 路由（S-8/S-9，✅ 2026-12-02 离线完成）

- **实施记录**：`AgentSessionTaskHandler` 新增 schedule 专用分支（worker/session_tasks.py）——① S-8：`_chat_request` 消费下发 payload 的 `metadata.reasoning`（仅显式 `true` 生效）与 `metadata.model`（非空字符串生效），对齐 Electron createScheduleRunFromPayload；② S-9：`request_mode` 路由——`ask`/`plan`/`agent` 设置对应 `request_type` 走 chat；`command` 把 prompt 作为命令经 **`ToolDispatcher.dispatch` 同一权限/AUTO 守卫/before-takeover-after Hook/白名单链**执行（定案 A/D3，不另开执行通道；结果本地返回，不作为平台工具结果 REST 回报——schedule command 无平台 tool call）；未知 request_mode 抛 ConfigurationError。
- 测试：`tests/unit/test_schedule_execution.py`（metadata 消费/保守缺省、ask/plan 路由、command 走 Hook 链、白名单与 AUTO 守卫拦截）。

#### 20.4 timeout_seconds 客户端预算与 timeout 终态（S-10，✅ 2026-12-02 离线完成）

- **实施记录**：`_schedule_budget_seconds`（payload.timeout_seconds，缺省 300s）+ `asyncio.timeout` 预算包裹；超时**只 interrupt 本地执行**（不服务端 cancel 可能冻结的循环），抛新增 `TaskTimeoutError`；`TaskExecutionState.TIMEOUT` 独立终态（不再折入 FAILED，reconcile 快照 `timeout` 同步改映射）；`TaskReporter.timeout()` SPI + `PlatformTaskReporter` schedule 分支 POST report `status=timeout`；回报失败进 REPORT_UNKNOWN 由 `flush_unknown_reports()` 补偿重试（不重执行任务）。
- 测试：预算超时 interrupt 不 cancel、timeout 回报、补偿重试、reconcile 映射（既有 test_worker_tasks_coverage.py 断言同步更新）。

#### 20.5 split_assistant_message 分段与 summary/duration_ms 回报（S-11/S-13，✅ 2026-12-02 离线完成）

- **实施记录**：① `StreamEvent.is_split_assistant_message` 访问器（仅 message 事件、data.split_assistant_message 严格布尔 true；协议对照单测覆盖）；② `_TextSegments` 分段累积（Electron commitSegment 语义：仅含可见非 think 文本的段成为「最后一条 AI 消息」，纯 think 尾段保留前一可见段）；③ schedule 结果增 `summary`（末段剥 think、≤100 字截断加省略号）与 `duration_ms`；`text` 保留全量；④ S-13：新建会话执行后 rename「定时任务标题：{name}」（复用会话不改名；失败仅告警不影响回报）。
- 测试：分段/纯 think 尾段/截断、duration_ms、新会话标题/复用不改名、split 访问器协议矩阵。

#### 20.6 断连阶梯恢复（S-12，✅ 2026-12-02 离线完成）

- **实施记录**：`_recover_schedule_run`（worker/session_tasks.py）对齐 Electron `agent-loop-recovery-policy.js` + `_recoverScheduleRun`——① 10 轮阶梯（首查立即，1/2/5/10/20/30×4 秒；`schedule_recovery_delay_seconds`/`schedule_run_retry_delay_seconds` 纯函数，retry_after 取较大者且封顶 30s）；② 运行记录预检一次（`check_schedule_run_record`：final→静默停止不回报（TaskDetachedError  unwind，迟到回报会被平台忽略）；superseded/任务禁用或过期→TaskCancelledError 回报 cancelled；预检失败不计轮）；③ 每轮先查会话 `executing` 标志——False→放弃回报 failed（**不服务端 cancel**）；取不到状态消耗轮次、轮尽放弃；④ 检查点发现失败走独立退避计数**不消耗恢复轮次**；⑤ 仅 `pause_reason=network` 且 `requires_user_resume=False` 的检查点可续跑（`pick_schedule_checkpoint`）；⑥ 续跑不重发原始提示词（session.resume(checkpoint)）；⑦ 无检查点且服务端循环仍在执行→轮尽后延长等待（30s 档）而非放弃；⑧ 剩余客户端预算约束全部等待，预算耗尽 interrupt + TaskTimeoutError。触发点：schedule prompt 执行中 ToolExecutionError 且会话 DISCONNECTED 时进入阶梯（预算内）。
- 测试：`tests/unit/test_schedule_recovery.py` 14 用例（阶梯常数/延迟矩阵、记录状态矩阵、检查点筛选、恢复成功、final 静默/superseded/禁用 cancelled、服务端已结束放弃不 cancel、状态不可用轮尽、发现失败不计轮、延长等待、预检失败不计轮、续跑再断连重试）。
- **与 Electron 的已登记差异**：Python 无浏览器 navigator.onLine 离线等待分支（后台 SDK 无此信号源，网络不可达由查询失败退避覆盖）；重启后运行记录重建（_rebuildScheduleRuns）属 Worker 重启对账既有路径（adopt_waiting_task/reconcile），本批不重复实现。

#### 实施与验收口径

- 门禁：`pytest -m 'not integration and not slow'` **1161 passed**（Phase 19 收口 1116 + 本批 schedule 三件套 45：test_schedule_tools 16 / test_schedule_execution 15 / test_schedule_recovery 14）、Ruff check/format、Mypy strict 全绿。新增 `TaskTimeoutError`/`TaskExecutionState.TIMEOUT`/`ScheduleRoute` 包根或 worker 面导出；`TaskReporter` SPI 增 `timeout()` 方法（协议带默认实现回退 failure，自定义 reporter 向后兼容；reconcile 快照 timeout→TIMEOUT 映射为行为变更，CHANGELOG 登记）。
- 真实联调：schedule 创建路由派发目标、command 模式执行、timeout 回报、断连阶梯恢复与 summary 面板展示均**待联调**（登记 7.2 #16）。

### Phase 21 — 后端挂起调用展示字段与主体口径对齐（2026-12-02 登记，后端 `839f34b7ed`/`68944120f6`/`038224f83d` 跟随，✅ 离线完成）

Phase 20 提交（`7ba0efa`）后对三仓最新提交盘点：Java HEAD `ce58518`（Phase 20 已对齐）、Electron HEAD `1d47ec7e`（通知面板 UI，Q23=B 口径不纳入）；后端新增两组与 SDK 契约面相关的变更——① `839f34b7ed`（2026-12-01 22:16）挂起工具调用 waiting 列表/详情与 resolved 列表返回 `session_title`/`requester_user_id`/`requester_name`/`requester_kind` 四个展示字段；② `68944120f6`/`038224f83d`（2026-12-02）主体类型 `virtual_person` 改名 `agentbot`、desktop 主体按终端 client_type 拆分（新增 desktop 终端值）、联系名单扩展 `all_users`/`user:`/`dept:` 与黑名单 `deny_from`、`task_kinds` 增加 `todo`。Java `SuspendedToolCall` 未建模这四个字段（Java 侧同样存在缺口，已合并 Phase 22 缺陷于 2026-12-02 提交跨 SDK 提案 `c136cf1`，D-SUSPEND-FIELDS 已由 Java 于 2026-12-03 定案 D3=A 并实施）；Python 按后端权威先行补齐。

#### 21.1 WaitingToolCall 展示字段补齐（后端 `839f34b7ed`，✅ 2026-12-02 离线完成）

- 范围：`models.py` `WaitingToolCall` 增 `session_title`/`requester_user_id`/`requester_name`/`requester_kind` 四个可空字段（waiting 列表与详情共用同一 shape，后端 `serialize_suspended_tool_call` 权威）；`requester_kind` 保持 `str | None` 前向兼容不做 Literal 收紧（后端注释口径 desktop / agentbot，服务账号为 agentbot）。同步契约 round-trip 测试与 `list_waiting` 解析测试、docs/protocol.md 字段说明。
- **实施记录**：四字段落地（含 docstring 口径说明）；`test_suspend_protocol.py` round-trip 用例补四字段断言 + 新增 `test_waiting_tool_call_display_fields_forward_compatible`（旧载荷缺字段兼容、agentbot 服务账号、未知 kind 透传不收紧）；`test_suspended_client.py` `list_waiting` 解析用例补展示字段断言。
- 不做：resolved 列表（`GET /api/v1/agents/client/tool-calls/resolved`，`ResolvedToolCallPage`）客户端封装——两侧 SDK 均未封装，属通知中心「已办」UI 面能力，按 Q23=B 同口径登记边界不纳入；出现使用诉求再评估。

#### 21.2 主体口径核查与文档同步（后端 `68944120f6`/`038224f83d`，核查为主，✅ 2026-12-02 离线完成）

- 核查结论（离线读码）：① `ChatRequest.client_type` Literal `web/device/cli/desktop` 与后端 `SimplifiedAPIRequest`（schema/run.py:69）一致，无需改动（`dialogue` 仅限服务端语音链路内部构造，HTTP 收到即拒，SDK 不暴露）；② 协同 WS 握手 `device-type=python`/`client-type=text` 与 Java `device-type=java`/`client-type=text` 同构，主体终端映射由后端 `terminal_client_type_for` 统一负责（python/java 均落账号级 default 主体），SDK 无需自报终端值；③ `client_directory.principals()` 返回裸 JsonObject 透传，`kind=agentbot` 改名与新增 `report_to_principal_id`/`department_id`/`department_path` 字段天然兼容，无模型分支依赖 `virtual_person` 字面量（全仓 grep 无命中）；④ `task_kinds` 新增 `todo` 仅存在于主体联系名单策略（`_ALLOWED_TASK_KINDS`），协同任务派发枚举 `ClientCollaborationTaskKind` 仍只有 `remote_task`/`dialogue_subtask`，Worker 任务路由无需改动；⑤ 联系名单 `deny_from`/`all_users`/`user:`/`dept:` 与助理出站限制均为服务端治理逻辑，SDK 不实现另一套名单判定。
- 文档：docs/collaboration.md 主体口径注记（agentbot 术语、终端拆分、todo 仅策略面）；无代码改动项。

#### 实施与验收口径

- 门禁：受影响测试（suspend 四件套 52 passed）+ 全量 `pytest -m 'not integration and not slow'` **1162 passed**（Phase 20 收口 1161 + 本批前向兼容契约用例 1）+ Ruff check/format + Mypy strict（77 源码文件）全绿。纯增量可空字段，无破坏性变更。
- 真实联调：waiting 列表展示字段随 7.2 #15 既有挂起闭环脚本顺带核实，不单开联调项。

### Phase 22 — Worker 暂停状态覆盖缺陷修复（14.1 遗留决策收口，2026-12-02 登记，Q24=A/Q25=A，✅ 离线完成）

Phase 21 提交（`2311aba`）后盘点三仓：Java HEAD `ce58518`、Electron HEAD `1d47ec7e`、后端 HEAD `7db3d9e5c0` 均无新增待复刻项（后端 `038224f83d`/`7db3d9e5c0` 已由 21.2 核查覆盖）。本阶段收口 14.1 登记的待决策项：`DigitalWorker.pause()` 后若协同连接稍后就绪（首连晚到或断线重连），`_connection_ready → WorkerRuntime.online()` 无条件把 PAUSED 覆盖为 ONLINE/BUSY 并恢复接单，违背用户显式暂停意图。

**同源核对（2026-12-02 读码）**：Java `WorkerRuntime.online()` 同样只判 `terminated` 不判暂停，`DigitalWorker` 的 `onConnectionReady` 同样无条件 `runtime.online()`——**Java 存在同源缺陷**；且 Java `WorkerRuntime` 的任务完成回调在 `activeTasks==0` 时按 `acceptingTasks` 重算状态，暂停期间在途任务跑完也会把 PAUSED 翻回 ONLINE（Python `_complete` 已按 `_accepting` 保持 PAUSED，此子项 Python 无缺陷）。Electron 无 Worker 常驻暂停面，不涉及。按 P4 模式 Python 先行修复，Java 同源缺陷登记待提跨 SDK 对齐提案（与 21.1 `SuspendedToolCall` 四字段缺口可合并一份提案）。

**决策（2026-12-02 用户确认）**：Q24=A——`WorkerRuntime` 增显式 `paused` 标志，`online()` 遇 paused 保持 PAUSED 不接单，仅 `resume()`（及 start 前初始态）清除标志，重连对账（Outbox 补传、死信对账、断连会话恢复轮）照常执行不受暂停影响；Q25=A——`paused` 作为只读属性公开（供健康探针/测试观察），`health_status()` 不新增字段（避免面板契约变化）。

#### 22.1 WorkerRuntime 显式暂停标志（Python 先行，Java 已按 D1/D2=A 于 2026-12-03 实施，双侧闭环）

- 范围：`WorkerRuntime.pause()` 置 `_paused=True`；`online()` 在 `not terminated and not paused` 时才接单并置 ONLINE/BUSY（paused 时 no-op，保持 PAUSED）；新增 `resume()`（清 `_paused` 后走 online 语义，对齐 Java `WorkerRuntime.resume()` 命名）；`DigitalWorker.resume()` 改调 `runtime.resume()`；`_complete` 回调维持按 `_accepting` 保持 PAUSED 的既有正确行为；`aclose()`/`drain()` 语义不变（drain 内部 pause 同样置标志，terminated 后 online 本就被拒）。只读属性 `WorkerRuntime.paused` 公开。
- 边界：`_connection_ready` 中恢复轮（`recover_disconnected_sessions`）与 Outbox 补传不受暂停影响（对账不是接新任务）；`_resume_agent_loop` 对 PAUSED 回 `ignored_stopped` 的既有门控不变；`_dispatch` 经 `submit()` 的 `_accepting` 拒绝路径不变。
- 行为变更口径：修复只会更严不会更宽——此前暂停被重连意外解除属缺陷行为，修复后暂停仅能由显式 `resume()` 解除；无 API 破坏（`resume()` 为 WorkerRuntime 新增方法，DigitalWorker 公开 API 不变）。

#### 22.2 对照测试与验证

- 用例：① PAUSED 期间协同重连 ready → 状态保持 PAUSED、dispatch 拒绝、对账/恢复轮照常执行；② PAUSED 期间在途任务完成 → `_complete` 不翻转状态；③ 显式 `resume()` → 恢复接单 ONLINE；④ `WorkerRuntime.paused` 属性与 drain/aclose 交互；⑤ 未暂停时重连 ready 正常上线（回归）。
- 退出条件：受影响测试 + 全量 pytest + Ruff check/format + Mypy strict 全绿；docs/digital-worker.md 运行模型补暂停语义一句；CHANGELOG 修复条目；Java 同源缺陷已合并 21.1 四字段缺口登记跨 SDK 提案（2026-12-02 提交 Java 仓 `c136cf1`）。真实平台重连场景随 7.2 #10/#13 既有联调顺带核实，不单开联调项。
- **实施记录（2026-12-02，离线完成）**：`WorkerRuntime` 增 `_paused` 标志与只读 `paused` 属性；`online()` 守卫 `not terminated and not paused`；新增 `resume()`（清标志后走 online 语义）；`pause()` 置标志；`DigitalWorker.resume()` 改调 `runtime.resume()`；`_complete`/`drain`/`aclose`/`_connection_ready` 既有逻辑不变（drain 内部 pause 同样置标志，aclose 后 terminated 拒绝 resume/online）。新增 3 个对照用例（`test_explicit_pause_survives_reconnect_ready`、`test_pause_holds_when_inflight_task_completes`、`test_runtime_pause_flag_guards_online_and_resume`，覆盖上述 ①–⑤，⑤ 由既有 `test_worker_routes_custom_handler_and_finishes_online` 回归覆盖）。门禁：Worker 四件套 79 passed；全量 `pytest -m 'not integration and not slow'` **1165 passed / 49 deselected**（1162 + 3），Ruff check 全绿、format 214 文件通过、Mypy strict 77 源码文件通过。文档：CHANGELOG 修复条目、docs/digital-worker.md 运行模型暂停语义。**Java 同源缺陷已提案**：`WorkerRuntime.online()` 不判暂停 + `TrackedTask` 完成回调按 `acceptingTasks` 重算状态两处（后者 Python `_complete` 已按 `_accepting` 正确保持 PAUSED，Java 触点①修复后自然正确，无需单独改完成回调）；可与 21.1 `SuspendedToolCall` 四字段缺口合并一份跨 SDK 提案，**已于 2026-12-02 提交 Java 仓 `c136cf1`**（`.github/prompts/proposal-taiyiflowJavaSdk-worker-pause-and-suspend-fields.prompt.md`，D-WORKER-PAUSE / D-SUSPEND-FIELDS 合并提案，决策点 D1/D2/D3 推荐 A/A/A；**Java 已于 2026-12-03 按用户定案 A/A/A 实施**：paused 标志 + online 守卫 + resume 清位 + 包内 paused() getter、SuspendedToolCall 四组件 + from() 解析，WorkerRuntimeTest +3 / SuspendedToolCallClientTest +1 及字段断言，全仓 954 tests BUILD SUCCESS，两侧语义核对一致，双侧闭环）。

### Phase 23 — WS 握手移除 `__TOKEN__` query，统一 Bearer 头（Java 2026-12-03 变更跟随，✅ 离线完成）

Java SDK 于 2026-12-03 按用户决策移除对话 WS（`StreamClient`）与协同 WS（`CollaborationPlugin`）握手的 `__TOKEN__` query，统一 `Authorization: Bearer` 头。依据（双侧已核实）：生产网关 ssoauth 对 WS 握手只认 Bearer 头；后端 `get_websocket_loginuser` 只读 headers，后端全仓无 `__TOKEN__` 消费点——此前「query 保留以兼容直连后端」的说法不成立，query 纯属冗余泄漏面（访问日志/代理日志/URL 留存）。Python 按用户指令同日跟随移除，与 Java 对齐。

#### 23.1 实施范围

- `transport/websocket.py`（对话 WS）：`_build_url` 由「返回带令牌 query 的 builder」简化为返回无 query 的固定 URL 字符串；`stream()` 保持每次连接动态取最新令牌注入 Bearer 头（显式 `credential_headers` 的 Authorization 优先、空令牌跳过），URL 不再携带任何令牌。
- `collaboration/client.py`（协同 WS）：`_build_websocket_url()` 去掉 `token` 参数与 `__TOKEN__` 键，client-id/device-id/connection-role/device-type/client-type/instance-id/capabilities 等握手 query 不变；`_run()` Bearer 头注入逻辑不变。
- 脱敏链（`errors.redact` 的 `__TOKEN__=` 模式）**保留**：防御性覆盖历史日志与第三方异常文本，不因自家不再产生该 query 而收窄。
- Electron 不受影响：浏览器 WebSocket API 无法携带请求头，`__TOKEN__` query 是其唯一通道，网关继续支持该 query。

#### 23.2 对照测试与验证

- `test_transport.py`：既有两用例改为断言 URL 无 `__TOKEN__`；新增 `test_websocket_reconnect_uses_fresh_token_header`（两次连接 Bearer 头分别为最新令牌）与 `test_websocket_empty_token_skips_authorization`（空令牌不注入头、无 query）。
- `test_collaboration.py`：ready 用例断言 query 无 `__TOKEN__` 且 Bearer 头正确；reconnect 用例改为按连接序断言 Bearer 头 `token-1`→`token-2`、URL 全程无令牌。
- **实施记录（2026-12-03，离线完成）**：主代码 2 处（`transport/websocket.py`、`collaboration/client.py`），对照测试改造 3 处 + 新增 2 用例。门禁：全量 `pytest -m 'not integration and not slow'` **1170 passed / 49 deselected**（1168 + 2），Ruff check 全绿、format 214 文件通过、Mypy strict 77 源码文件通过。文档同步：AGENTS.md 状态段、CHANGELOG [Unreleased] 变更条目（含迁移指引）、docs/protocol.md 对话 WS 鉴权行、docs/deployment.md 网关鉴权段、本计划 4.1 协议清单行。真实经网关的对话 WS 与协同 WS 握手随 7.2 #1/#5/#10 既有联调顺带核实（Java 侧同口径），不单开联调项。

### Phase 24–28 — 上游对齐 2026-12 批次（2026-12-11 登记，Q26–Q29 同日按推荐定案 A/A/A/A，Phase 24–28 ✅ 离线完成）

Java SDK 自 2026-12-03（Python Phase 23 基线）至 `17b8921` 的对齐成果复刻，后端基线 `ab0a98d2c9`、Electron 基线 `318a9897`。**本批次的差距清单、分项实施范围、对照测试、联调登记与实施记录以 [002-python-sdk-upstream-alignment.md](002-python-sdk-upstream-alignment.md) 为唯一权威细节**，本节只登记阶段状态：

- **Phase 24 可靠性与现网契约修复（D1–D6、G1–G5）**：✅ 2026-12-11 离线完成。schedule WS 封套补 `task_id` 与 WS 优先回报、补投偏移量分页、断连期间任务保持运行、GS 优雅停机冻结识别、登录页防御（2xx 非 JSON 与 302）、定时任务取消与取消补投、默认 flow 回填。门禁 1242 passed / 49 deselected、Ruff/Mypy 全绿；`TaskReporter.timeout()` 签名为破坏性变更（迁移指引见 CHANGELOG）；Python 相对 Java 新增三处有界保护（分页 50 页、断连等待 300 秒）与一处行为差异（缺 `flow_id` 时自动回退 `/config`），详见 002 第 9 节。真实平台行为待 7.2 #17–#21 联调。
- **Phase 25 协同主体、通知与待办（G6–G14）**：✅ 2026-12-11 离线完成。`tyac-` 接入凭证与握手类型推导、换牌基址、会话归属主体注入、todo 派发执行与来源主体转发、通知回调与 task_result 只读对账、待办/知会/通知策略客户端、通知类调度、结果文本剥离 think。门禁 1337 passed / 49 deselected、Ruff/Mypy 全绿；两处行为变更（API Key/JWT 握手类型改 `agentbot`、结果文本剥离 think）与相对 Java 的差异见 002 第 9 节及 CHANGELOG；真实平台行为待联调（7.2 #22、#23）。
- **Phase 26 执行面与连接诊断（G15、G19）**：✅ 2026-12-11 离线完成。连接错误摘要与就绪超时提示、握手 `device-name`、`notification.read_sync` 显式忽略、工作区扫描审计（`scan_workspace`/`fileOperations`、`file_operations`/`workspace_audit`、目录声明展开）。全量 1404 passed / 49 deselected，Ruff/Mypy 全绿。真实平台行为见 7.2 #25，细节与两处对 Java 的有意差异见 002 第 9 节。
- **Phase 27 介入事项（G16、G17）**：✅ 2026-12-11 离线完成。`request_user_action`（显式开启、按平台 `feature_flags.support_suspend` 门控降级、归入需确认的写操作类）与浏览器登录页探测（`navigate`/`tabs_create`/`click` 追加提示）。全量 1456 passed / 49 deselected，Ruff/Mypy 全绿。真实平台行为见 7.2 #24，细节见 002 第 9 节。
- **Phase 28 收尾（文档、CHANGELOG、AGENTS.md 状态段）**：✅ 2026-12-11 离线完成。各阶段文档与 CHANGELOG 已随阶段同步；7.2 表登记 #17–#25。2026-12-12 收尾补齐（会话关闭停止后台进程、原子写临时文件名统一到扫描跳过规则、Phase 26/27 测试缺口），全量 1467 passed / 49 deselected，Ruff/Mypy 全绿；同日核对 Java 基线后的新提交发现 resume 竞态，Q30/Q31 已定案 A/A 并完成离线实施（worker resume 延迟到会话落定、ready 检查点复位挂起标志），全量 1475 passed / 49 deselected，Ruff/Mypy 全绿；真实平台行为待 7.2 #26 联调，见 002 第 5、9 节。2026-12-12 另按 Q32=A 复刻 Java 与 Electron 的文件搜索默认排除目录（递归 `grep` 自动排除、`search_files` 的 `includeExcludedDirs`、模式过滤的 ripgrep `-g` 语义、简易 `search` 跳过排除目录），全量 1508 passed / 49 deselected，Ruff/Mypy 全绿；该批为纯本地行为，无真实平台联调项，见 002 第 5、9 节。

Q26=A 推翻本文第 469、836、1156 行「扫描 edit 补报归属过滤——Python 无扫描补报链路，不适用」的刻意偏差；Q27=A 推翻 Q23=B 中 `notification.read_sync` 不处理的口径（仍不暴露回调）。

## 6. 里程碑与优先级

| 里程碑 | 包含阶段 | 可交付能力 |
|--------|----------|------------|
| M1 核心对话 | 0–3 | 安装包、WS/SSE 流式对话、多会话、Hook 观察、资源管理 |
| M2 工具化 Agent | 4–7 | 工具/审批/插件、执行恢复、MCP、REST 全集、协同 |
| M3 数字员工 | 8 | Worker、认证、任务对账、受控子任务、CLI |
| M4 发布候选 | 9 | 全量质量门禁、真实联调记录、可安装发布物 |
| M5 能力对齐更新 | 11–12 | AH–AL 复刻（请求默认值/可靠性对账/恢复与权限/工具契约/配置生态）、license 适配 |
| M6 可联调 | 13 | Python 下界收尾、License、sdist 治理、联调脚本与记录表、核心示例；使用方可按脚本执行真实联调 |
| M7 可部署 | 14 | Worker 容器化与健康检查、CI/CD、安全合规基线、发布脚本与工程文件 |
| M8 可维护 | 15 | fixtures 与鲁棒性测试、覆盖率 85% 以上、文档四件、日志与事件回调、基准与长期运行 |
| M9 可扩展 | 16 | Windows 实验性标注、Notebook、同步用法说明、版本策略、OTel |
| M10 挂起对齐 | 17 | SUSPEND 生产者、检查点终态三态、回填/查询/投票客户端、waiting 对账、Worker/文档收尾 |
| M11 工具契约补齐 | 18 | read_file 编码/按行读取、shell_exec 结构化参数（含 guardLoaderEnv 移植）、SKILL 标识面、write_file mode 与 file_edit 重试提示（✅ 2026-12-02 离线完成，Q17–Q21 已定案 A/B/A/B/B） |
| M12 三端增量对齐 | 19 | M2 git 注入矩阵扩充（Electron `ff1c50e2`/Java `a80fcd2`，✅ 19.1 完成）、媒体 validation 收口（Java `cee51a3`，✅ 19.2 完成）、恢复请求 client_mcp_servers 回填（✅ 19.3 完成）、FlowAdapter 定制钩子（✅ 19.4 完成；Q22/Q23 已定案 B/B）——Phase 19 全部离线完成 |
| M13 Schedule 链路对齐 | 20 | Java `a78c9c8`/`ce58518` 差距审查 S-1~S-13 跟随：创建/更新链路（metadata 收敛/快照/读合并写/ScheduleRoute 受信路由）、执行侧（metadata 消费/request_mode 路由/timeout 预算与终态/summary 分段/duration_ms/会话标题）、断连 10 轮阶梯恢复——✅ 全部离线完成，真实联调登记 7.2 #16 |
| M14 后端契约跟进 | 21 | 后端 `839f34b7ed` 挂起调用展示字段（WaitingToolCall 增 session_title/requester_*）与 `68944120f6`/`038224f83d` 主体口径核查（agentbot 改名/desktop 终端拆分/todo 策略面，核查结论无需代码改动）——✅ 全部离线完成（1162 passed），resolved 列表按 Q23=B 口径不纳入 |
| M15 Worker 暂停收口 | 22 | 14.1 遗留缺陷收口：WorkerRuntime 显式 paused 标志 + online() 守卫 + resume()（Q24=A/Q25=A），显式暂停跨重连保持仅 resume() 解除——✅ 离线完成（1165 passed），Java 同源缺陷已提案（`c136cf1`，与 21.1 四字段合并；Java 2026-12-03 定案 A/A/A 并实施，954 tests 全绿，双侧闭环） |
| M16 上游对齐 2026-12 批次 | 24–28 | Java `17b8921` 对齐：现网契约缺陷修复（GS 冻结识别、断连保持运行、schedule WS 回报、偏移量补投、登录页防御、定时任务取消）、协同主体与待办、执行面诊断、介入事项——Phase 24 ✅ 离线完成（2026-12-11），25–28 待实施，细节见 002 |

实施顺序默认 M1 → M2 → M3 → M4；M5 在既有离线实现之上按 11.1→11.5→12 增量推进，每批独立验收。M6–M9 对应工程化缺口修复：13.1–13.3 先行，14 可与 13.4/13.5 并行，15、16 依次推进。每个里程碑先交付可验证闭环，再扩展下一层；不在核心会话尚未稳定时并行堆叠 Worker 功能。

## 7. 测试与验收策略

### 7.1 自动化测试

- **模型契约**：使用与 Java 相同 JSON fixture，逐字段检查 alias、排除 `None`、事件字符串和关闭码。
- **传输**：模拟 REST/WS/SSE，覆盖分片、乱序关闭、超时、取消、401、非 2xx、空响应与错误详情。
- **并发**：并发多个会话，验证事件不串流、独立取消、队列有界、关闭后无 pending task。
- **Hook**：默认路径、执行顺序、takeover、before/after 修改、deny/ask、Hook 异常与超时。
- **安全**：workspace 逃逸、shell 白名单、MCP 命令/env 默认拒绝、日志与异常脱敏、进程树清理。
- **可靠性**：断线恢复、幂等回报、Outbox 上限与损坏隔离、任务状态对账，不允许重放副作用。
- **发布**：构建 wheel/sdist，在干净虚拟环境安装并导入，运行最小离线冒烟。

### 7.2 真实环境联调

真实后端和第三方系统联调由使用方执行，SDK 仓库不额外搭建持久测试服务。检查项、对应联调脚本与记录表如下（决策 Q10）；脚本规范见 13.4，执行步骤与前置条件写在各脚本头部注释。联调完成后在表内填写实际结果与结论，并将对应阶段状态改为「已完成」。

| # | 检查项 | 联调脚本 | 预期结果 | 实际结果 | 结论 |
|---|--------|----------|----------|----------|------|
| 1 | 最小 WS 对话与 SSE 强制模式 | `test_minimal_chat.py` | 两种协议均收到文本与 close，无意外重试 | **通过（2026-12-13）**：2/2 PASSED（websocket + sse，40s，SSO 网关，client_type=desktop，Flow cc0d4d2f） | 通过 |
| 2 | 多会话并行和单会话取消 | `test_multi_session.py` | 事件不串流；取消一个会话不影响其他会话 | **通过（2026-12-13）**：2/2 PASSED（28s，SSO 网关，client_type=desktop，Flow cc0d4d2f）。并行会话事件不串流、取消一个会话不影响其他会话均验证通过。注：平台 client_max_session_concurrency=3，残留会话占满配额时报「同时执行的会话数已达上限」，等待释放后重试即可，非 SDK 缺陷 | 通过 |
| 3 | 工具接管、写操作审批、拒绝和超时 | `test_tool_approval.py` | 结果经 REST 回报；拒绝或超时形成失败结果 | **通过（2026-12-13）**：4/4 PASSED（131s，SSO 网关，client_type=desktop，Flow cc0d4d2f）——Hook 接管结果经 REST 回报、写工具审批后执行、拒绝形成失败结果、超时形成失败结果均验证通过 | 通过 |
| 4 | pause/attach/resume/retry/repeat | `test_execution_control.py` | 无意外新 run，无重复工具执行 | **通过（2026-12-03 真实平台复验，17.11 修复后）**：标准脚本 3/3 PASSED（532s，`logs/it-b4-r3.log`，SSO 网关、client_type=desktop、Flow cc0d4d2f）——resume 沿用原 run 且无重复工具执行、retry/repeat 各创建新 run、attach 纯回放不执行工具、同检查点并行 resume 第二次抛 SessionConflictError。17.11 定向复验 2/2 PASS（`logs/it-b4-1711-r1.log`，harness `/private/tmp/tyf_it/verify_1711.py`）：A 消费者回调内 pause()→服务端 pause_requested→检查点落地终态化 PAUSED（135s 处，3904 事件）→resume 同 run 续跑至 done；B 回调内 cancel()→cancel_requested→CANCELLED（2.8s），无死锁、无意外新 run。过程记录：r1 失败系 SSE 分块间隔超默认 30s HTTP 读超时（长综述输出慢，非 SDK 缺陷），r2 失败系 SSO 令牌 13 分钟跑程中过期（REST 401，非 SDK 缺陷）；联调 support 为此新增两个可选环境变量——`TAIYIFLOW_IT_HTTP_TIMEOUT`（放宽 HTTP 读超时，流级空闲仍由 watchdog 兜底）与 `TAIYIFLOW_IT_TOKEN_FILE`（动态令牌供应器，按请求读取热更新令牌文件，agent 与协同插件共用），默认行为不变。2026-12-02 Phase 19.3 追加核实项：恢复首帧 `client_mcp_servers` 快照回放已离线实施——attach/resume/retry/repeat/restart 首帧均含字段；后端离线读码证实 resume 从落库 origin_message 恢复绑定、忽略恢复首帧同名字段，attach 纯订阅不消费工具字段，需真实平台确认掩盖范围与 SDK 首帧字段无副作用（本次复验 attach/resume/retry/repeat 全链路无错误事件，未见首帧字段副作用）。**2026-12-13 标准脚本复验 3/3 PASSED（703s，SSO 网关，client_type=desktop，Flow cc0d4d2f）** | 通过（19.3 首帧字段掩盖范围核实仍待专项确认） |
| 5 | 协同任务接收、running/终态回报、断线重连与平台状态对账 | `test_collaboration.py` | 先回报 running 再执行；仅 pending 任务自动执行 | 待执行（2026-11-30 已修复协同 WS 握手 Bearer 头缺口并直连实测 connection.ready，任务闭环待执行。2026-12-01 17.9 取消终态确认改走协同 WS task.status（Java `0a75f3a` D-AI4-CANCEL，REST PATCH cancelled 后端 422），离线对照用例通过；真实取消契约闭环——Java R5 AI-4 场景 7/7、重复取消幂等、pending cancelled_before_dispatch——待使用方联调） | 待执行 |
| 6 | Worker 身份、认证换牌、审批审计、产物上传与重启恢复 | `test_worker_lifecycle.py` | 认证换牌最多重试一次；恢复不重放已完成任务 | 待执行 | 待执行 |
| 7 | （Phase 11）真实 Flow 上验证首帧新默认值字段实际生效（后端 extra="allow" 不报错，须以行为验证）；项目指令注入与桌面端同工作区行为一致 | `test_request_defaults.py` | 字段不报错且以行为验证；指令注入与桌面端一致 | **通过（2026-12-13）**：3/3 PASSED（41s，SSO 网关，client_type=desktop，Flow cc0d4d2f）——首帧默认字段（agent_auto_loop_enabled=false、image_generation_enabled=true、reasoning=false、client_type=desktop）均被后端接受；图像生成留空字段不报错；项目指令注入与桌面端一致 | 通过 |
| 8 | （Phase 11）平台通知投递与已读同步、跨实例 agent_loop.resume 通知与接管、媒体 29/59min 与子任务 1h 长工具不误判断流、死信平台对账闭环 | `test_notifications.py` | 首个流事件后回执；长工具不被 watchdog 误判；死信按三裁决分类 | **部分通过（2026-12-13）**：1/3 PASSED + 2 SKIPPED（SSO 网关，client_type=desktop，Flow cc0d4d2f）——通知已读同步与死信对账通过；协同 WS 推送通知需操作者配合（TAIYIFLOW_IT_NOTIFICATION_WAIT）、跨实例 resume 需另一实例 client_id（TAIYIFLOW_IT_RESUME_CLIENT_ID），均正常跳过 | 部分通过（2 项需专用环境） |
| 9 | （Phase 11）高危命令矩阵与 opaque 策略、细粒度权限规则、并行恢复与租约；detached 远程子任务平台续跑与对账、白板开关联动、Electron schema 参数生成对照 | `test_permissions_subtasks.py` | 高危命令被拒绝；同一 checkpoint 不并行重入；detached 创建后立即返回且平台续跑 | 待执行 | 待执行 |
| 10 | （Phase 11）配额/积分预检、会话并发守卫、Dashserv 网关 401 矩阵与健康探针 | `test_quotas_probes.py` | 配额按服务端值合并；401 矩阵符合 docs/deployment.md；探针需登录态（匿名访问被网关拦截为 302/401，2026-12-14 联调证实，SDK 已改鉴权调用） | **部分通过（2026-12-14）**：探针匿名拦截与 version 401 矩阵验证通过；`max_parallelism_subtask=0` 合法禁用值断言已放宽（FINDINGS V.2/U.2） | 待执行 |
| 11 | （Phase 12）授权到期/未生效的 REST 403、对话 WS license_expired+4003、协同终端超限拒绝的识别与运维处置；确认授权拒绝不触发重试或恢复 start | `test_license_rejection.py` | 三类拒绝识别为授权类异常或 `ApiError(403)`，且不触发重试、换牌或恢复 start | **部分通过（2026-12-13）**：1/4 PASSED + 3 SKIPPED（SSO 网关，client_type=desktop，Flow cc0d4d2f）——license 摘要预检通过（`get_service_config().license()` 正常返回）；授权到期 REST 403、对话 WS license_expired+4003、协同终端超限拒绝需专用环境（TAIYIFLOW_IT_LICENSE_EXPIRED_BASE_URL / TAIYIFLOW_IT_LICENSE_TERMINAL_BASE_URL），均正常跳过。**修复记录**：`test_license_summary_precheck` 原访问 `ServiceConfig.license` 缺少方法调用括号 `()`，获取到方法对象而非 `LicenseSummary` 实例，已修复为 `.license()` | 部分通过（3 项需专用环境） |
| 12 | 媒体 Flow：文档/图片理解 | `test_media_understanding.py` | 上传与理解结果正常返回 | 待执行 | 待执行 |
| 13 | 浏览器：Chromium 基础操作 | `test_browser_tools.py` | 导航、读取与截图可用；网络策略生效 | 待执行 | 待执行 |
| 14 | Streamable HTTP MCP | `test_mcp_http.py` | initialize 单次执行，工具调用与取消不重放 | 待执行 | 待执行 |
| 15 | （Phase 17）工具挂起回报 ack、SUSPENDED 终态、waiting 查询、登录态回填 ready、恢复续跑不重复执行；驳回 comment 校验 | `test_tool_suspend.py` | 挂起载荷含 suspend；会话 SUSPENDED 而非 DONE；回填后 ready=true；恢复不重执行工具 | 待执行（2026-11-30 Java TS-E 联调发现后端缺陷：start 流式路径后台锁释放链 `_safe_release_session_lock → release_chat_session_execution_if_needed → release_session_execution` 不读检查点，SUSPEND 冻结后无条件写 `run_status=completed`，attach 立即收到 close `{run_finished:true}`、resume 前置校验失败。已在后端仓修复：释放前按活跃检查点判定 `final_status`（`processing/process.py` `_safe_release_session_lock`、`session/utils.py` 增可选 `final_status` 参数），新增 3 个单测，`test_session_execution_lease.py` 12 passed、`test_chat_session_execution.py` 18 passed、相关调用方 73 passed；SDK 两侧无需改动。2026-11-30 后端重启加载修复后，Java TS-E harness 复验通过：TS-1 冻结 WAITING、TS-2 回填→ready→resume→DONE 且结果进上下文、TS-4 会签、TS-5 超时、TS-6 幂等、TS-8 在途工具全 PASS（详见 Java 仓计划 TS-E 真实验收记录）；另修复空 chunk 重试误伤 tool_suspend 冻结路径（`AgentLoopToolSuspendFrozenError` 专用信号，openai_wrapper 两处冻结出口 raise、process 捕获不发 error、resume_wrapper_checkpoint 置 suspended 防误标 failed）。本行 Python `test_tool_suspend.py` 闭环仍待执行；TS-3/TS-7 外部令牌通道被本机 Kong ssoauth 拦截（anonymous=false），待网关豁免配置后联调。**2026-11-30 深夜网关 JWT+结果令牌完整闭环已验证通过（12/12 PASS，临时 harness `/tmp/tyf_ts/gw_token_loop.py`，session fb02bad8）**：外部回填走 BUILD.yaml 后台 JWT 路由 `/taiyi/backend/api/v1/external/agent-loop/tool-results`（非 ssoauth 的 composer 路由，无需网关豁免）；网关 JWT 用 ingress 管理员 RSA 私钥现签 RS256（iss=gatewayadmin，exp≤300s，3600s 被网关拒「超过最大允许范围」）；后端已修复结果令牌分支跳过服务账号解析（`external_tool_results.py`，Dashserv 9088 不可达不影响令牌回填，35 单测通过）。闭环证据：协同 WS 在线注册→takeover 声明 result_token/correlation_id→SUSPENDED→waiting 查询一致→错误令牌 401 result_token_invalid→正确令牌 200 ready=true→同 submission_id 幂等 changed=false→SDK resume 续跑 30 事件、工具不重复执行、会话 done、回填结果进上下文。环境前置：该 Flow 仅支持 client_type=desktop；client_tool 派发依赖协同 WS 在线注册（Python 须启动 CollaborationPlugin，对齐 Java enableCollaboration()）；SSO 令牌时效短需现取。服务账号分支（x-app-id→Dashserv）仍待网关环境联调。**同日 Python 标准脚本 `test_tool_suspend.py` 2/2 PASSED（19.73s，经 SSO 网关，client_type=desktop）**：登录态回填→ready→resume 续跑不重复执行、驳回 comment 校验均通过；脚本已补协同 WS 前置（support.start_collaboration，对齐 Java enableCollaboration()）并修正 resume 协程 await。**2026-12-01 SDK 封装通道复验 14/14 PASS（Phase 17.6，Q16=A，session 508eed6f，harness `/tmp/tyf_ts/sdk_external_verify.py`，日志 `logs/sdk-external-r2.log`）**：外部回填全部经 `agent.external_tool_results.submit_with_result_token(...)`（非裸 httpx），agent 走 composer SSO 路由 + `external_base_url` 指向后台 JWT 路由 + `external_credential` 网关 JWT 供应器（本次复验发现原门面固定用 agent base_url 无法表达双路由组合，补 `external_base_url` 参数与 1 个单测）。闭环证据：协同 WS 在线→SUSPENDED→waiting/correlation_id 一致→SDK 通道错误令牌 ApiError 401 result_token_invalid（异常文本不含令牌）→正确令牌 ready=true changed=true→幂等重放 changed=false→同 id 异内容 ApiError 409 agent_loop_submit_rejected→resume 续跑 21 事件、工具不重复执行、会话 done、回填结果进上下文→无凭证 ConfigurationError 快速失败。**同日服务账号分支闭环复验 14/14 PASS（session 543c2185，harness `/tmp/tyf_ts/sdk_svc_verify.py`，日志 `logs/sdk-svc-r3.log`）**：经用户确认方案 A，在 Dashserv 新建专用 consumer 夹具 `tyfsvc`（app_code=taiyicomposer，与 flow 归属匹配）与 `tyfsvc2`（app_code=test，异应用负例），RS256 公钥同 gateway_admin_key.pem，测完保留供复验。链路事实：网关 jwtauth 验签后注入 `X-App-ID=consumer.username`（客户端伪造头无效，探针证实）；后端经 Dashserv `getConsumerByUsernameOrId` 取 app_code，再走 xeai 功能节点 + 内部 app 表校验（`get_enabled_app_by_code`）；JWT iss 必须用 consumer 凭证 key（jwtauth_secrets.key），非 username。Dashserv 创建 consumer 须先 `POST /consumer_id` 预生成 id 再 `POST /consumers`（缺 id 500）。闭环证据：挂起声明不带 result_token→SUSPENDED→waiting 一致→异应用 tyfsvc2 ApiError 403 tool_call_forbidden→无 app_code（gatewayadmin）401「服务账号或关联应用无效」→tyfsvc `submit_as_service_account`（无 X-Taiyi-Result-Token 头）ready=true→幂等 changed=false→同 id 异内容 409 agent_loop_submit_rejected→resume 续跑 22 事件、工具不重复执行、会话 done、回填结果进上下文→无凭证 ConfigurationError 快速失败。负例另证：无凭证请求被网关 jwtauth 401 拦截（不达后端）。执行注意：root 账号 client_max_session_concurrency=3，本机其他测试进程（r5-b3 系列）占用配额时 chat 报「同时执行的会话数已达上限」，等待释放后重试即可，非 SDK 缺陷。**2026-12-13 标准脚本复验 2/2 PASSED（26s，SSO 网关，client_type=desktop，Flow cc0d4d2f）**：挂起回填恢复往返与拒绝需评论均通过 | 部分通过（网关 JWT+结果令牌闭环 12/12 PASS；SDK 封装通道复验 14/14 PASS；服务账号分支闭环复验 14/14 PASS（均 2026-12-01）；Python 登录态标准脚本 2/2 PASSED（2026-11-30 首次 + 2026-12-13 复验）；Worker 冻结/收养/detach 路径待联调（17.7）） |

| 16 | （Phase 20）Schedule 创建路由派发目标（client_type/client_id/device_id 受信覆盖，任务派往 SDK 而非 desktop）、command 模式经 shell 工具链执行、ask/plan 路由与 metadata.reasoning/model 生效、timeout_seconds 预算与 timeout 终态回报、断连阶梯恢复（10 轮/查询失败不计轮/延长等待/放弃不 cancel）、summary 面板展示与 duration_ms、新会话标题 | `test_schedule_tools.py` / `test_schedule_execution.py` / `test_schedule_recovery.py` | 平台派发目标为 SDK 路由；command 白名单/守卫生效；超时回报 status=timeout；断连后凭 network 检查点续跑不重发提示词；面板 summary 非空 | 待执行 | 待执行 |
| 17 | （Phase 24）schedule 终态 WS 回报五种状态、WS 失败后待就绪补传 | `test_schedule_execution.py` | 五种终态均经协同 WS 回报且后端接受；WS 不可达期间不落 REST、不重执行 | 待执行 | 待执行 |
| 18 | （Phase 24）服务端优雅停机：冻结事件、关闭带 `run_finished:true`、关闭码 1012、恢复续跑 | `test_execution_control.py` | 冻结后会话落断连而非成功；重连后凭 network 检查点续跑且无重复工具执行 | 待执行 | 待执行 |
| 19 | （Phase 24）任务执行中断连，重连后继续并成功 | `test_collaboration.py` | 任务保持 RUNNING，重连后完成并回报一次终态 | 待执行 | 待执行 |
| 20 | （Phase 24）定时任务取消（进行中、派发前到达、重复取消）与取消补投 | `test_schedule_execution.py` | 取消终态经 WS 回报 cancelled 并带 `cancel_request_id`；重复取消幂等 | 待执行 | 待执行 |
| 21 | （Phase 24）网关登录页（2xx 非 JSON）与 302 触发凭证失效重试 | `test_worker_lifecycle.py` | 返回认证错误语义；换牌成功后原请求成功 | 待执行 | 待执行 |
| 22 | （Phase 25）`tyac-` 接入凭证：握手 `client-type`、就绪 `principal_id` 注入对话请求、被踢出的凭证错误、principals 接口本地拒绝 | `test_worker_principal.py` | 握手类型为 `assistant`；请求首帧带正确 `principal_id`；principals 调用不发 HTTP | 待执行 | 待执行 |
| 23 | （Phase 25）todo 派发执行（附件、`child_session_id`、来源主体转发）、通知回调、task_result 对账、待办与知会 | `test_worker_principal.py` | todo 在子会话执行并回报终态；同账号来源主体转发 `actor_principal_id`；对账不一致只告警 | 待执行 | 待执行 |
| 24 | （Phase 27）`request_user_action` 挂起、用户确认后恢复、平台不支持时的降级提示；浏览器登录页探测命中后的提示 | `test_request_user_action.py`、`test_browser_login_gate.py` | 挂起调用进入待办并在用户确认后续跑、放弃后返回错误；`support_suspend=false` 时返回降级文案；真实登录页 navigate 后结果带提示 | 待执行 | 待执行 |
| 25 | （Phase 26）协同握手 `device-name` 被平台接受、就绪超时提示、工作区扫描审计（`file_operations`/`workspace_audit`） | `test_worker_auth.py`、`test_shell_workspace_audit.py` | 握手 query 带配置的 `device-name`；凭证错误时就绪超时带状态码摘要；真实工作区下解释器命令返回产物变更且不完整扫描被标记 | 待执行 | 待执行 |
| 26 | （2026-12-12 resume 竞态修复）平台恢复通知早于冻结源流关闭、同一流上 waiting 后出现 ready 的 `tool_suspend` 检查点 | `test_worker_suspend_adopt.py`、`test_suspend_session.py` | 通知先到时任务在会话落定后续跑而不搁浅，120 秒内未落定则不回执、由平台重投；同流出现 ready 检查点后 run 正常结束、会话为 DONE；确认后端是否在同一流上发布 ready 检查点及其载荷是否带挂起 id 数组 | 待执行 | 待执行 |
| 27 | （2026-12-12 Java `61aa9e6` 跟进）网关登录重定向判定与 `login-path-patterns` | `test_worker_support_coverage.py` | 失效凭证下网关返回 302 且 `Location` 指向 `/login/index.html?...&token=...` 时恰好换牌一次、错误信息不含 token；后端自身的 307（斜杠规范化）保持 307 且不换牌；配置自定义登录路径后指向该路径的重定向按凭证失效处理 | 待执行 | 待执行 |
| 28 | （2026-12-12 Java `f85c875` 跟进）恢复通知回执 REST 优先与通知补投翻页 | `test_collaboration.py` | `POST /api/v1/run/checkpoints/{checkpoint_id}/resume-notification-ack` 由发起恢复的终端确认后平台停止重投，其他终端确认得 403；协同 WS 掉线期间回执仍可经 REST 送达且不被重复处理；离线未读通知超过 50 条时沿 `next_cursor` 补投到最新一条，超过 20 页的部分有告警 | 待执行 | 待执行 |
| 29 | （2026-12-12 Java `f85c875`/`8ec6e70` 跟进）cancelled 终态确认 REST feedback 优先 | `test_worker_tasks_coverage.py` | `POST /api/v1/agents/client/collaborations/{task_id}/feedback`（`event=status`、`status=cancelled`、`client_id`、`device_id`）后任务快照为 cancelled 且不再经 WS 重复发送；接口被拒或受理后快照未流转时回落 WS `task.status`；令牌过期时 401 触发一次换牌重试而不回落 WS | 待执行 | 待执行 |
| 30 | （2026-12-12 后端 `522a57cf6d` 跟进）重连通知补投只拉未回执（请求带 `unacked_only: true`）；专用联调用例尚未编写，执行前需在 `tests/integration/test_collaboration.py` 补充 | `test_collaboration.py` | 已回执但未读的通知不在 `notification.recent` 中返回，不再交给 `on_notification`；未回执的通知照常按最旧优先补投；连接不支持该字段的后端（`522a57cf6d` 之前）时请求被接受，补投结果与此前相同 | 待执行 | 待执行 |
| 31 | （2026-12-15 排队补投任务不执行）离线期间 `queue_until_online` 排队的协同任务，Worker 重新上线后 `tasks.recent` 回放 `pending` 快照 + `task.dispatch` 双帧 | `test_worker_tasks_coverage.py` | 派单 → 断连 → 重连后任务实际执行（`running`/`execute`/`success`），平台终态为 `success` 而非长期 `pending`；重复下发的更高版本 dispatch 仍被正确去重 | ✅ 2026-12-15 真实平台闭环（localhost SSO + `tyac-` assistant 凭证，Flow cc0d4d2f）：修复前 `prepare` 拒绝、任务永停 `pending`；修复后完整执行至 `success` | 已完成 |

联调通过前，对应阶段标记“待联调”，不得仅凭单元测试宣称完整兼容。

## 8. 风险与控制

| 风险 | 控制措施 |
|------|----------|
| Java 实现与后端协议漂移 | Phase 0 核查后端；端点/schema 改动同步契约 fixtures 与计划 |
| 异步 API 同时支持回调和迭代导致竞争消费 | 单一事件分发源，Hook 为观察者；Phase 1 冻结所有权与背压语义 |
| 断线重试重复执行工具或任务 | 平台状态为权威；不确定状态失败关闭；补偿只重传结果 |
| 文件、Shell、MCP 形成安全旁路 | 统一权限链；默认拒绝；路径/命令/env 测试；不依赖工作目录充当沙盒 |
| 凭证写入 URL、日志或普通状态目录 | 统一脱敏；独立加密凭证存储；测试扫描异常和日志 |
| 一次移植范围过大 | 按 M1–M4 闭环；各阶段独立验收，不以文件数量判断完成度 |
| 文档宣称超过实际能力 | README 标注当前状态；阶段完成后按实证更新，不预先勾选 |
| 联调发现协议偏差需回改代码 | 联调脚本独立于单元测试；偏差按本文档流程修复并更新阶段状态 |
| 构建产物夹带无关文件 | hatchling 默认打包未被根 `.gitignore` 排除的全部文件；13.3 显式排除，发布前在干净环境从 sdist 安装 |
| Windows 支持成本高 | 定位为实验性支持，文档标注差异，不进 CI 必过矩阵 |
| 可观测性引入额外依赖 | OTel 放可选 extra 且归 P3；核心包不引入 |
| 性能基准环境差异大 | 结果标注硬件、OS 与 Python 版本，只做趋势参考 |
| 发布流水线涉及 PyPI 凭证 | 使用 GitHub Actions secret，不写入仓库 |

## 9. 当前完成项与下一步

当前完成：

- 核查 Java SDK 的模块、公开接口、协议关键点、插件、Worker 与测试分布。
- 建立 Python 工程、协议模型、异常与四类 Hook。
- 完成 REST/WS/SSE、AUTO 协议解析、多会话事件流、背压、独立取消和资源管理。
- 提供最小、多会话、工具接管与执行控制示例；实现工具审批、Hook 链、REST 回报、File/Search/Shell 和后台进程管理。
- 实现执行控制、MANUAL/AUTO 对账恢复、幂等结果补偿、有界内存/文件 Outbox、损坏记录隔离及重启后的检查点结果补传。
- 完成 Session/Skill/Memory/Config/File/Schedule/CollaborationTask/McpServer REST 客户端，统一鉴权、结构化错误与单操作最多一次 401 换牌重试。
- 完成 Streamable HTTP/stdio MCP、JSON-RPC 关联、工具注册、默认拒绝的 stdio 安全策略、帧与容量限制、取消和统一关闭。
- 完成可选协同连接、角色握手、ready/recent、心跳与退避重连、任务版本去重、pending-only 对账、cancel/release 和 SchedulePlugin。
- 完成 DigitalWorker、第三方身份 SPI、API Key/JWT/persistentToken 认证、AES-256-GCM 独立凭证存储、任务 running 门控与版本对账、平台/本地审批审计、受控子任务、共享 Outbox、Worker YAML 扩展加载、CLI 与嵌入示例。
- 按 Java `cb9b303..1a3fcfa` 完成默认 Flow、Flow Metadata/FlowRun、媒体理解、高价值工具、完整 SKILL 供应链路和可选 Chromium 浏览器；Worker tools 默认关闭并按 YAML 显式装配，新增 SKILL/浏览器示例。
- 此前 Python 3.11.18 与 3.13.7 各 175 个离线测试通过；本次缺陷修复后 Python 3.13.7 全量 179 个离线测试通过，Ruff、106 个文件格式检查、60 个源码文件 Mypy strict 通过。
- wheel 与 sdist 均构建成功；此前已在 Python 3.11.18 独立虚拟环境完成安装、包/BrowserSettings/Worker 导入和 Worker CLI 冒烟。README 已改为中文文档入口，VitePress 构建与浏览器实测通过，真实平台验收限制保持不变。
- 2026-11-21 完成 Phase 11–12 三方调研：Java `1a3fcfa..9f2ebf3`（AH–AL 五阶段 + 实施缺陷修复 §十二）、后端 `af3825849a..HEAD`（license 硬限制、包格式扩展，Agent 协议面稳定）、Electron 语义参照；逐项盘点 Python 差距并定案决策 P1–P4（第 10 节）。关键查实：Python capabilities 声明 notification.v1 但不处理入站事件（与 Java 修复前同源虚标）、client_type 硬编码 "cli"、审批超时返回 DENY 而非 timeout、无 watchdog/高危守卫/平台死信对账/租约恢复。
- 2026-11-21 按用户指令完成 11.1（AH）与 11.2（AI，A–E 五子批）离线实施：全量 297 个离线测试通过，Ruff/Mypy strict 门禁绿；11.2 验证记录与 Java 刻意偏差见对应小节。
- 2026-11-21–22 按用户指令完成 11.3（AJ）、11.4（AK）、11.5（AL）离线实施：全量 549 个离线测试通过，Ruff check/format（135 文件）与 70 个源码文件 Mypy strict 门禁绿；各批验证记录与文档化偏差见对应小节。
- 2026-11-22 按用户指令完成 Phase 12（license 授权硬限制适配）离线实施：全量 560 个离线测试通过，Ruff check/format（136 文件）与 70 个源码文件 Mypy strict 门禁绿；wheel 与 sdist 构建成功并在 Python 3.11 干净虚拟环境安装冒烟通过（包导入、license 新导出、Worker CLI）。验证记录与偏差见 Phase 12 小节。
- 2026-11-22 提交 `1a3c48a` 按 D4 将 Python 下界与工具链目标升为 3.12（仅 `pyproject.toml`）。此前各阶段的 Python 3.11.18 验证记录保留为历史事实，3.11 不再受支持。
- 2026-11-24 完成计划闭环核查与决策 Q1–Q12 定案（第 11 节），工程化缺口修复作为 Phase 13–16 并入本文档。核查确认：Ruff 门禁因 py312 目标报 23 项；`dist/` 产物早于 D4、元数据仍为 `>=3.11`；sdist 夹带 `docs/node_modules`。同日复跑：Python 3.13.7 与 3.12.13 各 560 个离线测试通过，Mypy strict 70 个源码文件通过，含分支覆盖率 82%。
- 2026-11-24 按用户指令（范围「Phase 13+14 含 CI」）完成 13.1–13.5 与 14.1–14.4 离线实施，均未提交：Python 3.13.7 与 3.12.13 各 573 个离线测试通过、1 个跳过（未安装 browser extra），38 个联调用例默认不选中；Ruff check 全绿、`ruff format --check` 168 个文件通过、`mypy src` 72 个源码文件与 `mypy examples` 12 个文件通过，含分支覆盖率 82.13%；wheel 与 sdist 重建并在 Python 3.12 干净环境安装冒烟通过；文档站点构建无死链；容器构建与平台不可达场景的启停冒烟通过。验证记录、偏差与审计结论见 Phase 13、14 各小节。
- 2026-11-29 按用户指令完成 Phase 15（15.1–15.5）离线实施与本地验证：全量 787 passed / 35 skipped、覆盖率 85%、Ruff 与 Mypy strict 全绿、pdoc + VitePress 构建无死链；`make bench` 四个基准脚本实际运行并记录基线（过程中发现并修复 Outbox O(n²) 记账缺陷），`make stress` 7 个 slow 长稳用例通过且默认 pytest 与 CI 排除。
- 2026-11-29 按用户指令（决策 Q13，方案 B）完成 14.3 审计定向加固四批次离线实施：M3+L5（redact 扩展 + 换牌异常链切断 + `RedactingFormatter`）、M4（指令目录符号链接）、L1（凭证权限告警）、L6（`list_files` lstat）；新增 36 用例，全量 836 passed / 47 deselected，Ruff/Mypy strict 全绿；SECURITY.md 边界声明扩为 12 条，H1/M2 跨 SDK 对齐提案已提交 Java 仓（2026-11-29，`377dfac`）。2026-11-29 用户确认 D1/D2/D3 按推荐 A/A/A 定案，Python 已按 P4 模式先行跟随实施 H1/M2（READONLY 白名单化 + 守卫间接执行补盲，全量 892 passed 门禁全绿）；Java 侧已于 `ee3571a` 落地，2026-12-02 逐项核对语义一致（Electron M2 守卫补盲已于同日在 Electron 仓完成离线实施与验证，见第 9 节「跨 SDK 对齐收尾」）。实施与验证记录见 14.3 小节。
- 2026-11-29 按用户指令完成 16.6（OpenTelemetry）离线实施与本地验证：新增 `taiyiagent.otel` 与 `otel` extra、五类 span 与四个 metric 布线、`tests/unit/test_otel.py` 18 用例、`docs/observability.md` 与相关文档同步；全量 800 passed / 47 deselected（40 integration + 7 slow），Ruff check/format 全绿、Mypy strict 75 个源码文件通过、VitePress 构建无死链。核心包不依赖 OpenTelemetry，包根导出保持 147 项。验证记录与边界见 16.6 小节。
- 2026-11-30 联调排查发现并修复协同 WS 握手鉴权缺口（对齐 Java R5 修复）：真实后端直连探针复现「WS 握手成功但收不到 connection.ready、约 15s 后关闭」，定位为生产网关/直连身份解析不识别 `__TOKEN__` query，而 Python 协同 WS 仅带 query 未带 `Authorization: Bearer` 头（Java `CollaborationPlugin` R5 已修，Python 漏跟随）。修复：`_run()` 每次连接/重连取一次令牌快照，URL query 与 Bearer 头共用（`credential_headers` 显式 Authorization 优先）；对话 WS 维持 query-only（与 Java StreamClient 一致）。验证：全量 931 passed、Ruff/Mypy 全绿；修复后 SDK 直连真实后端（127.0.0.1:7860，credential_headers 提供身份头）实测收到 connection.ready。另查实直连后端时协同 WS 身份解析只读凭证头（`get_websocket_loginuser` 不消费 `__TOKEN__`），docs/deployment.md 已补直连场景必须提供 `credential_headers` 的说明。经网关的 Bearer 头行为待使用方按 7.2 #5/#10 联调确认。（2026-12-03 后续：`__TOKEN__` query 已按 Phase 23 双侧移除，本段「query 保留/query-only」为当时历史事实。）
- 2026-12-03 按用户指令完成 Phase 23（Java 同日 WS 认证变更跟随）离线实施：对话 WS 与协同 WS 握手移除 `__TOKEN__` query，统一 `Authorization: Bearer` 头（网关与后端均无 query 消费点，「直连兼容」理由经核实不成立）；每次连接动态取最新令牌、显式 Authorization 优先、空令牌跳过，协同握手其余 query 与脱敏链不变。门禁 1170 passed / 49 deselected、Ruff/Mypy 全绿；文档五处同步。真实握手随 7.2 #1/#5/#10 顺带核实。

- 2026-12-11 按用户指令（Q26–Q29 定案 A/A/A/A）完成 Phase 24（可靠性与现网契约修复，D1–D6、G1–G5）离线实施与本地验证：24.1 schedule WS 封套与 WS 优先回报、24.2 补投偏移量分页、24.3 断连保持运行、24.4 GS 冻结识别（含关闭码 1012）、24.5 登录页防御（2xx 非 JSON 与 302）、24.6 定时任务取消与取消补投、24.7 默认 flow 回填（2026-12-11 更正为与 Java 一致：未配置即失败，`SERVER_DEFAULT` 哨兵才解析 `/config`）；全量 1242 passed / 49 deselected，Ruff check 全绿、format 218 文件通过、Mypy strict 77 源码文件通过；均未提交。`TaskReporter.timeout()` 签名为破坏性变更，迁移指引见 CHANGELOG。Python 相对 Java 的差异：分页 50 页上限、断连等待 300 秒上限（Java 均不设上限）；缺 `flow_id` 时未显式配置也回退 `/config`（Java 需 `SERVER_DEFAULT` 哨兵）。文档同步 CHANGELOG、docs/collaboration.md、digital-worker.md、execution-control.md、protocol.md、troubleshooting.md、deploy/worker.yml 与 AGENTS.md 状态段；真实平台行为登记 7.2 #17–#21，待执行。分项记录见 002 第 9 节。
- 2026-12-13 真实平台联调验收（SSO 网关，client_type=desktop，Flow cc0d4d2f）：7.2 表 #1–#4、#7–#8、#11、#15 共 8 行回填结果。20 个用例通过、5 个因缺少专用环境正常跳过、0 个失败。修复 `test_license_rejection.py` 的 `ServiceConfig.license` 方法调用缺少括号 `()` 的缺陷（获取到方法对象而非 `LicenseSummary` 实例）。联调 support 新增 `direct_credential_headers()` 支持直连后端联调（`TAIYIFLOW_IT_CREDENTIAL_HEADERS` 环境变量）。全量回归 1608 passed / 49 deselected、Ruff/Mypy 全绿。详见 7.2 表各行记录。

下一步（2026-12-11 更新）：

- **Phase 24–28（上游对齐 2026-12 批次）**：全部离线完成（2026-12-11）。真实平台行为由使用方按 7.2 #17–#25 联调并回填。

- **真实联调与验收**：由使用方按第 7.2 节执行真实环境联调并回填记录表——#1–#4、#7–#8、#11、#15 已于 2026-12-13 回填（20 通过 / 5 跳过 / 0 失败）；#10 已于 2026-12-14 部分回填（探针匿名拦截与 version 401 矩阵验证通过，`max_parallelism_subtask=0` 断言放宽，见 FINDINGS V.2）；#5–#6、#9、#12–#14 待执行；#15 剩余 17.7 Worker 冻结/收养/detach 路径、17.8 attach→resume 冻结快照闭环、17.9 取消契约闭环与 17.10 detached 对账（归 #9）；另含 Worker 容器接入真实平台后的 drain 与恢复、systemd 实机与 compose 实际启动。
- **跨 SDK 对齐收尾**：H1/M2 Java 侧已落地（`ee3571a`）并于 2026-12-02 核对语义一致（见 14.3）；D-AI2-CONSUMED 双侧实施完成（Java `1db654b`，见 17.8 补丁记录）；Electron `security.js` 的 M2 守卫补盲已于 2026-12-02 在 Electron 仓完成离线实施与验证（`indirectExecutionMessage` 新增 find `-exec/-execdir/-ok/-okdir/-delete` DENY 矩阵与 git `-c/--config-env` 可执行键注入拦截，并修复既有 eval/env -S 嵌套递归未接线与 `guardDangerousCommand` 误传 preview 为 depth 的缺陷；security-approval 281 用例、agent-runtime+electron 回归 1735 passed、ESLint 全绿，未提交），三端 H1/M2 语义对齐闭环。同日完成 Electron 补盲后的 Python↔Electron 逐项读码复核（守卫实现实际位于 `src-electron/agent-runtime/security.js`），确认 Python 无需改动，两处表面差异（结构化 args 分析、guardLoaderEnv）核实为合理偏差并登记 18.2 接线提醒，核对日期与证据见 14.3「H1/M2 三端核对复核（2026-12-02）」。
- **待决策/后续项**：~~14.1 的暂停状态覆盖问题（`_connection_ready→online()` 覆盖 PAUSED）仍待决策~~ → **Phase 22 收口（2026-12-02 Q24=A/Q25=A 定案，✅ 离线完成：1165 passed、Ruff/Mypy 全绿；Python 先行修复，Java 已于 2026-12-03 定案 D1/D2=A 并实施，双侧闭环）**；L1 凭证密文 AAD 绑定（涉及格式迁移）登记为后续项。
- **Worker 暂停覆盖修复（Phase 22，✅ 离线完成）**：Phase 21 提交（`2311aba`）后盘点三仓无新增待复刻项，收口 14.1 遗留缺陷——`WorkerRuntime` 显式 `paused` 标志 + `online()` 守卫 + `resume()` 方法 + 只读属性（Q24=A/Q25=A），显式暂停跨重连保持、仅 `resume()` 解除，对账/恢复轮不受影响；Java `WorkerRuntime.online()` 与任务完成回调两处同源缺陷已合并 21.1 四字段缺口提交 Java 仓提案 `c136cf1`（2026-12-02；Java 2026-12-03 定案 A/A/A 并实施，全仓 954 tests BUILD SUCCESS，双侧闭环）。门禁 1165 passed、Ruff/Mypy 全绿；真实重连场景随 7.2 #10/#13 顺带核实。
- **三端 2026-12-02 增量对齐（Phase 19，✅ 离线完成）**：Phase 18 提交（`d4c1589`）后对三仓最新提交（Java `cee51a3`/`d83c3f8`、Electron `ff1c50e2`、后端 `f1ad807588` 等）盘点，登记 4 项真实差距——19.1 M2 git 注入矩阵扩充（P1，✅ 2026-12-02 完成：17 固定键 + 三段前缀 + 8 子键族 + `--config-env` fromEnv 直拒，Java 已于 `a80fcd2` 自行跟随 Electron 同语义落地，无需另提提案，三端闭环）、19.2 媒体 validation 阶段结构化收口（P1，✅ 2026-12-02 完成：Java `cee51a3` D-MEDIA-VALIDATION 对齐，前置错误纳入 failed_stage=validation、`validate_files` 批量预检零上传、document() 同步收口，包根导出 `validate_files`）、19.3 恢复请求 client_mcp_servers 回填（P2，✅ 2026-12-02 完成：RunContext 深拷贝快照 + attach/resume/retry/repeat/restart 五路径回放，后端离线核实 resume 从 origin_message 恢复绑定、恢复首帧字段被忽略——本项为协议完整性对齐，真实行为核实项登记 7.2 #4）、19.4 FlowAdapter 定制钩子（P2，✅ 2026-12-02 完成：`TaiyiAgent(flow_adapter=...)` 同步回调 `Callable[[ChatRequest], ChatRequest | None]`，chat/retry/repeat/安全 restart 四路径在 defaults 之后、身份装配之前定制，attach/resume 不经过；返回替换对象 session 重固定，非法返回抛 ConfigurationError；1116 passed）。第二组后端新能力 Q22（resume 换模）/Q23（通知中心扩展）已于 2026-12-02 定案 B/B（第 14 节）。已核对无需改动项清单见 Phase 19 小节。
- **Schedule 链路对齐（Phase 20，✅ 离线完成）**：跟随 Java `a78c9c8`（S-1~S-4 创建侧）与 `ce58518`（S-1~S-13/G-1~G-3 差距审查报告），用户定案范围 B（创建+执行全量）、路由来源 A（TaiyiAgent 复用自身身份）、command 模式 A（复用 shell 工具链边界）。20.1/20.2 创建侧（metadata 收敛/快照/读合并写/ScheduleRoute/兜底与互斥清理）、20.3 执行侧 metadata 消费与 request_mode 路由、20.4 timeout 预算与独立 TIMEOUT 终态（`TaskReporter.timeout()` SPI 破坏性新增）、20.5 split 分段 summary/duration_ms/会话标题、20.6 断连 10 轮阶梯恢复全部落地；G-1/G-2 已由 19.1 覆盖无需重复。门禁 1161 passed、Ruff/Mypy 全绿；真实联调登记 7.2 #16。
- **后端契约跟进（Phase 21，✅ 离线完成）**：Phase 20 提交（`7ba0efa`）后盘点三仓——Java HEAD `ce58518`（已对齐）、Electron HEAD `1d47ec7e`（通知 UI，Q23=B 不纳入）、后端新增 `839f34b7ed`（挂起调用展示字段）与 `68944120f6`/`038224f83d`（agentbot 改名/desktop 终端拆分）。21.1 `WaitingToolCall` 增 `session_title`/`requester_user_id`/`requester_name`/`requester_kind` 四个可空字段（`requester_kind` 字符串前向兼容；Java `SuspendedToolCall` 未建模，Python 先行，已合并 Phase 22 缺陷提交 Java 仓提案 `c136cf1`，2026-12-02；Java 2026-12-03 定案 D3=A 并实施）；resolved 列表按 Q23=B 口径不纳入。21.2 主体口径核查结论无需代码改动（client_type Literal 与后端一致、WS 握手与 Java 同构、principals() 透传天然兼容、todo 仅策略面），docs/collaboration.md 注记。门禁 1162 passed、Ruff/Mypy 全绿；展示字段随 7.2 #15 顺带核实。
- **Electron 工具契约差距（Phase 18，✅ 2026-12-02 离线完成）**：Q17–Q21 已按推荐定案（A/B/A/B/B）——18.1 read_file 编码/按行/二进制识别、18.2 shell_exec 结构化 args/env/stdin/按调用 timeout（含 Q19=A task_delete/task_cleanup 语义分离、gate 结构化分析接线与 guardLoaderEnv 移植）、18.3 SKILL skill_dir>slug>name 三级标识 + overwrite + 友好名 slug 推导 + upload 元数据、18.4 write_file mode 与 file_edit prefetched_read/retry_hint 均完成离线实施与本地验证（全量 1037+6 passed、Ruff/Mypy 全绿）；18.5 MCP SSE 型与管理面不纳入（Q20=B）、18.6 负载节流暂缓（Q21=B），口径已登记 docs/mcp.md。rawCommand 不引入（Q18=B，shell=True 安全底线）。文档同步 docs/plugins.md、docs/skills.md、CHANGELOG。
- **发布**：0.1.0 发布待用户指令（`scripts/release.sh --upload` 未执行；PyPI 发布需仓库变量 `PUBLISH_TO_PYPI`、`PYPI_API_TOKEN` secret 与 `pypi` environment）；`build.yml` 尚无 tag 触发运行。
- **CI 状态**：已完成实际运行核对（见 14.2 验证记录）——最新提交 `6929c97` 的 CI 与 docs 工作流均 success；`7e3283c` 一次 CI failure 系 macOS 3.13 单作业 cancelled，非代码缺陷。

Phase 13–16 与 Phase 17（17.1–17.10）离线实施均已完成并提交；Phase 0–12 离线实施已完成，但目标部署平台与真实环境验收未完成，联调通过前保持“待联调”，不宣称完整发布验收完成。联调发现问题时按批次修复并同步本文档状态。

## 10. Phase 11–12 审查决策点（2026-11-21 定案）

继承 Java 对齐计划决策点 10–16（2026-11-21 Java 侧逐项定案，采纳建议默认值）：

- **P1（继承 Java 10–16，已定案：全部继承）**：auto-loop 默认关闭、按任务显式开启（Java 10）；watchdog idle 1200s（0=禁用）+ 工具期按注册工具最大时长 +60s 且 ≥31min 自动推导（Java 11）；notification.v1 最小 WS 事件集 + REST 兜底，禁止"声明而不处理"中间态（Java 12）；input_type/output_type 会话默认 chat/chat、构造参数可覆盖（Java 14）；文档工具按后端完整语义门控，Electron 只过滤图/音/视的行为不再作为对齐目标（Java 15/7）；AI 取消契约落地后于 AK 启用远程 detached，本地恒等待维持（Java 16）。
- **P2（client_type，已定案：改 device 默认 + 可配）**：Python 现硬编码 `"cli"`，改为 `device` 默认 + 构造参数/worker YAML 可配，对齐 Java 决策点 13；文档化服务端按 client_type 合并内置技能的影响；协同 WS client-type=text 有意不变。
- **P3（license 范围，已定案：纳入本轮 Phase 12）**：后端授权硬限制已上线，SDK 不识别会把授权错误当普通失败；Config license 字段 + 三类拒绝信号识别 + 不重试边界，Java 尚未适配，Python 按后端权威独立补齐。
- **P4（配置与偏差，已定案：两层 + 跟随 Java）**：Java 三层配置映射为 Python 两层（构造参数 + worker YAML），不虚构 starter 等价层；Java 刻意严于 Electron 的加固项全部跟随——H3 高危守卫六类绕过加固、search_files glob 转义偏差、READONLY 浏览器写 DENY、/config 失败并发回落 -1 不限；偏差在文档逐项记录。search_files 纯 Python 实现不依赖 rg（对照 Java 纯 Java 实现）。

其他跟随 Java 的已记录偏差：relation_sessions 配置层 fail-fast 与会话 API 截断双轨；search_files has_more/total_matches 为窗口停数语义非全量精确值；不解析 .gitignore；release.push 收而不报；knowledge retry/parse-record 不封装；output_language 服务端无消费点不设字段（如需透传走 tweaks）；扫描 edit 归属过滤因 Python 无扫描补报链路不适用；OS 沙盒不伪装支持。

## 11. 工程化缺口修复决策点（2026-11-24 定案）

2026-11-23 全面审查形成的缺口修复计划（原独立草稿 `plans/002-gap-remediation.md`，未提交）经 2026-11-24 逐条核查后并入本文档 Phase 13–16。核查修正：Python 下界已由 D4 定案而非待确认；Worker 信号处理与 drain 超时已存在；含分支覆盖率为 82% 而非 78%；Java SDK 无 JSON fixture；Windows 已有部分分支兜底。以下决策均已拍板：

| 决策 | 议题 | 结论 |
|------|------|------|
| Q1 | Python 下界 | 3.12，按 D4（任务服务计划 2026-11-21 拍板，两仓下界统一）；文档统一为 3.12+，验证记录改为 3.12.13 与 3.13.7（13.1） |
| Q2 | Ruff 23 项（UP040/UP047） | 在 Ruff 配置中忽略这两条规则，不改源码（13.1） |
| Q3 | 仓库 License | MIT，跟随 `../taiyiflow-javasdk`（13.2） |
| Q4 | 计划结构 | 缺口修复并入本文档，不保留独立计划文件；AGENTS.md 仍只指向一份权威计划 |
| Q5 | 11.x 与 Phase 12 状态口径 | 统一为「待联调（离线实施与验证完成）」；「离线完成」与「待联调」同义（第 5 节词表） |
| Q6 | CI 测试矩阵 | Python 3.12 与 3.13，macOS 与 Ubuntu；不含 3.11（14.2） |
| Q7 | Windows 档位 | 实验性支持：文档标注差异，不进 CI 必过矩阵，不做专门改造（16.1） |
| Q8 | 工程化项优先级 | 发布流水线、CHANGELOG、CONTRIBUTING、issue/PR 模板整体归 P1（14.4） |
| Q9 | 可观测性范围 | JSON 日志辅助与 Worker `on_event` 留 P2（15.3）；OpenTelemetry 移至 P3（16.6） |
| Q10 | 联调检查清单与记录模板 | 并入第 7.2 节，每个脚本对应一项检查 |
| Q11 | sdist 夹带 `docs/node_modules` | 列为 P0（13.3） |
| Q12 | JSON 日志辅助函数模块名 | `taiyiagent/observability.py`，避免与标准库 `logging` 同名（15.3） |
| Q13 | 14.3 审计发现的加固范围（2026-11-29 定案，方案 B：定向加固，不破坏 Java 对齐） | 本轮只修「纯 Python 侧、不改协议与工具链语义、只会更严不会更宽」四项：M3+L5（`redact()` 扩展覆盖 `persistent_token=`/`access_token=`/JSON 键值/Basic/URL userinfo，`_exchange()` 不把原始 httpx 异常挂入异常链，`log.exception` 异常文本统一过 redact）、M4（指令目录解析改 resolve+containment，拒符号链接逃逸）、L1（凭证 load 检查权限位，宽于 0600 记 warning 不拒绝；AAD 涉及密文格式迁移，本轮不做，登记后续项）、L6 局部（`list_files` 改 `lstat`；TOCTOU 完整修复需 dirfd 级改造，收益不成比例，文档声明）。其余项（H1/M1/M2/M5/M6/L2/L3/L4）维持与 Java 一致并在 SECURITY.md 补齐边界声明；H1（READONLY 白名单化，Electron 已是白名单制而 Java/Python 为黑名单制）与 M2（高危守卫补 `find -exec`/`find -delete`/`git -c alias` 类，已离线实测确认漏拦）整理为跨 SDK 对齐提案（已于 2026-11-29 提交 Java 仓 `377dfac`，`.github/prompts/proposal-taiyiflowJavaSdk-cross-sdk-security-alignment.prompt.md`，决策点 D1/D2/D3）；D1/D2/D3 已于 2026-11-29 经用户确认按推荐 A/A/A 定案，Python 已按 P4 模式先行跟随实施（见 14.3 H1/M2 跟随记录），Java 已于 `ee3571a` 落地并于 2026-12-02 核对语义一致（Electron M2 同步待其仓库跟进）。14.1 的 PAUSED 被 `_connection_ready`→`online()` 覆盖问题不在本决策范围，仍待单独决策（已于 2026-12-02 由 Phase 22 按 Q24=A/Q25=A 收口） |
## 12. Phase 17 范围决策点（2026-11-29 定案）

| 编号 | 决策点 | 结论 |
|------|--------|------|
| Q14 | Phase 17 实施范围 | A：全量对齐 17.1–17.5（生产者 + 状态机 + 回填/查询/投票客户端 + waiting 对账 + Worker/文档收尾） |
| Q15 | Java `fc769db` 用户暂停检查点识别的 Python 同源缺口 | A：并入 17.2 一起修（close 三态区分的前置条件） |
| Q16 | 外部系统回填入口（`/external/agent-loop/tool-results`，x-app-id / X-Taiyi-Result-Token） | ~~B：不封装 SDK 客户端方法，仅在 docs/protocol.md 给出协议说明~~ → **A（2026-12-01 用户确认改案）**：封装 `ExternalToolResultClient` + `external_credential` 专用凭证供应器（对齐 Java `externalToolResults()` / `Builder.externalCredential`，见 17.6） |

## 13. Phase 18 范围决策点（2026-12-02 登记，同日按推荐定案）

| 编号 | 决策点 | 定案（2026-12-02 用户确认按推荐） | 说明 |
|------|--------|------|------|
| Q17 | Phase 18 实施范围 | **A：纳入 18.1–18.4**（read_file / shell_exec / SKILL 标识面 / write_file+file_edit），按 18.1→18.2→18.3→18.4 顺序分批实施 | 均为纯 Python 侧参数契约补齐，向后兼容，不改协议与工具链语义 |
| Q18 | shell_exec 是否引入 rawCommand（shell 模式） | **B：不引入** | 「不使用 shell=True」是核心安全约束（AGENTS.md/SECURITY.md）；管道/重定向需求由宿主自行组合或走 MCP；文档标注边界 |
| Q19 | task_delete 与 task_cleanup 语义分离 | **A：分离** | task_delete 仅删单个已结束任务（运行中拒绝），task_cleanup 批量清理；对齐 Electron 契约，消除模型跨端歧义 |
| Q20 | MCP legacy SSE 型与运行时管理工具 7 件套 | **B：均不纳入** | SSE 型生态已迁 Streamable HTTP；管理面属部署者配置权（构造参数/YAML），运行时 CRUD 涉及持久化与多实例一致性；docs/mcp.md 登记口径，存量需求出现时再立项 |
| Q21 | 负载感知节流（tool-throttle 等价） | **B：暂缓** | 登记后续项；Worker 长驻场景出现实际资源争抢时再评估，避免预设性扩展 |

## 14. Phase 19 范围决策点（2026-12-02 登记，Q22/Q23 已定案 B/B）

19.1–19.4 为已确认差距，直接按 Phase 19 实施（19.4 的回调签名实施时定案）；以下两项为后端新暴露能力，两侧 SDK 均未适配，属能力扩展而非缺陷。**2026-12-02 用户定案：Q22=B、Q23=B（均按推荐）**——resume 换模暂不纳入（登记后续项，出现使用诉求再评估）；通知中心扩展不纳入客户端面，边界口径已登记 docs/collaboration.md（2026-12-02 随 19.1 批落地），`read_sync` 观察回调不实施。

| 编号 | 决策点 | 推荐 | 说明 |
|------|--------|------|------|
| Q22 | resume 换模能力（后端 `f1ad807588`，2026-12-01） | **B：暂不纳入，登记后续项** | 后端检查点 `model_key` 不一致不再阻断恢复，且 `_restore_agent_loop_resume_model` 优先采用客户端传入模型——新暴露「resume 时换模型续跑」能力。Java/Python recovery 请求均不带 model，非缺陷。若纳入则给 `resume()` 加可选 model 参数（纯增量、向后兼容）；无实际使用诉求前避免预设性扩展。租约失败错误码归一（`agent_loop_checkpoint_expired`）Python 走 ApiError 结构化 code 透传，无需改动 |
| Q23 | 通知中心扩展（后端 `431014d673`/`4671696f6d` + Electron UI 系列） | **B：不纳入客户端面，仅登记边界；read_sync 观察回调可选** | `/recent` 增 offset/tab 分页、新增 `/counts`、`notification.read_sync` 跨终端已读同步事件、`notification_forbidden`/`notification_expired` 拆分错误码。主要服务桌面通知中心 UI，SDK 无 UI 面；Python `NotificationClient` 仅 recent(limit)+mark_read，协同插件不处理 `read_sync`（Java 同样落入 default 忽略，两侧一致）。推荐在 docs/collaboration.md 登记边界（与 18.5/18.6 同口径）；如需跨终端已读一致性可加纯观察回调（不改默认行为）；错误码拆分经 ApiError code 透传天然兼容，无需分支改动 |

## 15. Phase 22 范围决策点（2026-12-02 登记，同日按推荐定案 A/A）

| 编号 | 决策点 | 定案（2026-12-02 用户确认按推荐） | 说明 |
|------|--------|------|------|
| Q24 | 14.1 PAUSED 覆盖缺陷的修复方案 | **A：WorkerRuntime 增显式 paused 标志** | `online()` 遇 paused 保持 PAUSED 不接单，仅 `resume()`（及 start 前初始态）清除标志；重连对账（Outbox 补传/死信对账/断连恢复轮）照常执行。备选 B（仅在 `_connection_ready` 跳过 online）修不彻底——任务完成回调仍可能翻转状态；备选 C（维持 Java 一致仅文档声明）放弃修复。Java `WorkerRuntime.online()` 不判暂停 + 任务完成回调按 `acceptingTasks` 重算状态两处同源缺陷，Python 先行修复（P4 模式），跨 SDK 提案已于 2026-12-02 合并 21.1 四字段缺口提交 Java 仓 `c136cf1`（D-WORKER-PAUSE / D-SUSPEND-FIELDS；Java 2026-12-03 按用户定案 D1/D2/D3=A/A/A 实施，954 tests 全绿，双侧闭环） |
| Q25 | `WorkerRuntime.paused` 是否公开 | **A：公开只读属性** | 供健康探针/测试观察；`health_status()` 不新增字段（避免面板契约变化）。`DigitalWorker` 公开 API 不变 |
## 16. Phase 24–28 范围决策点（2026-12-11 登记，同日按推荐定案 A/A/A/A）

| 编号 | 决策点 | 定案（2026-12-11 用户确认按推荐） | 说明 |
|------|--------|------|------|
| Q26 | XD-A 工作区扫描审计是否跟随 | **A：全量跟随** | 推翻此前「Python 无扫描补报链路，不适用」的刻意偏差；Java 与 Electron 均已实现，三端 `shell_exec` schema 需一致。备选 B 维持偏差、C 仅声明面 |
| Q27 | `notification.read_sync` 是否改显式分支 | **A：跟随 Java（显式分支 + 去重日志）** | 推翻 Q23=B 中该项的口径，仍不暴露回调 |
| Q28 | AT 范围 | **A：与 Java 一致，只做申请类** | 会话终态的 attention 知会与 attention REST 面不纳入 |
| Q29 | todo 来源主体转发前的两步只读探针 | **A：跟随 Java** | 不转发会使 agentbot 之间派发的待办丢失来源主体；代价为每个符合条件的 todo 多两次只读请求 |
