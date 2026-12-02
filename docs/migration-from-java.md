# 从 Java SDK 迁移

本文面向已使用 TaiyiFlow Java SDK 的团队，说明迁移到 Python SDK（分发名 `taiyiflow-sdk`，导入名 `taiyiagent`）时的命名映射、API 差异、配置映射与常见陷阱。Python SDK 不是 Java 的逐行翻译：协议与可靠性语义对齐，公开 API 遵循 Python 惯例（`snake_case`、类型标注、原生 `asyncio`）。

## 运行模型差异

| 维度 | Java SDK | Python SDK |
|------|----------|------------|
| 并发模型 | 线程 + 阻塞调用 / 回调 | 单事件循环 `asyncio`，`async for` 消费事件 |
| 事件消费 | `chat()` 返回结果对象，`await()` 阻塞等待 | `chat()` 返回 `SessionStream` 异步迭代器，Hook 是同一流上的观察者 |
| 资源释放 | `shutdown()` | `await aclose()` 或 `async with`，幂等 |
| 配置层 | Builder / worker.yml / Spring starter 三层 | 构造参数 / worker YAML 两层，无 Spring 等价物 |
| Python 版本 | — | 3.12+ |

一个 `TaiyiAgent` 绑定一个 flow；多会话并行用 `asyncio` 任务并发迭代各自的流，不需要线程池。

## 命名映射

| Java | Python | 说明 |
|------|--------|------|
| `TaiyiAgent.builder()...build()` | `TaiyiAgent(...)` | 全 keyword-only 构造参数，构造时校验必填配置 |
| `newSession()` | `agent.session(session_id=None)` | 新建隔离会话，可指定 `session_id` |
| `chat(...)` | `session.chat(...)` | 返回 `SessionStream`，`async for` 消费 |
| `onStream()` | `agent.on_stream(hook)` | 流 Hook |
| `onToolExecution()` | `agent.on_tool(hook)` | 工具 Hook（before / takeover / after） |
| `onPermission()` | `agent.on_permission(hook)` | 权限 Hook |
| `onLifecycle()` | `agent.on_session(hook)` | 会话生命周期 Hook |
| `pause()` / `cancel()` | `await session.pause()` / `cancel()` | 服务端执行控制 |
| `attach()` / `resume()` | `await session.attach()` / `resume()` | 返回事件流；不主动创建新 run |
| `retry()` / `repeat()` | `await session.retry()` / `repeat()` | 返回事件流；明确创建新 run |
| `approve()` / `deny()` | `session.approve(call_id)` / `deny(call_id, reason=None)` | 同步方法，返回 `bool`；未知或重复回执返回 `False` |
| `interrupt()` | `await session.interrupt()` | 仅取消本地执行与流资源 |
| `await()` | `await session.wait(timeout=None)` | `await` 是 Python 关键字，方法名改为 `wait` |
| `shutdown()` | `await agent.aclose()` / `async with` | 幂等释放会话、插件、MCP 与传输资源 |
| `worker.start()` / `stop()` | `await worker.start()` / `aclose()` | 明确生命周期与资源所有权 |
| `flowAdapter(FlowAdapter)` | `TaiyiAgent(flow_adapter=...)` | 同步回调 `Callable[[ChatRequest], ChatRequest | None]`；新执行（chat/retry/repeat/安全 restart）出站前定制，attach/resume 不经过；返回 `None` 保留就地修改，返回 `ChatRequest` 替换请求 |

线上 JSON 字段与协议字符串保持原样（`input_value`、`session_id`、`run_id` 等）；只有 Python 属性名是 `snake_case`。

## 代码对照

### 最小流式对话

Java（示意）：

```java
TaiyiAgent agent = TaiyiAgent.builder()
    .baseUrl(baseUrl)
    .apiKey(apiKey)
    .flowId(flowId)
    .build();
AgentSession session = agent.newSession();
session.onStream(event -> {
    if (event.getMessageText() != null) System.out.print(event.getMessageText());
});
session.chat("你好，请介绍一下你自己");
session.await();
agent.shutdown();
```

