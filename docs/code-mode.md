# 代码模式（代码编排）

代码模式让模型把多次工具调用写成**一段 JavaScript 脚本**，由 SDK 在本地一次性执行：脚本里用 `await call(name, args)` 调工具，可以并行、可以筛选和汇总结果，只把必要的内容 `return` 给模型。桌面客户端把这种脚本执行块显示为「代码编排」。

适合多文件修改、大批量搜索后筛选、需要把多个工具的结果拼在一起再决定下一步的场景。模型不再为每一次工具调用单独走一轮推理，减少往返次数，也避免整份文件内容在上下文里来回传递。

:::warning 试验性功能，需要擅长写代码的强模型
能力较弱的模型容易写错脚本，反而更慢、更费额度。建议配合各家的最新旗舰模型使用。SDK 默认不开启代码模式。
:::

SDK 只负责提供 `run_code` 工具、执行脚本并把脚本里的工具调用转发给本机工具或服务端；模型如何写脚本由平台注入的「代码模式说明」决定，SDK 会把这份说明连同当前可调工具目录作为独立的一层并入 `client_instructions`。

## 开启方式

代码模式默认关闭，由两级开关决定：

| 层级 | 位置 | 作用范围 |
|------|------|----------|
| 智能体默认 | `TaiyiAgent(code_mode_enabled=True)` | 该智能体下所有新会话 |
| 会话覆盖 | `agent.session(code_mode_override="on")`，或运行时设置 `session.code_mode_override = "off"` | 仅该会话，优先于智能体默认 |

`code_mode_override` 只接受 `"on"`、`"off"` 或 `None`（表示跟随智能体默认），其他值抛出 `ValueError`。运行时修改从下一次执行开始生效，进行中的执行不受影响。

:::tip 只在执行模式下生效
代码模式只在 `request_type == "agent"`（执行模式）的请求里装配。问答、计划模式的请求保持常规工具供给，不会出现 `run_code`。
:::

```python
from taiyiagent import TaiyiAgent

agent = TaiyiAgent(
    base_url="https://taiyiflow.example.com",
    api_key="...",
    flow_id="flow-1",
    code_mode_enabled=True,
)

# 跟随智能体默认（开启）
session = agent.session()
# 单独关闭某个会话
plain = agent.session(code_mode_override="off")
```

## 开启后请求里的变化

SDK 在常规工具供给装配完成之后再套用代码模式，首帧请求与关闭代码模式时相比有以下不同：

| 字段 | 变化 |
|------|------|
| `client_mcp_servers.local` | 只保留 `run_code` 与对话控制工具（`ask_user`、`run_subtask`、`switch_to_agent`、`request_user_action`、`schedule_*`）；`run_code` 的定义带 `waiting_for_response: true`，入参为 `{code, timeout?}` |
| `available_tools` | 列出所有脚本可调的工具名：本机工具 `c_local_<工具名>`，其他客户端工具组 `c_<组名>_<工具名>` |
| `client_instructions` | 追加一层 `scope="code_mode"`、`file_path="code-mode"`、优先级 14 的说明，包含脚本 API、脚本可调的客户端工具目录和服务端工具清单 |
| 服务端工具发现 | 发送请求前调用 `GET /api/v1/agents/client/tool/list`，把当前会话可调的服务端内置工具（`p_` 前缀）与服务端 MCP 工具（`s_` 前缀）写进说明；发现失败只记录警告，请求照常发送 |

对话控制工具只能由模型直接调用，脚本里调用会被拒绝，因此它们不在脚本可调目录里。

## 运行环境

脚本本身不在 Python 进程里执行：SDK 把模型提交的函数体与一段前置代码（prelude）拼接后，交给 **Node.js 子进程**执行，再通过标准输入输出与子进程交换每一次工具调用的请求和结果。Python 侧只负责转发工具调用与收回结果，脚本 API 与其他 SDK 保持一致。

- 需要 Node.js 22 或更高版本。SDK 依次查找：环境变量 `TAIYI_CODE_MODE_NODE` 指定的可执行文件、`PATH` 里的 `node`。
- 每次调用 `run_code` 启动一个子进程，脚本结束后子进程退出；脚本超时或会话取消时子进程被终止。
- 缺少 Node.js 时，会话启动不会失败，但 `run_code` 会返回「代码模式需要本机安装 Node.js（未找到 node 可执行文件）」。

## 脚本 API

模型提交的是一段**异步函数体**，不是完整程序。脚本能用到的能力：

```js
// call(name, args)：调用工具，返回 Promise
const file = await call('c_local_read_file', { path: 'src/app.py' });

// Promise.all 并行；同时最多 3 个工具调用
const hits = await Promise.all(
  paths.map((p) => call('c_local_glob_files', { pattern: p })),
);

// $ 模板字符串：执行 Shell 命令，需要时才可用
const status = await $`git status --porcelain`.text();

// 文件助手：read / glob / grep / write / edit，均为异步
const lines = await grep('TODO', 'src');

// 用 return 把结果交回模型
return { files: hits.length, status };
```

| 能力 | 说明 |
|------|------|
| `call(name, args)` | 工具名用说明目录里的完整名：本机工具 `c_local_<工具名>`（也可用原名），其他客户端工具 `c_<组名>_<工具名>`，服务端工具直接用 `p_`/`s_` 原名 |
| `$` 模板字符串 | `await $\`cmd\`.text()` 得到文本；`.json()`、`.lines()` 解析输出；`.nothrow()` 让非零退出码不抛异常 |
| 文件助手 | `read`、`glob`、`grep`、`write`、`edit`，由本机文件工具提供 |
| `return` | 脚本返回值经 JSON 序列化后交给模型，`undefined` 视为 `null` |
| 单次调用失败 | 抛出异常但不会中断其余调用；需要继续时用 `try/catch`，或 `Promise.allSettled` |

