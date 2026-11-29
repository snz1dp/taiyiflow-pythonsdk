# 示例程序

仓库示例只从环境变量读取配置，不硬编码密钥，也不打印令牌。运行示例会访问真实平台，不能替代自动化测试或真实环境验收记录。

## 通用环境变量

```bash
export TAIYIFLOW_BASE_URL=https://your-platform.example.com
export TAIYIFLOW_API_KEY=your-api-key
export TAIYIFLOW_FLOW_ID=your-flow-id  # 部分示例允许省略
```

## 示例列表

| 文件 | 内容 | 运行命令 |
|------|------|----------|
| `examples/minimal.py` | 最简异步流式对话 | `python examples/minimal.py` |
| `examples/multi_session.py` | 多会话并行消费 | `python examples/multi_session.py` |
| `examples/tool_takeover.py` | 工具 Hook 接管 | `python examples/tool_takeover.py` |
| `examples/execution_control.py` | 暂停、checkpoint 恢复 | `python examples/execution_control.py` |
| `examples/skills.py` | 本地 workspace 技能供应 | `python examples/skills.py` |
| `examples/browser.py` | HEADLESS 或 REMOTE_CDP 浏览器 | `python examples/browser.py` |
| `examples/media.py` | 文档与图片理解 | `python examples/media.py` |
| `examples/mcp_http.py` | Streamable HTTP MCP | `python examples/mcp_http.py` |
| `examples/collaboration.py` | 底层协同连接与手动回报 | `python examples/collaboration.py` |
| `examples/recovery.py` | 断线对账后的 attach 与 AUTO 对账 | `python examples/recovery.py` |
| `examples/worker_with_tasks.py` | 自定义 task handler | `python examples/worker_with_tasks.py` |
| `examples/worker.py` | 在现有 asyncio 应用中启动 Worker | `python examples/worker.py` |
| `examples/jupyter_notebook.ipynb` | Notebook 中直接 `async for` 流式对话 | 在 Jupyter 中打开运行 |

## Notebook 示例

`examples/jupyter_notebook.ipynb` 演示在 ipykernel 事件循环里直接使用 SDK：跨单元格持有 agent 与会话、`display(..., display_id=True)` 增量刷新流式输出、多会话 `asyncio.gather` 并行、结束时 `await agent.aclose()`。Notebook 内**不要使用 `asyncio.run`**；用法与约束见[快速开始](getting-started.md#在-jupyter-notebook-中使用)。运行需要 `ipykernel`，环境变量在启动 Jupyter 的进程中设置。

## 执行控制示例

```bash
export TAIYIFLOW_STATE_DIR=./worker-state  # 可选文件 Outbox
python examples/execution_control.py
```

该示例暂停后查询当前 run 的可恢复 checkpoint，再调用 `resume()`。没有 checkpoint 时示例会明确失败，不会通过新建执行伪装恢复成功。

## 技能示例

```bash
export TAIYIFLOW_WORKSPACE=./workspace
export TAIYIFLOW_DEFAULT_SKILLS=my-skill,another-skill  # 可选
python examples/skills.py
```

默认读取 `<workspace>/.snz1dp/skills`。技能格式和来源优先级见 [技能配置与供应](skills.md)。

## 浏览器示例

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

Authorization 只通过环境变量注入。HEADLESS 需要自行准备 Playwright Chromium；真实 Chromium/CDP 行为仍待使用方验收。

## 媒体理解示例

```bash
export TAIYIFLOW_WORKSPACE=./workspace
export TAIYIFLOW_MEDIA_DOCUMENT=/path/to/report.pdf    # 可选
export TAIYIFLOW_MEDIA_IMAGE=/path/to/diagram.png      # 可选
python examples/media.py
```

两个变量至少设置一个。示例把文件复制进会话 workspace，再直接调用 `document_unstructured` 或 `image_understanding` 插件；对话中由模型发起的调用走同一条权限、Hook 与结果回报链。文档扩展名、平台是否开放以及媒体 Flow 的真实行为仍待使用方验收。

## MCP 示例

```bash
export TAIYIFLOW_MCP_URL=https://mcp.example.com/mcp
export TAIYIFLOW_MCP_TOKEN=your-mcp-token        # 可选，以 Bearer 头发送
export TAIYIFLOW_MCP_NAME=business                # 可选，默认 mcp
export TAIYIFLOW_MCP_PROMPT='查询今天的待办并发送摘要'  # 可选
python examples/mcp_http.py
```

服务端的工具注册为 `c_{TAIYIFLOW_MCP_NAME}_{tool}`，随首帧提供给模型。权限策略默认是 `CONFIRM`，模型发起调用后需要按 [Hooks](hooks.md) 裁决。

## 协同连接示例

```bash
export TAIYIFLOW_CLIENT_ID=client-1
python examples/collaboration.py
```

示例接收任务后回报 `running` 与结果，收到取消、踢下线或连接拒绝时打印原因，Ctrl+C 退出。它不包含任务状态机与重连对账，常驻数字员工请用 `DigitalWorker`。

## 断线恢复示例

```bash
export TAIYIFLOW_RECOVERY_POLICY=manual   # 默认 manual，可设为 auto
python examples/recovery.py
```

`manual`：连接中断后查询平台会话状态，只有平台确认原 run 仍在执行才 `attach()`，否则列出可恢复 checkpoint 数量并交由调用方处理，不新建执行。`auto`：SDK 按 attach → checkpoint resume → 安全 start 的顺序对账，示例在结束后报告是否发生过恢复。要主动触发断线，可在运行中断开本机网络。暂停后的 checkpoint 恢复见 `execution_control.py`。

## 自定义任务示例

```bash
python -m pip install -e '.[worker]'
export TAIYIFLOW_WORKER_ID=registered-worker-id
export TAIYIFLOW_WORKER_STATE_DIR=./worker-state   # 可选
python examples/worker_with_tasks.py
```

`task_handler` 接管该 Worker 收到的全部任务，返回值作为任务结果回报平台；SDK 先回报 `running` 再调用 handler。`identity_validator` 由使用方实现，示例只接受与配置一致的 workerId，不替代平台的身份治理。

## Worker 示例

```bash
python -m pip install -e '.[worker]'
export TAIYIFLOW_WORKER_CONFIG=./worker.yml
python examples/worker.py
```

完整 YAML 与扩展 SPI 见 [数字员工](digital-worker.md)。
