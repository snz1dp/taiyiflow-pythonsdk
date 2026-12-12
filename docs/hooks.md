# 钩子（Hook）体系与权限审批

平台上的模型决定「要调用哪个工具」，而工具本身在你的 Python 进程里执行。SDK 在这两点之间提供两类扩展点：**Hook** 让你观察事件流、改写或接管工具调用；**权限策略**决定一次工具调用是直接放行、需要人工确认还是拒绝。两者都位于同一条工具调度链上，内置工具、自定义工具和 MCP 工具没有旁路。

适用场景：需要把工具调用接入内部审计、用本地实现替换某个工具、把审批委托给平台或自建审批系统，或者需要为无人值守的部署收紧默认权限。如果只是想让模型调用本地文件或 Shell，先读[内置工具插件](plugins.md)，再回到本页了解默认权限行为。

## 概念模型

```mermaid
flowchart LR
    P["平台事件流"] --> S["会话生产任务"]
    S -->|"每个事件"| SH["StreamHook<br/>on_event / on_chunk"]
    S -->|"工具事件"| D["ToolDispatcher"]
    D --> N1{"能力快照与<br/>请求模式检查"}
    N1 -->|"通过"| N2{"权限判定<br/>PermissionGate 或 permission_hook<br/>+ 追加 permission_hooks"}
    N2 -->|"ALLOW"| B["ToolExecutionHook.before"]
    N2 -->|"ASK"| W["等待 approve / deny"]
    W -->|"批准"| B
    N2 -->|"DENY"| F["失败结果"]
    B --> T["takeover 或插件执行"]
    T --> A["ToolExecutionHook.after"]
    A --> R["REST 回报结果"]
    F --> R
    S -->|"生命周期"| SH2["SessionHook<br/>on_start / on_finish / on_close"]
```

| Hook | 方法 | 触发时机 | 能否改变结果 | 方法抛异常时 |
|------|------|----------|--------------|--------------|
| `StreamHook` | `on_event`、`on_chunk`、`on_error`、`on_close` | 每个流事件；`on_chunk` 仅对带文本的 `message` 事件 | 否，纯观察 | 记录日志，事件照常入队 |
| `SessionHook` | `on_start`、`on_finish`、`on_interrupt`、`on_close` | 会话开始、到达终态、本地中断、关闭 | 否，纯观察 | 记录日志 |
| `ToolExecutionHook` | `before`、`takeover`、`after` | 权限判定通过之后、执行前后 | 是：改写调用、替代执行、改写结果 | `before`/`takeover` 异常变成失败结果；`after` 异常只记录日志 |
| `PermissionHook` | `on_permission`、`evaluate` | 每次工具调用的权限判定 | 是：返回 `ALLOW`/`DENY`/`ASK` | 判定按 `DENY` 处理，原因文本为 `Permission check failed: ...` |

所有 Hook 方法的签名都是 `async def`；调度链通过 `maybe_await` 兼容直接返回值的同步实现。Hook 可以注册在 Agent 级（`TaiyiAgent(stream_hooks=...)`、`tool_hooks`、`permission_hooks`、`session_hooks`，或 `agent.on_stream()` / `on_tool()` / `on_permission()` / `on_session()`），也可以注册在会话级（`agent.session(session_id, tool_hooks=[...])` 等同名关键字）。同一类 Hook 按「Agent 级在前、会话级在后」的顺序执行。

Hook 是观察者与受信扩展代码，不是并发消费通道：注册 `StreamHook` 后，调用方仍然通过 `async for event in session.chat(...)` 消费同一个事件流；SDK 不为 Hook 另建无界后台任务，Hook 抛出的异常不会中断会话。

## 流与会话 Hook

```python
import asyncio
import os

from taiyiagent import SessionHook, StreamHook, TaiyiAgent


class LoggingStreamHook(StreamHook):
    async def on_chunk(self, session_id: str, chunk: str) -> None:
        print(chunk, end="", flush=True)

    async def on_error(self, session_id: str, error: BaseException) -> None:
        print(f"stream failed: {type(error).__name__}")


class LifecycleHook(SessionHook):
    async def on_start(self, session_id: str) -> None:
        print(f"session started: {session_id}")

    async def on_finish(self, session_id: str) -> None:
        print(f"session finished: {session_id}")


async def main() -> None:
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ["TAIYIFLOW_FLOW_ID"],
    ) as agent:
        agent.on_stream(LoggingStreamHook()).on_session(LifecycleHook())
        session = agent.session()
        async for event in session.chat("你好"):
            pass  # 事件仍由这里消费；StreamHook 只是同时观察


if __name__ == "__main__":
    asyncio.run(main())
```

