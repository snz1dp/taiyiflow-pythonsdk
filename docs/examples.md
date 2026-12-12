# 示例程序

仓库 `examples/` 目录下有 12 个脚本和 1 个 Notebook，每个脚本对应 SDK 的一项能力。本页说明每个示例演示什么、内部经历了哪些步骤、需要哪些环境变量以及怎么运行。

所有示例都访问真实平台：它们只从环境变量读取配置，不硬编码密钥，也不打印令牌。示例用于帮助理解用法，不能替代自动化测试或真实环境的验收记录。

## 运行前提

```bash
python -m pip install -e '.[dev]'   # dev 已包含 worker 与 otel 两个 extra
export TAIYIFLOW_BASE_URL=https://your-platform.example.com
export TAIYIFLOW_API_KEY=your-api-key
export TAIYIFLOW_FLOW_ID=your-flow-id  # 部分示例允许省略，省略时使用服务端默认 Flow
```

## 示例一览

| 分组 | 文件 | 演示内容 | 运行命令 |
|------|------|----------|----------|
| 对话 | `minimal.py` | 一次流式对话 | `python examples/minimal.py` |
| 对话 | `multi_session.py` | 两个会话并行消费 | `python examples/multi_session.py` |
| 工具 | `tool_takeover.py` | 用 Hook 接管工具调用 | `python examples/tool_takeover.py` |
| 执行控制 | `execution_control.py` | 暂停后从 checkpoint 恢复 | `python examples/execution_control.py` |
| 执行控制 | `recovery.py` | 断线后的对账与恢复 | `python examples/recovery.py` |
| 扩展 | `skills.py` | 从本地 workspace 供应 SKILL | `python examples/skills.py` |
| 扩展 | `browser.py` | HEADLESS 或 REMOTE_CDP 浏览器 | `python examples/browser.py` |
| 扩展 | `media.py` | 文档与图片理解 | `python examples/media.py` |
| 扩展 | `mcp_http.py` | Streamable HTTP MCP | `python examples/mcp_http.py` |
| 协同 | `collaboration.py` | 底层协同连接与手动回报 | `python examples/collaboration.py` |
| Worker | `worker_with_tasks.py` | 自定义 task handler | `python examples/worker_with_tasks.py` |
| Worker | `worker.py` | 在现有 asyncio 应用中启动 Worker | `python examples/worker.py` |
| Notebook | `jupyter_notebook.ipynb` | Notebook 中直接 `async for` 流式对话 | 在 Jupyter 中打开运行 |

## 最简对话：minimal.py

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
        print()


if __name__ == "__main__":
    asyncio.run(main())
```

这是 SDK 的最小闭环：`async with` 管理 agent 生命周期，`session.chat()` 返回事件流，`message_text` 取出文本片段。这个示例里 `TAIYIFLOW_FLOW_ID` 是必填的；想省略 Flow 时改用 `os.environ.get("TAIYIFLOW_FLOW_ID")`，SDK 会在首次对话前读取服务端默认 Flow。完整的过程说明见[快速开始](getting-started.md#第一次对话的执行过程)。

## 多会话并行：multi_session.py

脚本用 `asyncio.gather` 同时驱动两个会话，每个会话各自 `agent.session()` 创建，并在结束时打印会话状态。

```python
async def ask(agent: TaiyiAgent, label: str, prompt: str) -> None:
    session = agent.session()
    async for event in session.chat(prompt):
        if event.message_text is not None:
            print(f"[{label}] {event.message_text}", end="", flush=True)
    print(f"\n[{label}] state={session.state.value}")