### 限额

| 项 | 限额 |
|----|------|
| 脚本长度 | 128 KB（UTF-8） |
| 单次脚本的工具调用次数 | 200 次 |
| 并行工具调用 | 3 个 |
| 默认超时 | 600 秒，模型可通过 `timeout` 参数申请 1–600 秒 |
| 实际执行预算 | `min(申请超时, 服务端本次执行超时 − 30 秒)`，下限 1 秒 |
| 返回值大小 | 64 KB；超出时返回 `{text, truncated: true, max_bytes}`，按字符边界截断 |

脚本超时、被取消或抛出异常时，`run_code` 返回失败结果，错误信息面向模型，模型可以据此修改脚本重试。

## 权限与安全

- **脚本在 Node.js 子进程里执行，没有沙箱。** 脚本能访问子进程的全部能力；请只在可信模型与可信工具目录下开启代码模式，并用操作系统权限限制运行账号。
- **脚本里的工具调用按「预批准」派发。** 它们沿用当前权限策略与权限 Hook：Hook 返回 `ASK` 时视为 `ALLOW`（避免脚本中途停在一个没有人处理的审批上），返回 `DENY` 时照常拒绝；问答、计划模式对变更类工具的拦截同样生效。
- **`run_code` 自身按变更类工具审批。** 在 `CONFIRM` 策略下调用 `run_code` 会进入审批等待，`READONLY` 策略下直接拒绝；审批等待不计入脚本超时。
- **对话控制工具不能在脚本里调用。** `ask_user`、`run_subtask`、`switch_to_agent`、`request_user_action`、`schedule_*` 以及 `run_code` 本身都会被拒绝，且不会派发到任何处理器。
- **子调用不受工具执行超时限制。** 脚本内的工具调用由脚本超时统一约束，不受 `tool_execution_timeout` 影响。
- **未知工具名直接拒绝。** 本机工具名含连字符、不存在的客户端工具组工具、空工具名都不会被派发。

## 子调用上报

脚本结束（无论成功、失败、超时或取消）后，SDK 在回调 `run_code` 结果之前，把脚本里发生过的**本机**子调用一次性上报到 `POST /api/v1/agents/client/tool/sub-calls`，供历史记录还原「代码编排」块里的子调用清单。每条记录包含子调用 ID、脚本里使用的工具名、参数摘要、状态、耗时，失败时附错误信息。

- 服务端工具调用（`p_`、`s_`）由服务端自己记录，不在上报范围内。
- 被拒绝的本机调用（超出次数、对话控制工具、未知工具）同样记录为失败。
- 上报失败只记录警告，不影响 `run_code` 的结果。
- 参数超过 4000 字符时只保留前 2000 字符并标记为已截断；错误信息最长 2000 字符。

## 示例：批量修改并汇总

```python
import asyncio

from taiyiagent import TaiyiAgent

agent = TaiyiAgent(
    base_url="https://taiyiflow.example.com",
    api_key="...",
    flow_id="flow-1",
    code_mode_enabled=True,
    permission_policy="confirm",
)

async def main() -> None:
    session = agent.session()
    try:
        async for _ in session.chat("把 src 下所有 TODO 改成 FIXME，并告诉我改了几个文件"):
            pass
    finally:
        await agent.aclose()

asyncio.run(main())
```

模型会先调用 `run_code`，脚本大致如下（由模型生成，仅供理解）：

```js
const files = await glob('src/**/*.py');
const changed = [];
for (const path of files) {
  const text = await read(path);
  if (!text.includes('TODO')) continue;
  await write(path, text.replaceAll('TODO', 'FIXME'));
  changed.push(path);
}
return { changed: changed.length, files: changed };
```

`CONFIRM` 策略下，这一次 `run_code` 调用会触发一次审批等待；脚本内部的读写不再逐个审批。

## 常见问题

### 模型没有使用 run_code，仍然逐个调用工具

确认会话的代码模式处于开启状态且请求是执行模式。说明层由 SDK 并入 `client_instructions`，如果业务代码在 `flow_adapter` 之后又覆盖了 `client_instructions`，说明层会丢失。

### run_code 提示需要安装 Node.js

SDK 找不到可用的 Node.js。安装 Node.js 22 或更高版本，或通过环境变量 `TAIYI_CODE_MODE_NODE` 指定可执行文件路径。

### 脚本返回「未知的代码模式客户端工具」

脚本里用了不在 `available_tools` 里的工具名。其他客户端工具组（通过 `client_tool_groups` 登记）在脚本里要用 `c_<组名>_<工具名>`，本机工具用 `c_local_<工具名>` 或原名。

### 脚本里的工具调用没有进入审批

这是预期行为：脚本内的调用按预批准派发，需要审批控制时请在 `run_code` 这一层（它是变更类工具）或通过返回 `DENY` 的权限 Hook 控制。

### 发现服务端工具失败会怎样

`GET /api/v1/agents/client/tool/list` 失败时 SDK 记录警告并继续发送请求，说明里会写明当前没有可调的服务端工具，脚本里调用 `p_`/`s_` 工具会失败。

## 相关文档

- [钩子（Hook）体系与权限审批](hooks.md)
- [内置工具插件](plugins.md)
- [智能体与会话](agent-and-session.md)
