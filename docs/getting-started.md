# 快速开始

本页帮助你在十分钟内跑通第一个程序，并解释运行过程中 SDK 实际做了什么。读完你应当能够：安装 SDK、发起一次流式对话、知道本地工具为什么默认会被拦下等待审批，以及在同步代码和 Notebook 里正确使用这个异步库。

适用于两类开发者：想用 Python 脚本或后端服务驱动平台智能体的调用方，以及准备进一步部署常驻数字员工的开发者（后者请继续阅读[数字员工](digital-worker.md)）。

## SDK 在链路中的位置

TaiyiFlow 平台负责大模型编排、会话历史、检查点与审批审计；SDK 运行在你的进程里，负责建立流式连接、把平台下发的事件交给你，并在本地执行平台请求的客户端工具。

```mermaid
sequenceDiagram
    participant App as "你的 Python 代码"
    participant SDK as "TaiyiAgent / AgentSession"
    participant Platform as "TaiyiFlow 平台"
    App->>SDK: "session.chat(消息)"
    SDK->>Platform: "建立 WS 或 SSE 连接并发送首帧"
    Platform-->>SDK: "message / client_tool / close 事件"
    SDK-->>App: "async for event 返回 StreamEvent"
    SDK->>Platform: "POST 工具结果（如有客户端工具调用）"
    Platform-->>SDK: "后续消息与 close"
```

三个对象构成最小模型：

| 对象 | 作用 | 生命周期 |
|------|------|----------|
| `TaiyiAgent` | 门面。持有一个 Flow 的配置、REST 客户端、权限策略、插件与结果 Outbox；一个实例绑定一个 Flow | 由 `async with` 或 `aclose()` 关闭，关闭后不可再建会话 |
| `AgentSession` | 一个会话。拥有独立连接、有界事件队列、运行上下文、审批与取消状态 | 由 `agent.session()` 创建，可多轮 `chat()`，用 `aclose()` 关闭 |
| `SessionStream` | `chat()` 的返回值，单一异步事件流 | 消费到结束或调用 `aclose()`（等价于 `interrupt()`） |