```

需要了解的行为：

- **会话之间彼此隔离**。每个会话有自己的连接、事件队列、运行上下文和状态机，一个会话的暂停或取消不影响另一个。
- **并发执行有上限**。`chat()` 入口会统计处于执行态的会话数，达到上限时抛 `SessionConflictError`。上限来自显式的 `max_session_concurrency`，未设置时取服务端配置的 `client_max_session_concurrency`（配置缺失时为 3）。
- **共享工作区会告警**。多个执行态会话使用同一 agent 工作区时，SDK 记录一条 WARN，提示并行执行可能互相覆盖文件。工具执行上下文里的工作目录是 `<workspace>/<由 flow_id 与 session_id 推导的目录名>`，会话之间并不相同。
- **慢消费者会产生背压**。事件队列满时生产端等待，不会无限缓冲。

## 工具接管：tool_takeover.py

```python
from taiyiagent import TaiyiAgent, ToolCall, ToolExecutionHook, ToolResult


class LocalToolHook(ToolExecutionHook):
    async def takeover(self, session_id: str, tool_call: ToolCall) -> ToolResult | None:
        if tool_call.name != "local_echo":
            return None
        return ToolResult.ok(tool_call.id, {"echo": tool_call.arguments_dict})


async def main() -> None:
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"],
        permission_policy="auto",
        tool_hooks=[LocalToolHook()],
    ) as agent:
        session = agent.session()
        async for event in session.chat("请调用 local_echo 工具，参数为 message=hello"):
            if event.message_text is not None:
                print(event.message_text, end="", flush=True)