- `on_event` 先于 `on_chunk` 触发；`on_chunk` 只在 `event.message_text` 不为 `None` 时触发，文本只来自文本型 `data.chunk`。
- `on_close(session_id, reason)` 在流关闭时触发；`on_error` 在流错误时触发，随后通常还有一次 `on_close`。
- `on_finish` 在会话到达终态时触发（早于 `on_close`），此时后台进程仍可被后续运行读取；`on_close` 对应会话真正关闭。
- 会话状态、事件类型与流式消费的细节见[智能体与会话](agent-and-session.md)。

## 一次工具调用的完整时序

工具事件（`client_tool`、`mcp_tool`、`built_in`）到达后，会话状态转为 `TOOL_CALLING`，调度在一个独立任务中并发进行，生产任务继续读取事件流——否则等待审批的工具会阻塞生产者，调用方在消费回调里调用 `pause()`/`cancel()` 时会死锁。

```mermaid
sequenceDiagram
    participant M as 平台/模型
    participant S as AgentSession 生产任务
    participant D as ToolDispatcher
    participant G as 权限判定
    participant C as 调用方消费循环
    participant X as 插件或 takeover
    participant O as Outbox 与 REST
    M->>S: client_tool 事件
    S->>D: 创建调度任务
    D->>G: 能力快照、请求模式检查、权限判定
    G->>G: 判定为 ASK，登记待审批
    S->>C: 工具事件入队（审批已登记）
    C->>G: session.approve(call_id)
    G-->>D: ALLOW
    D->>D: ToolExecutionHook.before
    D->>X: takeover 或插件执行
    D->>D: ToolExecutionHook.after
    D->>O: 先写 Outbox，再 POST 结果
    O-->>M: /api/v1/agents/client/call/result
```

上图以 `ASK` 为例；判定为 `ALLOW` 时没有审批环节，判定为 `DENY` 时直接得到失败结果并进入回报。

调度链各环节按固定顺序执行，任一环节产生失败结果即直接进入回报，不再执行后续环节：

1. **能力快照**：工具名必须出现在本次请求的 `available_tools` 快照里（接受 `c_local_<name>` 写法），否则失败：`Tool is not present in the capability snapshot`。
2. **请求模式**：`ask`/`plan` 模式下，写操作类工具直接失败：`Mutating tools are disabled in ask mode`。写操作的判定使用黑名单（见下文），不受 `READONLY` 白名单影响。
3. **权限判定**：策略级 `PermissionHook` 与追加的 `permission_hooks` 依次判定，任一返回 `DENY` 即失败，失败文本就是判定的 `reason`（缺省为 `Permission denied`）。`ASK` 在此处阻塞等待 `approve()`/`deny()`。
4. **`before`**：按注册顺序执行；返回 `None` 表示取消调用（`Tool call cancelled by before hook`），返回新的 `ToolCall` 则替换后续执行所用的调用；抛异常则失败（`Before hook failed: ...`，异常文本经脱敏）。
5. **`takeover` 或插件执行**：按注册顺序调用 `takeover`，第一个返回非 `None` 的结果生效并停止；全部返回 `None` 时交给 `PluginManager` 执行已注册的处理函数。
6. **`after`**：按注册顺序执行，返回非 `None` 的结果替换当前结果；抛异常只记录日志，当前结果保留。
7. **回报**：结果先写入有界 Outbox，再经 `POST /api/v1/agents/client/call/result` 回报平台。工具结果只走这条 REST 通路，不在对话 WebSocket 上增加回传旁路。

工具事件进入调用方队列之前，调度任务会先让审批请求登记完成（有界让步几轮），因此消费循环读到工具事件后可以立即 `approve(call_id)`。

### ToolExecutionHook：before、takeover、after

| 方法 | 入参 | 返回值语义 |
|------|------|------------|
| `before(session_id, tool_call)` | 模型发出的原始调用（权限判定所依据的对象） | 返回 `ToolCall`：替换后续执行用的调用；返回 `None`：取消调用并形成失败结果 |
| `takeover(session_id, tool_call)` | `before` 改写后的调用 | 返回 `ToolResult`：以它作为最终结果，不再执行插件；返回 `None`：不接管 |
| `after(session_id, tool_call, result)` | 实际执行的调用与当前结果 | 返回 `ToolResult`：替换结果；返回 `None`：保留原结果 |