SDK 只提供 `asyncio` 原生 API，没有同步镜像模块；原因和同步用法见下文[在同步代码中使用](#在同步代码中使用)。

## 环境要求

| 项 | 要求 |
|----|------|
| Python | 3.12 或更高 |
| 包管理 | 支持 PEP 517/518 的 pip 环境 |
| 后端 | 可访问的 TaiyiFlow 平台服务，以及有效 API Key（或可返回令牌的函数） |
| Flow | 可显式指定；省略时在首次执行前读取 `/api/v1/config` 的服务端默认 Flow |

核心运行时只依赖 `httpx`、`pydantic`、`PyYAML` 与 `websockets`。分发名为 `taiyiflow-sdk`，导入名为 `taiyiagent`。

## 安装

在源码目录安装开发版本（包含测试与静态检查工具）：

```bash
python -m pip install -e '.[dev]'
```

只安装运行时：

```bash
python -m pip install -e .
```

可选能力按需安装，核心包不依赖它们：

| extra | 安装命令 | 带来的依赖与能力 |
|-------|----------|------------------|
| `browser` | `python -m pip install -e '.[browser]'` | Playwright；启用 HEADLESS Chromium 浏览器工具。Chromium 本体需调用方另行安装 |
| `worker` | `python -m pip install -e '.[worker]'` | `cryptography`；数字员工的加密凭证存储 |
| `otel` | `python -m pip install -e '.[otel]'` | OpenTelemetry API；`taiyiagent.otel` 追踪与指标 |
| `docs` | `python -m pip install -e '.[docs]'` | pdoc；本地生成 API 参考 |

`dev` extra 已包含 `otel` 与 `worker`。SDK 的离线测试不会下载或启动浏览器。

## 配置环境变量

示例与集成测试统一从环境变量读取配置：

```bash
export TAIYIFLOW_BASE_URL=https://your-platform.example.com
export TAIYIFLOW_API_KEY=your-api-key
export TAIYIFLOW_FLOW_ID=your-flow-id  # 可选
```

这三个变量不是 SDK 本身读取的：`TaiyiAgent` 没有隐式的环境变量或配置文件入口，所有配置都通过构造参数显式传入。不要把真实密钥写入源码、示例、配置仓库或日志。

## 最简示例

```python
import asyncio
import os

from taiyiagent import TaiyiAgent


async def main() -> None:
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ.get("TAIYIFLOW_FLOW_ID"),
    ) as agent:
        session = agent.session()
        async for event in session.chat("你好，请介绍一下你自己"):
            if event.message_text is not None:
                print(event.message_text, end="", flush=True)
        print()
        print(session.state)  # 正常结束时为 SessionState.DONE


if __name__ == "__main__":
    asyncio.run(main())
```

这段代码对应仓库的 `examples/minimal.py`。下面是它运行时依次发生的事情。

### 第一次对话的执行过程

1. **创建 Agent**。构造函数同步完成，不发起网络请求。它校验参数、建立 REST 客户端、注册内置工具插件、按 `permission_policy` 生成权限门。若未传 `client_id`，会读取或创建本机客户端标识文件（默认 `~/.taiyiflow/client-id`，权限 `0600`），这是 SDK 唯一会主动写入用户目录的位置；用 `identity_path` 可改到别处。
2. **创建会话**。`agent.session()` 生成一个随机 `session_id`，此时状态为 `IDLE`。
3. **调用 `chat()`**。`chat()` 是同步方法，只做请求装配：应用 `request_defaults`、填入客户端身份、把 `execution_mode` 设为 `start`，然后把会话置为 `CONNECTING` 并返回 `SessionStream`。真正的工作在后台生产任务中开始。
4. **解析 Flow 与协议**。未指定 `flow_id` 时读取 `/api/v1/config` 取默认 Flow，成功的结果会被缓存，读取失败后约 30 秒内不再重试；`stream_protocol="auto"`（默认）时从同一端点读取 `stream_protocol`，读不到或值未知时回落 WebSocket。
5. **装配工具目录**。把已注册插件中适配当前请求的工具定义整理进首帧的 `client_mcp_servers`，供模型选择。
6. **建连并发送首帧**。WebSocket 握手使用 `Authorization: Bearer` 头，令牌在每次连接时动态获取；连接建立后立即发送首帧。此后服务端不再读取这条连接，工具结果一律走 REST。
7. **消费事件**。状态转为 `STREAMING`，每条入站事件先更新运行上下文并通知 Hook，再进入会话的有界队列，由你的 `async for` 取出。
8. **结束**。收到服务端 `close` 且没有待处理的暂停、挂起或错误时，会话落为 `DONE`，`async for` 正常结束。

### 读取事件流

`message_text` 只从文本型 `data.chunk` 提取，这是拼接回复文本的推荐方式。`StreamEvent` 的其余便捷属性：

| 属性 | 含义 |
|------|------|
| `event` / `data` | 原始事件名与负载，11 类事件名见[传输协议参考](protocol.md#事件封套与-11-类事件) |
| `is_message` / `is_heartbeat` / `is_error` / `is_close` | 按事件类型判断 |
| `is_tool` | 是否为 `tool_call`、`client_tool`、`mcp_tool` 或 `built_in` |
| `error_type` / `error_message` | `error` 事件的 `data.type` 与 `data.error` |
| `is_split_assistant_message` | 平台分段信号：上一条 AI 消息到此结束，后续 chunk 属于新消息 |

会话队列容量为 `event_queue_size`（默认 256）。队列满时，生产端会丢弃已排队的心跳并计数到 `session.dropped_heartbeats`；非心跳事件不会被丢弃，而是让生产端等待，形成背压。因此消费循环里不要做长时间阻塞操作，否则平台事件会在本地积压直至流空闲看门狗触发。

## 本地工具与权限默认

`TaiyiAgent` 默认注册 File、Search、Shell、媒体理解、定时任务、会话上下文、todo 等内置插件。两项默认值直接影响第一次运行：

- **Shell 命令白名单默认为空**。未通过 `allowed_shell_commands` 显式允许的命令会被拒绝，这与权限策略无关。
- **权限策略默认为 `CONFIRM`**。只读工具直接放行；写文件、编辑文件、Shell 等写操作会暂停并等待审批，最长等待 `permission_timeout`（默认 300 秒）。等待超时等同于拒绝：工具不会执行，一条带有超时说明的失败结果会回报给平台，模型据此继续或改道，调用方的 `async for` 不会因此抛出异常。

`ask_user` 工具只在传入 `user_interaction_handler` 时才注册；没有交互通道时模型看不到这个工具。

审批在消费循环中处理。工具事件进入队列后，调用方用事件中的调用 ID 裁决：

```python
from pathlib import Path

from taiyiagent import TaiyiAgent


async def chat_with_approval(agent: TaiyiAgent, message: str) -> None:
    session = agent.session()
    async for event in session.chat(message):
        if event.message_text is not None:
            print(event.message_text, end="", flush=True)
        elif event.is_tool:
            data = event.data if isinstance(event.data, dict) else {}
            function = data.get("function")
            call_id = function.get("id") if isinstance(function, dict) else None
            if call_id and event.event in {"client_tool", "mcp_tool", "built_in"}:
                # 按业务规则决定；这里演示拒绝并给出原因
                accepted = session.deny(str(call_id), "此环境不允许本地写操作")
                if not accepted:
                    print("审批回执未被接受（未知或重复的调用 ID）")
```

`approve(call_id)` 与 `deny(call_id, reason)` 都是同步方法，返回 `bool`。想让写操作自动放行可改用 `permission_policy="auto"`，但高风险命令守卫仍会拦截；三种策略的完整语义见[钩子体系与权限审批](hooks.md#三档策略)。

```python
from pathlib import Path
from taiyiagent import TaiyiAgent

agent = TaiyiAgent(
    base_url="https://your-platform.example.com",
    api_key="...",
    workspace=Path("./workspace"),
    allowed_shell_commands=("ls", "cat"),
    permission_policy="confirm",
)
```

安全边界需要如实理解：File/Search 工具的 workspace 限制和 Shell 的工作目录只是 SDK 自身做的路径校验，不是操作系统沙盒。部署时仍需最小系统权限与进程隔离。

## 常用构造参数

完整列表见[智能体与会话](agent-and-session.md#创建-taiyiagent)。首次接入最常改动的几项：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `base_url` | `str` | 必填 | 平台地址，末尾的 `/` 会被去掉 |
| `api_key` | `str \| None` | 无 | 静态 API Key；与 `access_token` 至少提供一个 |
| `access_token` | `Callable[[], str] \| None` | 无 | 令牌供给函数，每次请求和每次连接时调用，适合会过期的令牌 |
| `flow_id` | `str \| None` | 无 | 绑定的 Flow；省略时用服务端默认 Flow。空白字符串会报 `ConfigurationError` |
| `workspace` | `str \| Path \| None` | 当前工作目录 | File/Search/Shell 的工作区根目录 |
| `permission_policy` | `str` 或枚举 | `CONFIRM` | `readonly`、`confirm` 或 `auto`，字符串不区分大小写 |
| `allowed_shell_commands` | 序列 | 空 | Shell 可执行命令白名单 |
| `stream_protocol` | `str` 或枚举 | `AUTO` | `auto`、`sse` 或 `websocket` |
| `recovery_policy` | `str` 或枚举 | `MANUAL` | 断线后由调用方处理，或由 SDK 自动对账 |
| `state_dir` | `str \| Path \| None` | 无 | 指定后工具结果写入文件 Outbox，进程重启后可继续补传；与 `outbox` 互斥 |
| `timeout` / `connect_timeout` | `float` | 30 / 10 秒 | REST 超时与流连接超时 |
| `http_client` | `httpx.AsyncClient` | 自建 | 复用调用方已有的 HTTP 客户端；此时其关闭由调用方负责 |
| `on_unauthorized` | 异步回调 | 无 | REST 请求收到 401 或登录页响应时调用一次，回调后重试一次原请求，用于刷新令牌 |

参数非法时构造函数抛出 `ConfigurationError`，例如 `flow_id` 为空白、`max_sessions <= 0`、`state_dir` 与 `outbox` 同时给出。

## 断线时会发生什么

默认的 `recovery_policy="manual"` 下，SDK 不替你做恢复决定：连接在服务端 `close` 之前意外中断时，会话进入 `ERROR`，`async for` 以中断原因对应的异常结束（通常是 `TransportError` 的子类）。此后可以：

- `await session.attach()`：平台确认原 run 仍在执行时重新接入，不创建新执行；
- `await session.resume()` 或 `resume(checkpoint)`：从可恢复检查点续跑；
- `await session.retry()`：明确创建新的 run。

服务端为重启而主动断开（关闭码 1012）或会话处于 `PAUSED`/`SUSPENDED` 时，状态会落在 `DISCONNECTED`、`PAUSED` 或 `SUSPENDED` 而不是 `ERROR`。`auto` 策略下 SDK 按「attach → checkpoint resume → 确认执行丢失后的安全 start」顺序自行对账。详见[执行控制与恢复](execution-control.md)。

## 在同步代码中使用

SDK 不提供 `taiyiagent.sync` 模块，也不在内部隐式创建事件循环。普通同步函数可以采用「最小同步包装」：外层用一次 `asyncio.run` 驱动，内部照常使用 `async with` 与 `async for`。

```python
import asyncio
import os

from taiyiagent import TaiyiAgent


async def _chat_once(message: str) -> str:
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ.get("TAIYIFLOW_FLOW_ID"),
    ) as agent:
        session = agent.session()
        parts: list[str] = []
        async for event in session.chat(message):
            if event.message_text is not None:
                parts.append(event.message_text)
        return "".join(parts)


def chat_once(message: str) -> str:
    """同步入口：一次 asyncio.run 内完成创建、对话与关闭。"""
    return asyncio.run(_chat_once(message))
```

约束：

- **资源所有权**：agent、会话与连接必须在同一次 `asyncio.run` 内创建并关闭。每次 `asyncio.run` 都会新建并关闭事件循环，把 agent 存成全局变量跨多次调用复用，会得到绑定在已关闭循环上的连接和后台任务。
- **已有事件循环内不可调用**：在 Jupyter、Web 框架 handler 或其他已运行事件循环的代码里调用 `asyncio.run` 会抛 `RuntimeError`，这些场景直接 `await` 异步 API。
- **每次包装都是一次完整生命周期**：同步包装里每次调用都会新建 agent 与会话，无法利用同一会话的多轮上下文。需要常驻、多会话或执行控制时，直接编写 asyncio 应用。

## 在 Jupyter / Notebook 中使用

ipykernel 自带运行中的事件循环，单元格可以直接 `await` 与 `async for`，不要使用 `asyncio.run`：

```python
# 单元格 1：创建 agent 与会话（跨单元格持有）
import os

from taiyiagent import TaiyiAgent

agent = TaiyiAgent(
    base_url=os.environ["TAIYIFLOW_BASE_URL"],
    api_key=os.environ["TAIYIFLOW_API_KEY"],
    flow_id=os.environ.get("TAIYIFLOW_FLOW_ID"),
)
session = agent.session()
```

```python
# 单元格 2：流式对话，增量刷新输出
from IPython.display import display

handle = display("", display_id=True)
parts: list[str] = []
async for event in session.chat("你好，请介绍一下你自己"):
    if event.message_text is not None:
        parts.append(event.message_text)
        handle.update("".join(parts))
```

```python
# 单元格 3：用完后显式关闭（等价于脚本里 async with 的退出；幂等）
await agent.aclose()
```

要点：

- agent 与 session 可以跨单元格复用；同一 session 的多轮 `chat()` 复用会话上下文，`agent.session()` 新建隔离会话。
- 中断单元格只会取消本地消费。需要终止服务端执行时调用 `await session.cancel()`。
- 默认 `CONFIRM` 策略下，写操作工具会等待审批。由于审批需要在另一个单元格调用 `session.approve()`，Notebook 里更实用的做法是事先注册 `permission_hooks` 做自动裁决，或仅使用只读工具。
- 内核重启会丢弃全部连接；重新执行创建单元格即可，平台侧历史以会话 API 查询为准。
- 运行需要 `ipykernel`，环境变量须在启动 Jupyter 的进程中设置。完整示例见仓库 `examples/jupyter_notebook.ipynb`。

## 运行仓库示例

```bash
python examples/minimal.py
python examples/multi_session.py
```

`examples/` 下的脚本都只从环境变量读取配置。每个示例的用途、所需变量和运行方式见[示例程序](examples.md)。

## 常见误区

| 现象 | 原因 | 处理 |
|------|------|------|
| 对话有回复，但模型的写操作没有执行，回复里提到等待确认超时 | 默认 `CONFIRM` 策略下模型发起了写操作，没有人在 300 秒内审批 | 在消费循环里 `approve`/`deny`，注册权限 Hook，或按需改用 `auto` |
| Shell 命令直接被拒绝 | 命令不在白名单 | 通过 `allowed_shell_commands` 显式允许 |
| 看不到回复文本 | 用 `event.data` 自行解析，而文本在 `data.chunk` | 使用 `event.message_text` |
| 想在 `PAUSED` 的会话上直接再次 `chat()` | `chat()` 只允许从 `IDLE`、`DONE`、`CANCELLED`、`INTERRUPTED`、`ERROR`、`DISCONNECTED` 发起新 run | 暂停的会话先 `resume()` 或 `cancel()` |
| 在 FastAPI 等异步框架的处理函数里调用 `asyncio.run` 报 `RuntimeError` | 已有事件循环 | 直接 `await` SDK 的异步 API |
| 复用上次 `asyncio.run` 里创建的 agent | 事件循环已关闭 | 每次循环内重新创建并关闭 |
| 多个会话并发时报 `SessionConflictError` | 达到并发执行上限（显式 `max_session_concurrency` 或服务端配额，缺省 3） | 降低并发或显式配置上限 |

更多现象与定位方法见[故障排查](troubleshooting.md)。

## 下一步

- 多会话与完整配置：[智能体与会话](agent-and-session.md)
- 工具接管与审批：[钩子体系与权限审批](hooks.md)
- 内置工具清单：[内置工具插件](plugins.md)
- 断线恢复与结果补传：[执行控制与恢复](execution-control.md)
- 常驻任务执行：[数字员工](digital-worker.md)
- 日志、事件与追踪：[可观测性](observability.md)
- 从 Java 迁移：[迁移指南](migration-from-java.md)
- 遇到问题：[故障排查](troubleshooting.md)