```

工具调用的处理顺序固定为：权限判定 → `ToolExecutionHook.before` → `takeover` 或插件执行 → `after` → REST 结果回报。`takeover` 返回非 `None` 的 `ToolResult` 时，SDK 不再查找同名插件，直接把该结果回报平台；返回 `None` 则继续常规路径。

这个示例有两点需要知道：

- 它没有调用 `agent.register_tool()` 为 `local_echo` 注册工具定义，因此该工具不会出现在首帧的本地工具目录里。模型是否会发起这个调用取决于 Flow 侧的提示与配置；要在目录中声明该工具，用 `register_tool(name, handler, definition=ToolDefinition(...))`。
- `permission_policy="auto"` 让未命中规则的调用直接放行。权限判定在 Hook 之前，默认的 `CONFIRM` 策略下未分类工具同样放行，但写操作类工具会先等待审批。

Hook 的完整用法见[钩子体系与权限审批](hooks.md#一次工具调用的完整时序)。

## 暂停与恢复：execution_control.py

```bash
export TAIYIFLOW_STATE_DIR=./worker-state  # 可选：启用文件 Outbox
python examples/execution_control.py
```

脚本的过程：

1. 以 `recovery_policy="manual"` 创建 agent，`state_dir` 设置后未成功回报的工具结果会落盘。
2. 发起对话，收到第一段文本后调用 `await session.pause()` 并跳出消费循环。
3. 若会话状态为 `PAUSED`，调用 `agent.execution.list_resumable(flow_id, session.session_id)` 查询当前 run 的可恢复 checkpoint。
4. 找到后 `await session.resume(checkpoint)` 续跑并继续消费输出；找不到则抛出 `RuntimeError`。

`pause()` 是向服务端发出的请求，会话先进入 `PAUSING`，等服务端的暂停 checkpoint 到达后才落为 `PAUSED`。`resume(checkpoint)` 恢复的是已有 run，不创建新执行。没有 checkpoint 时示例明确失败，不会用新建执行伪装成恢复成功。执行控制的完整语义见[执行控制与恢复](execution-control.md)。

## 断线恢复：recovery.py

```bash
export TAIYIFLOW_RECOVERY_POLICY=manual   # 默认 manual，可设为 auto
python examples/recovery.py
```

两种策略走不同的分支：

- **`manual`**：流中断且会话进入 `ERROR` 或 `DISCONNECTED` 后，脚本查询平台会话状态。只有平台确认原 run 仍在执行（`executing_run_id` 等于本地记录的 run 且 `executing` 为真或 `run_status` 处于活跃值）才调用 `attach()`；否则打印平台的 `run_status` 与可恢复 checkpoint 数量，交由调用方决定下一步，全程不新建执行。
- **`auto`**：SDK 按「attach → checkpoint resume → 确认执行丢失后的安全 start」的顺序自行对账。脚本在结束后通过 `run_context.recovery_generation` 是否大于 1 判断期间是否发生过恢复。

要观察恢复过程，可以在运行中临时断开本机网络。

## 技能供应：skills.py

```bash
export TAIYIFLOW_WORKSPACE=./workspace
export TAIYIFLOW_DEFAULT_SKILLS=my-skill,another-skill  # 可选
python examples/skills.py
```

脚本用 `FileSystemSkillProvider` 读取 `<workspace>/.snz1dp/skills` 下的技能，装进 `SkillRegistry`，再以 `SkillSupplyPolicy.local_only()` 构造 `SkillSupplier` 传给 agent。`TAIYIFLOW_DEFAULT_SKILLS` 列出的技能随每次对话的默认请求发送全文。

技能目录格式、来源优先级与平台技能的关系见[技能配置与供应](skills.md)。

## 浏览器：browser.py

未设置 CDP endpoint 时使用 HEADLESS：

```bash
export TAIYIFLOW_WORKSPACE=./workspace
export TAIYIFLOW_BROWSER_ALLOWED_HOSTS=example.com
python examples/browser.py
```

使用 REMOTE_CDP：

```bash
export TAIYIFLOW_CDP_ENDPOINT=wss://cdp.example.com/devtools/browser/id
export TAIYIFLOW_CDP_AUTHORIZATION='Bearer your-cdp-token'  # 可选
python examples/browser.py
```

脚本以 `enable_builtin_tools=False` 关闭内置工具，只注册浏览器工具。`TAIYIFLOW_BROWSER_ALLOWED_HOSTS` 是逗号分隔的允许访问主机列表，`TAIYIFLOW_CDP_AUTHORIZATION` 的值只通过环境变量注入请求头。

HEADLESS 需要自行安装 Playwright Chromium（`browser` extra 只安装 Playwright 库）。真实 Chromium 与 CDP 的行为尚未在真实平台验证。

## 媒体理解：media.py

```bash
export TAIYIFLOW_WORKSPACE=./workspace
export TAIYIFLOW_MEDIA_DOCUMENT=/path/to/report.pdf    # 可选
export TAIYIFLOW_MEDIA_IMAGE=/path/to/diagram.png      # 可选
python examples/media.py
```

两个变量至少设置一个。脚本以 `enable_builtin_tools=False, enable_media_tools=True` 只注册媒体插件，把文件复制进该会话的工作目录，然后直接调用 `agent.plugins.execute(context, call)` 执行 `document_unstructured` 或 `image_understanding`。

直接调用插件绕过了权限判定、Hook 与结果回报，只用于演示参数与返回结构。对话中由模型发起的媒体调用走与其他工具相同的完整链路。支持哪些文档扩展名取决于平台开放情况，媒体 Flow 的真实行为尚未在真实平台验证。

## MCP：mcp_http.py

```bash
export TAIYIFLOW_MCP_URL=https://mcp.example.com/mcp
export TAIYIFLOW_MCP_TOKEN=your-mcp-token        # 可选，以 Bearer 头发送
export TAIYIFLOW_MCP_NAME=business                # 可选，默认 mcp
export TAIYIFLOW_MCP_PROMPT='查询今天的待办并发送摘要'  # 可选
python examples/mcp_http.py
```

脚本创建 `StreamableHttpMcpClient`，调用 `register_tools(name, agent.plugins)` 列出服务端工具并以 `c_{name}_{tool}` 为名注册处理函数，随后发起对话。

`register_tools` 只注册处理函数，不生成工具定义，所以这些工具不会出现在首帧的本地工具目录中；模型能否看到并调用它们取决于平台侧的 MCP 配置。一旦平台下发 `mcp_tool` 事件且名称匹配，SDK 就会调用对应的 MCP 工具并回报结果。`c_` 开头的工具名不在写操作名单内，默认 `CONFIRM` 策略下无需审批即可执行；需要逐个确认时配置 `PermissionRule` 的 `ask` 规则。这条链路按后端契约实现，尚未在真实平台联调验证。

MCP 的完整说明见 [MCP 接入](mcp.md)。

## 协同连接：collaboration.py

```bash
export TAIYIFLOW_CLIENT_ID=client-1
python examples/collaboration.py
```

脚本直接使用 `CollaborationPlugin`：收到任务后先回报 `running`，再把任务输入原样作为结果回报；收到取消、被踢下线或连接被拒绝时打印原因（错误信息经过脱敏），Ctrl+C 退出。

它展示的是协同连接的原始报文往来，不包含任务状态机、重连对账与工具执行。需要这些能力的常驻进程请使用 `DigitalWorker`。

## 自定义任务处理：worker_with_tasks.py

```bash
python -m pip install -e '.[worker]'
export TAIYIFLOW_WORKER_ID=registered-worker-id
export TAIYIFLOW_WORKER_STATE_DIR=./worker-state   # 可选
python examples/worker_with_tasks.py
```

脚本构造 `DigitalWorker` 并传入 `task_handler=EchoHandler()`。`task_handler` 接管该 Worker 收到的全部任务：SDK 先向平台回报 `running`，再调用 handler 的 `execute(task, progress)`，返回值作为任务结果回报。`progress` 回调用于上报中间进度。

`identity_validator` 是使用方必须提供的身份校验入口。示例中的 `ConfiguredIdentityOnly` 只接受与 `TAIYIFLOW_WORKER_ID` 一致的 workerId，用于演示接口形状，不替代平台侧的身份治理。

## 启动 Worker：worker.py

```bash
python -m pip install -e '.[worker]'
export TAIYIFLOW_WORKER_CONFIG=./worker.yml
python examples/worker.py
```

脚本把配置文件路径交给 `taiyiagent.worker.cli.run_worker()`，由后者加载 YAML、构建 `DigitalWorker`、启动健康检查并运行。这演示了如何在已有的 asyncio 应用里以库的方式启动 Worker；直接用命令行启动时执行 `taiyiagent-worker --config worker.yml`。

完整 YAML 字段与扩展接口见[数字员工](digital-worker.md)。

## Notebook 示例

`examples/jupyter_notebook.ipynb` 演示在 ipykernel 事件循环里使用 SDK：跨单元格持有 agent 与会话、用 `display(..., display_id=True)` 增量刷新流式输出、同一会话多轮追问、多会话 `asyncio.gather` 并行、结束时 `await agent.aclose()`。

Notebook 内不要使用 `asyncio.run`。运行需要 `ipykernel`，环境变量须在启动 Jupyter 的进程中设置。用法与约束见[快速开始](getting-started.md#在-jupyter-notebook-中使用)。

## 示例与生产代码的差距

示例为了突出主干省略了生产环境通常需要的部分：

- **错误处理**。示例多数直接让异常传播。生产代码应至少区分 `AuthenticationError`、`SessionConflictError` 与 `TransportError`，按类型分支而不是匹配错误文本。
- **日志**。示例不配置日志。生产环境可调用 `setup_json_logging()` 输出结构化日志，见[可观测性](observability.md)。
- **审批**。示例没有处理写操作审批。默认 `CONFIRM` 策略下，模型发起写操作会等待 `permission_timeout`（默认 300 秒）后被拒绝。
- **凭证**。示例使用静态 API Key。令牌会过期的环境应改用 `access_token` 回调并配置 `on_unauthorized`。
- **持久化**。只有执行控制与 Worker 示例设置了状态目录。需要进程重启后补传工具结果的部署应设置 `state_dir`。