Python：

```python
import asyncio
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


asyncio.run(main())
```

关键差异：Python 中事件流本身就是消费通道，不需要「先注册回调再阻塞等待」的两段式；`async with` 退出时自动 `aclose()`。如果事件由其他消费者驱动，可用 `await session.wait()` 等待会话结束。

### 工具接管与审批

Java 的 `onToolExecution` 拆分为 Python `ToolExecutionHook` 的三个观察点，链路顺序固定为 `Permission -> before -> takeover 或插件 -> after -> REST 回报`：

```python
from taiyiagent import TaiyiAgent, ToolCall, ToolResult, ToolExecutionHook


class AuditHook(ToolExecutionHook):
    async def before(self, session_id: str, call: ToolCall) -> ToolCall | None:
        return call  # 可修改；返回 None 拒绝

    async def takeover(self, session_id: str, call: ToolCall) -> ToolResult | None:
        return None  # 返回非 None 才接管执行

    async def after(self, session_id: str, call: ToolCall, result: ToolResult) -> ToolResult:
        return result  # 可观察或修改结果


agent = TaiyiAgent(base_url=..., api_key=...)
agent.on_tool(AuditHook())
```

裁决待审批工具与 Java 语义一致：`session.approve(call_id)` / `session.deny(call_id)` 返回 `bool`，未知或重复回执返回 `False`；ASK 超时或拒绝形成失败结果并经 REST 回报，不会静默丢弃。

### 数字员工

Java Worker 的启动/停止映射为 `start()` / `aclose()`；身份 SPI、审批通道、回报与对账语义一致：

```python
from taiyiagent.worker import DigitalWorker, WorkerAuth, WorkerIdentity

worker = DigitalWorker(
    base_url=base_url,
    auth=WorkerAuth.api_key(api_key),
    workspace="./worker-workspace",
    identity=WorkerIdentity(worker_id="worker-1", display_name="Python Worker"),
    identity_validator=my_validator,  # 使用方 SPI，必须提供
)
await worker.start()
...
await worker.aclose()
```

CLI 部署直接使用 `taiyiagent-worker --config worker.yml`，与 Java Worker 的 YAML 部署形态对应。

## 配置映射：三层 → 两层

Java 的 Builder、worker.yml、Spring starter 三层在 Python 中收敛为两层：

| Java 层 | Python 对应 |
|---------|-------------|
| Builder 链式配置 | `TaiyiAgent(...)` / `DigitalWorker(...)` keyword-only 构造参数 |
| worker.yml | `WorkerConfig.load(path)` + `taiyiagent-worker` CLI，键名 kebab-case |
| Spring Boot starter / application.yml | 无等价物；嵌入应用时在构造参数中传入自己的配置系统读出的值 |

同一配置项两层同时暴露，默认值与安全语义一致；安全相关项默认取更严格一侧。常用项对照：

| Java Builder（示意） | Python 构造参数 | worker.yml |
|----------------------|-----------------|------------|
| `baseUrl(...)` | `base_url` | `base-url` |
| `apiKey(...)` | `api_key` | `auth.token-secret`（环境变量名，不是密钥本身） |
| `flowId(...)` | `flow_id` | Flow 由任务派单决定 |
| `streamProtocol(...)` | `stream_protocol`（`auto`/`sse`/`websocket`） | — |
| `recoveryPolicy(...)` | `recovery_policy`（`manual`/`auto`） | `recovery-policy` |
| `permissionPolicy(...)` | `permission_policy`（`readonly`/`confirm`/`auto`） | `permission-policy` |
| `workspace(...)` | `workspace` | `workspace` |
| `allowedShellCommands(...)` | `allowed_shell_commands` | `tools.allowed-shell-commands` |
| `concurrency(...)` | `concurrency`（Worker） | `execution.concurrency` |
| `drainTimeout(...)` | `drain_timeout` | `execution.drain-timeout`（ISO 8601 时长，如 `PT30S`） |

注意 YAML 1.1 布尔陷阱：`image-generation` 等取值 `on`/`off` 必须加引号（`"on"`），否则被解析为布尔值。