`takeover` 返回 `None` 与非 `None` 的差别是「是否接管执行」：返回 `None` 时同一个 Hook 对后续 Hook 与插件执行不产生任何影响；返回非 `None` 时插件处理函数根本不会被调用，适合把某个工具名映射到本地实现、缓存或内部系统。

```python
from taiyiagent import TaiyiAgent, ToolCall, ToolExecutionHook, ToolResult


class LocalToolHook(ToolExecutionHook):
    async def takeover(self, session_id: str, tool_call: ToolCall) -> ToolResult | None:
        if tool_call.name != "local_echo":
            return None  # 不接管，交给其他 Hook 或已注册的处理函数
        return ToolResult.ok(tool_call.id, {"echo": tool_call.arguments_dict})


agent = TaiyiAgent(
    ...,
    tool_hooks=[LocalToolHook()],
)
```

这与仓库示例 `examples/tool_takeover.py` 一致。`ToolResult` 有三个构造入口：`ToolResult.ok(call_id, result)`（成功）、`ToolResult.fail(call_id, error)`（失败，`error` 文本会回传给模型）、`ToolResult.suspended(...)`（挂起，见[内置工具插件](plugins.md#挂起工具-suspend)）。非挂起结果必须带明确的 `success`，否则回报阶段抛 `ToolExecutionError` 并使会话失败。

### 注册自定义工具

```python
from taiyiagent import TaiyiAgent, ToolCall, ToolDefinition, ToolExecutionContext, ToolResult


async def business_lookup(context: ToolExecutionContext, call: ToolCall) -> ToolResult:
    # 同步函数同样可用；返回非 ToolResult 的值会被包装为成功结果
    return ToolResult.ok(call.id, {"session": context.session_id})


agent = TaiyiAgent(
    ...,
    tool_hooks=[LocalToolHook()],
)
agent.register_tool(
    "business_lookup",
    business_lookup,
    definition=ToolDefinition(
        name="business_lookup",
        description="查询内部业务系统",
        input_schema={
            "type": "object",
            "properties": {"keyword": {"type": "string"}},
            "required": ["keyword"],
        },
    ),
    max_execution_time=120.0,  # 可选，必须为正数
)
```

`ToolExecutionContext` 携带本次调用的运行上下文，处理函数据此定位资源：

| 字段 | 说明 |
|------|------|
| `session_id` / `run_id` / `message_id` | 会话、运行与消息标识 |
| `flow_id` | 当前业务 Flow |
| `request_mode` | `ask` / `plan` / `agent` |
| `chat_request` | 本次运行的首帧请求快照（只读使用） |
| `allowed_tools` | 能力快照中的工具名集合 |
| `workspace` | 本会话的工作目录（配置根目录下的会话子目录） |
| `cancellation_requested` | 返回当前运行是否已请求取消的回调 |
| `capabilities` | 附加能力信息（技能名、推理与模型快照等） |

自定义工具与内置工具、HTTP MCP、stdio MCP 使用同一权限、Hook、并发、取消和回报链。自定义工具名不在只读白名单内：`READONLY` 策略下它不会出现在工具目录里，模型若发出该调用也会被拒绝（显式 `allow` 规则只豁免执行判定，不改变目录过滤）。自定义工具若产生外部副作用，必须自行保证幂等并与平台对账，不能依赖「结果回报失败后重跑」来修复。

## 权限判定

### 三档策略

| 策略 | 只读白名单内工具 | 写操作（黑名单） | 未分类工具（MCP `c_*`、自定义注册等） |
|------|------------------|------------------|------------------------------------------|
| `READONLY` | 放行 | 拒绝 | **拒绝**（fail-closed），显式 `allow` 规则可豁免 |
| `CONFIRM`（默认） | 放行 | ASK，等待裁决 | 放行 |
| `AUTO` | 放行 | Shell 过高危守卫后放行；`write_file`/`file_edit` 仍按 `write_confirmation` 决定；其余写操作放行 | 放行 |

写操作黑名单（`PermissionPolicy.is_mutating`）：`shell`、`bash`、`execute_command`、`shell_exec`、`process_stop`、`process_cleanup`、`task_stop`、`task_delete`、`task_cleanup`、`todo_write`、`schedule_create`、`schedule_update`、`schedule_delete`、`schedule_toggle`、`skill_create`、`skill_upload`、`skill_delete`、`file_edit`、`write_file`、`document_unstructured`、`run_subtask`、`request_user_action`。

`READONLY` 采用只读白名单而不是黑名单，原因在于黑名单只能列出 SDK 已知的写工具：MCP 工具、自定义注册工具和将来新增的工具都不在名单里，黑名单语义下它们会被静默放行。白名单收录 SDK 实际注册的只读工具：`read_file`、`glob_files`、`search_files`、`list_files`、`search`、`grep`、`task_list`、`task_output`、`process_list`、`process_output`、`ask_user`、`skill_list`、`skill_fetch`、`image_understanding`、`audio_understanding`、`video_understanding`、`schedule_list`、`schedule_runs`、`session_context`，以及浏览器/桌面端的只读后缀工具（`taiyiflow-in-chrome__` 前缀下的 `tabs_context`、`read_text`、`read_console`，`taiyiflow-computer__` 前缀下的 `displays_context`、`windows_context`、`screenshot`）。名单外的名称一律拒绝，并且不会出现在发给模型的工具目录里。

逃生通道是显式 `allow` 规则：`PermissionRule(PermissionRuleAction.ALLOW, tool_name="c_server_tool")`。它的作用范围需要看清——白名单拒绝位于规则匹配之后，所以规则能豁免**未分类工具**的执行判定；但黑名单内的写工具（如 `shell`）在规则匹配之前就已被 `READONLY` 拒绝，`allow` 规则对它们无效。另外工具目录的过滤不读取规则：`READONLY` 下名单外工具仍然不会提供给模型。因此要在只读部署里使用 MCP 或自定义工具，实际可行的方式是提供自定义 `PermissionHook`、按类别放宽 `category_policies`，或改用其他档位并辅以 `deny`/`ask` 规则收紧。此前依赖「`READONLY` + MCP/自定义工具放行」的部署需要按此调整。

### PermissionGate 的判定顺序

`TaiyiAgent` 默认安装内置 `PermissionGate` 作为策略级判定，按下面的顺序做出第一个决定：

```mermaid
flowchart TD
    A["工具调用"] --> B{"浏览器/桌面工具?"}
    B -->|"是"| BR["deny/ask 规则 → 只读后缀放行 →<br/>READONLY 拒绝 → allow 规则 → browser_permission_mode"]
    B -->|"否"| C{"READONLY 且为写工具?"}
    C -->|"是"| D1["DENY"]
    C -->|"否"| E{"write_file / file_edit?"}
    E -->|"是"| WC["deny 规则 → DENY<br/>write_confirmation=direct → ALLOW<br/>否则 ASK"]
    E -->|"否"| F{"显式 deny / ask 规则?"}
    F -->|"deny"| D2["DENY"]
    F -->|"ask"| K1["ASK"]
    F -->|"无"| G{"命令不可完全解析?"}
    G -->|"是"| OP["AUTO：只过高危守卫<br/>其他档位：ASK"]
    G -->|"否"| H{"显式 allow 规则?"}
    H -->|"是"| L1["ALLOW"]
    H -->|"否"| I{"READONLY 名单外?"}
    I -->|"是"| D3["DENY"]
    I -->|"否"| J{"AUTO?"}
    J -->|"是"| AU["过高危守卫与加载器 env 守卫<br/>通过则 ALLOW"]
    J -->|"否"| K{"写操作?"}
    K -->|"否"| L2["ALLOW"]
    K -->|"是"| K2["ASK"]
```

几点直接来自这个顺序的事实：

- `write_file`/`file_edit` 走独立分支：`CONFIRM` 档下即使配置了 `allow` 规则也会 ASK，只有 `write_confirmation=DIRECT` 才直接放行；`AUTO` 档同样如此。想让自动模式真正自动写文件，必须同时设置 `write_confirmation=direct`。
- 显式 `deny`/`ask` 规则先于 AUTO 守卫和 `allow` 规则，优先级最高；规则命中 `deny` 时，原因文本（形如 `命令 "..." 命中权限规则 (deny)`）作为工具失败文案回传模型。
- 显式 `allow` 规则命中时跳过 AUTO 守卫，但前提是命令可被完全解析；不可解析的命令在 AUTO 下仍要过高危守卫，在其他档位下一律 ASK 并附原因（`命令无法完全解析 (...)，需确认未覆盖的命令规则`）。
- 工具目录的可见性与判定同步：`READONLY` 下名单外工具不提供给模型，`ask`/`plan` 模式下写操作类工具不提供，需要平台特性支持的工具（如媒体理解）在 Flow 元数据不满足时也不提供。

### 细粒度配置：PermissionSettings

```python
from taiyiagent import (
    PermissionPolicy,
    PermissionRule,
    PermissionRuleAction,
    PermissionSettings,
    TaiyiAgent,
    ToolCategory,
)


agent = TaiyiAgent(
    ...,
    permission_policy=PermissionPolicy.CONFIRM,
    permission_settings=PermissionSettings(
        policy=PermissionPolicy.CONFIRM,
        rules=[
            PermissionRule(PermissionRuleAction.DENY, tool_name="shell", command_prefix="rm "),
            PermissionRule(PermissionRuleAction.ALLOW, tool_name="shell", command_prefix="git "),
        ],
        category_policies={ToolCategory.SHELL: PermissionPolicy.AUTO},
    ),
)
```

| 字段 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `policy` | `PermissionPolicy` | `READONLY` | 基础档位。`TaiyiAgent` 未传 `permission_settings` 时自动按 `permission_policy`（默认 `CONFIRM`）生成 |
| `rules` | `PermissionRule` 序列 | 空 | 规则列表；原始字符串配置可用 `PermissionRule.of(action, tool_name, command_prefix)` 归一（未知 action 按 `ask`，两个选择器都为空的条目丢弃） |
| `write_confirmation` | `WriteConfirmation` | `CONFIRM` | `file_edit`/`write_file` 的写确认：`DIRECT` 直接放行，`CONFIRM` 进入 ASK |
| `browser_permission_mode` | `BrowserPermissionMode` | `ASK` | 浏览器写操作：`ASK`、`FOLLOW_A_PLAN`（仅在 `CONFIRM` 档下 ASK）、`SKIP_ALL_PERMISSION_CHECKS` |
| `category_policies` | `{ToolCategory: PermissionPolicy}` | 空 | 按类别覆盖基础档位，类别由工具名前缀推导：`shell`（`shell*`、`process_*`、`task_stop/delete/cleanup`）、`file`（`read_file`、`write_file`、`file_edit`、`glob_files`、`search_files`、`document_unstructured`）、`browser`、`skill`（`skill_*`）、`schedule`（`schedule_*`） |

规则匹配与优先级：

- `PermissionRule(action, tool_name="", command_prefix="")`。`tool_name` 精确匹配（不区分大小写）；`command_prefix` 会按分词拆成「可执行名 + 前若干个参数」，与命令分析得到的每个候选逐一比对，参数逐项相等即命中。只带 `command_prefix` 的规则只对带命令文本的调用（Shell 类工具）生效。
- 多条规则命中时，任一 `DENY` 即为 `DENY`；否则任一 `ASK` 即为 `ASK`；否则取 `ALLOW`。
- `category_policies` 不影响 `write_file`/`file_edit` 的写确认分支。

设置不可变：`PermissionSettings` 在构造时拷贝规则与映射，只能在构造层或 Worker YAML 中修改；技能正文、模型参数和运行中的会话都没有修改权限的通道。需要注意，传入 `permission_settings` 后门禁判定以它的 `policy` 为准，而工具目录过滤仍按 `permission_policy` 执行——两者应保持一致，否则会出现「目录里给了模型、调用时却被拒绝」或相反的情况。

### Shell 命令的静态分析与 AUTO 守卫

权限判定不执行命令，而是对调用参数做静态分析：结构化形式（`command` + `args`）直接把 argv 作为字面量；字符串形式按 shell 分词规则切分引号与转义，并按 `;`、`|`、`&&`、换行拆成多段，对 `env`、`command`、`exec`、`nohup`、`time`、`builtin` 做解包，对 `sh -c`、`bash -c`、`cmd /c`、`powershell -Command` 的脚本体递归分析。分析有预算：嵌套深度 4、候选命令 64 个、输入长度 64 KiB；出现未闭合引号、命令替换、命令位置的变量展开、子 shell、超预算等情况时命令被标记为「不可完全解析」并带上原因。

`AUTO` 档对分析出的每个候选命令应用高危守卫：关机/重启、`sudo`、`dd` 写设备文件、递归删除系统目录或用户目录、fork bomb、反向 shell、下载外部文件、覆盖或截断敏感文件、全局可读写权限变更等，并覆盖 Windows 与 PowerShell 的对应形式。间接执行载荷同样拦截：

- `find -exec/-execdir/-ok/-okdir` 与 `find -delete` 一律拒绝——实际执行的子命令无法可靠核实。
- `git -c` / `--config-env` 注入可执行配置键按三层矩阵拒绝（大小写不敏感）：17 个固定键（`core.editor/pager/sshCommand/fsmonitor/askpass/gitProxy/hooksPath/alternateRefsCommand`、`diff.external`、`sequence.editor`、`interactive.diffFilter`、`gpg.program`、`gpg.ssh.program`、`sendemail.sendmailcmd`、`uploadpack.packObjectsHook`、`instaweb.httpd`、`man.cmd`）；整段前缀 `alias.`、`credential.`、`pager.`；8 个子键族（`filter.*.clean/smudge/process`、`diff.*.textconv/command`、`difftool.*.cmd`、`mergetool.*.cmd/path`、`browser.*.cmd/path`、`man.*.cmd/path`、`merge.*.driver`、`tar.*.command`）。`--config-env` 命中即拒，因为它的值是环境变量名，真实载荷不在 argv 中。
- 显式 `env` 参数中的加载器类变量（`LD_*`、`DYLD_*`、`NODE_OPTIONS`、`NODE_PATH`、`PYTHON*`、`PERL5*`、`BASH_ENV`、`GIT_CONFIG_*`、`GIT_SSH*` 等）命中即拒绝：这类变量能在被分析的命令之外加载任意代码。

良性用法（`find . -name '*.py'`、`git -c color.ui=always status`、`git --config-env user.name=NAME_ENV commit`）不受影响。确需被拦形式时切换到 `CONFIRM` 档由用户裁决，或配置显式 `allow` 规则。守卫只在 `AUTO` 档生效，它是对已知危险形式的拦截，不是沙盒。

### 本地 ASK 审批

默认策略返回 `ASK` 后，调用在会话级登记等待，直到收到裁决或超时：

```python
from taiyiagent import EventType


async def consume(session) -> None:
    async for event in session.chat("把当前目录的文件整理成清单并保存为 list.md"):
        if event.message_text is not None:
            print(event.message_text, end="")
        elif event.event in {EventType.CLIENT_TOOL, EventType.MCP_TOOL, EventType.BUILT_IN}:
            function = event.data["function"]
            if function["name"] == "write_file":
                session.approve(function["id"])
            else:
                session.deny(function["id"], "only write_file is allowed in this demo")
```

| 结局 | 工具收到的结果 | 说明 |
|------|----------------|------|
| `session.approve(call_id)` | 正常执行 | 审批请求在工具事件对消费者可见之前已登记，读到事件即可裁决 |
| `session.deny(call_id, reason)` | 失败，错误文本为 `reason` | `reason` 为空白时使用 `Permission denied by user`；该文本回传模型 |
| 等待超时（`permission_timeout`，默认 300 秒） | 失败，错误文本为带工具名与等待时长的超时说明 | 文案提示模型换用不需要确认的方案；`permission_timeout=0` 表示永不超时 |
| 会话被暂停、取消、本地中断或失败 | 不再执行，结果不回报 | 所有待审批项一并拒绝，在途调度任务同时取消；平台上未完成的调用由服务端在其暂停/取消检查点标记为已取消 |
| 未知或重复的 `call_id` | `approve()`/`deny()` 返回 `False` | `False` 表示回执无效，不表示「拒绝成功」 |

超时在实现上按拒绝处理，但对模型表现为一段明确的超时说明而不是用户拒绝，模型可据此选择其他方案。等待期间流保持打开，流看门狗改用工具周期（默认不低于 31 分钟），不会因等待审批而触发空闲超时。

### 策略级 permission_hook 与追加 permission_hooks

两者不是同一层：

- `TaiyiAgent(permission_hook=...)` 是**策略级**入口，完全替换内置 `PermissionGate`：此后 `permission_settings` 的规则与档位不再参与判定，`permission_policy` 只剩工具目录过滤。DigitalWorker 用这个入口接入平台审批，避免平台裁决之前被本地 ASK 等待阻断。
- `agent.on_permission(hook)` / `TaiyiAgent(permission_hooks=[...])` 是**追加**的 Hook，在策略级判定未拒绝之后才执行。策略级返回 `ASK` 时，等待裁决发生在追加 Hook 之前；因此追加 Hook 只能「更严」（把放行改为拒绝），不能把 `ASK` 或 `DENY` 放宽为放行。每个追加 Hook 的 `evaluate()` 也受 `permission_timeout` 约束。

```python
from taiyiagent import PermissionDecision, PermissionHook


class DenyShell(PermissionHook):
    async def on_permission(self, session_id: str, tool_call):
        if tool_call.name in {"shell", "bash", "execute_command", "shell_exec"}:
            return PermissionDecision.DENY
        return PermissionDecision.ALLOW


# 追加：在默认 PermissionGate 之后执行，只用于额外收紧
agent.on_permission(DenyShell())
```

自定义 `PermissionHook` 需要注意：基类 `on_permission` 的默认实现按 `READONLY` 策略判定，未覆写时名单外工具全部拒绝；需要携带原因文本时覆写 `evaluate()` 返回 `PermissionResult(decision, reason)`。平台侧的审批、待办与通知流程见[数字员工](digital-worker.md)。

## 工具结果回报

回报载荷包含 `flow_id`、`session_id`、`message_id`、`run_id`、`call_id` 以及 `success`/`result`/`error_message`；挂起结果只携带 `suspend` 节点。回报先写入 Outbox 再发送，网络失败时补传的是已保存的结果，不会重新执行工具：

- 平台返回 400 且错误码为 `tool_call_paused` 或 `tool_call_cancelled`：该调用已被平台作废（用户暂停或取消），记录直接丢弃。
- 401、403、408、429、5xx 及网络错误：重试。单次回报最多连续重试 3 次，间隔从 0.5 秒起指数退避（上限 300 秒）；记录级重试预算为 32 次，耗尽后进入死信。
- 其他 4xx（如 `tool_call_success_required`、`invalid_suspend_payload`）：确定性的请求缺陷，直接进入死信，不重试。
- 同一 `call_id` 的结果冲突时进入死信。会话在暂停、取消或中断之后产生的迟到结果不会回报。

Outbox 默认在内存中，容量 1000 条、单条 1 MiB、总量 16 MiB；配置 `state_dir` 后落盘。死信对账、补传与 `state_dir` 的使用见[执行控制与恢复](execution-control.md#工具结果-outbox)，报错排查见[故障排查](troubleshooting.md#工具结果回报失败与-outbox)。不得通过重跑工具来修复回报失败。

## 安全要点与常见误区

- **把 workspace 路径限制当作沙盒**。File/Search 的工作目录限制与 Shell 的 `cwd` 限制只是 SDK 自身的路径校验；一个已放行的程序仍能访问其操作系统权限范围内的任何资源。生产部署需要独立低权限用户与进程隔离，见[部署](deployment.md)。
- **以为 `AUTO` 等于全自动**。`AUTO` 只对 Shell 应用高危守卫，`write_file`/`file_edit` 在默认 `write_confirmation` 下仍会 ASK；被守卫拦截的命令在 `AUTO` 下直接拒绝而不是转人工。
- **在 `READONLY` 下期望 MCP 或自定义工具可用**。它们不在只读白名单内：工具目录不提供，调用也会被拒绝；`allow` 规则只豁免执行判定。需要使用时应替换或放宽判定入口，见[三档策略](#三档策略)。
- **以为 `before` 能放宽权限**。权限判定依据的是模型发出的原始调用；`before` 改写后的调用不再重新判定。因此 `ToolExecutionHook` 属于受信代码，不要用它把调用改写为权限更宽的工具。
- **同时配置 `permission_settings` 与不一致的 `permission_policy`**。门禁按前者、目录过滤按后者，不一致会让模型看到的工具与实际可调用的工具不一致。
- **用追加的 `permission_hooks` 实现「放行」**。追加 Hook 在策略级判定之后运行，无法把 `ASK`/`DENY` 改为放行；需要替换判定逻辑时使用策略级 `permission_hook`。
- **让处理函数返回不带 `success` 的 `ToolResult`**。非挂起结果必须经 `ToolResult.ok` 或 `ToolResult.fail` 构造，否则回报阶段抛 `ToolExecutionError` 并使会话失败。