## 异常层级差异

Java 异常按 Python 语义重组为 `TaiyiFlowError` 层级（完整树见 [API 参考](api.md#异常层级)）：

- REST 错误统一为 `ApiError`，保留 `status_code` 与结构化 `detail_code`；**不要按本地化错误文本分支**，这一点与 Java 侧的最佳实践一致。
- 授权硬限制新增 `LicenseError` 及子类 `LicenseExpiredError` / `LicenseTerminalLimitError`（`code` + `detail`），授权拒绝不触发重连、重试或恢复 start。
- 会话冲突独立为 `SessionConflictError`（WS 关闭码 4009）。
- 审批超时是 `ApprovalTimeoutError`（`ToolExecutionError` 子类），与工具执行失败区分。
- 恢复与回报失败归入 `RecoveryError`（`OutboxError`、`ReportConflictError`）。
- 异常消息默认脱敏 `__TOKEN__`、`Authorization: Bearer/Basic`、`api_key`、`access_token`、`persistent_token` 键值（含 JSON 形式）与 URL userinfo。

## 迁移陷阱

1. **`await()` → `wait()`**：`await` 是 Python 关键字。`await session.wait(timeout=None)` 返回 `bool`（是否在超时前结束），不返回对话结果；结果只能从事件流消费。
2. **`shutdown()` → `aclose()`**：`aclose()` 是协程，必须 `await`；推荐 `async with` 让异常路径也能释放资源。忘记 `await` 不会报错但资源不释放。
3. **不要阻塞事件循环**：Java 中习惯的阻塞调用（`time.sleep`、同步 IO、`requests`）会卡住整个循环，改用 `await asyncio.sleep`、`httpx.AsyncClient` 或 `asyncio.to_thread`。
4. **Hook 不是第二条消费通道**：Python 中 `chat()` 返回唯一事件流，Hook 只做观察/扩展。不要套用 Java「回调收文本、await 拿结果」的双通道心智模型。
5. **`approve`/`deny` 是同步方法**：返回 `bool` 而非抛异常；`False` 表示回执未知或重复，不是「拒绝成功」。
6. **恢复语义不变但入口是协程**：`attach`/`resume` 不创建新执行，`retry`/`repeat` 才创建新 run；默认 MANUAL，AUTO 的自动 start 有平台可达性与副作用不确定性守卫。迁移时不要为「让任务跑起来」把 `attach` 改成 `chat` 重发。
7. **工具结果只走 REST**：与 Java 一致，禁止经对话 WS 回传；未确认结果进入有界 Outbox，补传不重跑工具。
8. **异常分支用类型和 code**：`except ApiError as e: e.status_code / e.detail_code`，不要 `if "无效" in str(e)`。
9. **Worker 单实例约束不变**：同一 workerId 仅一个实例；Python 侧同样不提供主备/选举/fencing，跨进程恢复以平台状态为权威。
10. **凭证治理不变**：持久令牌只放独立加密凭证存储（`worker` extra 的 `EncryptedFileCredentialStore`），不进 workspace、普通 state、日志与异常。

## 功能覆盖对照

Python SDK 已按 Java 基线 `9f2ebf3`（AH–AL）完成功能对齐复刻，包括默认 Flow、媒体理解、SKILL 供应与同步、可选浏览器、受控子任务、license 硬限制适配。两处有意的协议差异（以后端为准，非缺陷）：

- 技能 ZIP 上传 multipart 字段为 `package_file`（后端 `agent_skill.py` 事实），不复制 Java 当前的 `file`。
- 后端不存在 Java `ScheduleClient.getRun()` 对应的路由，Python 不提供该伪能力，仅实现 runs 列表与 report。

真实平台行为验收状态见[质量验证与验收](verification.md)；离线测试通过不等于目标环境联调完成。

## 相关文档

- [快速开始](getting-started.md)
- [智能体与会话](agent-and-session.md)
- [数字员工](digital-worker.md)
- [API 参考](api.md)
- [故障排查](troubleshooting.md)