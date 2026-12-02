# 钩子（Hook）体系与权限审批

Hook 是 SDK 的扩展点。流 Hook 与会话 Hook 观察同一事件流和生命周期，不创建竞争消费通道；工具与权限 Hook 位于统一执行链中。

## 四类 Hook

| Hook | 主要方法 | 用途 |
|------|----------|------|
| `StreamHook` | `on_chunk`、`on_event`、`on_error`、`on_close` | 观察流事件 |
| `ToolExecutionHook` | `before`、`takeover`、`after` | 修改、接管或观察工具调用 |
| `PermissionHook` | `on_permission` | 返回 `ALLOW`、`DENY` 或 `ASK` |
| `SessionHook` | `on_start`、`on_finish`、`on_interrupt`、`on_close` | 观察会话生命周期 |

所有 Hook 方法均为异步方法。Hook 异常不会另建无界后台任务；资源清理由所属 Agent 或 Session 负责。

## 流观察

```python
from taiyiagent import StreamHook


class LoggingStreamHook(StreamHook):
    async def on_chunk(self, session_id: str, chunk: str) -> None:
        print(chunk, end="", flush=True)

    async def on_error(self, session_id: str, error: BaseException) -> None:
        print(f"stream failed: {type(error).__name__}")


agent.on_stream(LoggingStreamHook())
```

即使注册 StreamHook，调用方仍通过 `async for event in session.chat(...)` 消费同一事件流。

## 工具执行链

```text
默认权限策略或 permission_hook
    -> 追加 permission_hooks
    -> ToolExecutionHook.before
    -> takeover 或内置/自定义工具
    -> ToolExecutionHook.after
    -> REST 工具结果回报
```

`before` 返回修改后的 `ToolCall`；`takeover` 只有返回非 `None` 才接管；`after` 可观察或修改 `ToolResult`。

```python
from taiyiagent import ToolExecutionHook, ToolResult


class ToolHook(ToolExecutionHook):
    async def takeover(self, session_id: str, tool_call):
        if tool_call.name != "business_lookup":
            return None
        return ToolResult(
            tool_call_id=tool_call.id,
            success=True,
            result={"source": "business-system"},
        )


agent.on_tool(ToolHook())
```

工具结果只通过 `POST /api/v1/agents/client/call/result` 回报，不在对话 WebSocket 首帧之后增加回传旁路。

## 权限策略

| 策略 | 只读白名单内工具 | 写操作（黑名单） | 名单外未分类工具 |
|------|------------------|------------------|------------------|
| `READONLY` | 放行 | 拒绝 | **拒绝**（fail-closed） |
| `CONFIRM` | 放行 | ASK，等待裁决 | 放行 |
| `AUTO` | 放行 | 放行（过高危守卫） | 放行（过高危守卫） |

默认是 `CONFIRM`。写工具包括 Shell、写文件、文件编辑、技能管理、`run_subtask` 与浏览器变更操作等；浏览器读取工具按只读处理。

`READONLY` 为只读白名单制（跨 SDK 提案 H1）：白名单收录 SDK 实际注册的只读工具（`read_file`、`glob_files`、`search_files`、`list_files`、`search`、`grep`、`task_list`、`task_output`、`process_list`、`process_output`、`ask_user`、`skill_list`、`skill_fetch`、`image_understanding`、`audio_understanding`、`video_understanding`、`schedule_list`、`schedule_runs`、`session_context`）与浏览器/桌面只读后缀工具；MCP 工具（`c_*`）、自定义注册工具与其他未知名称一律拒绝，工具目录同步隐藏。

**迁移提示（破坏性收紧）**：此前依赖「`READONLY` + MCP/自定义工具放行」的部署，升级后这些调用会被拒绝。逃生通道：为该工具配置显式 `allow` 规则（`PermissionRule(PermissionRuleAction.ALLOW, tool_name="c_server_tool")`，白名单拒绝判定位于规则匹配之后），或提供自定义 `PermissionHook`；也可按类别用 `category_policies` 放宽。`CONFIRM` 的 ASK 范围与 ask/plan 请求模式过滤维持写操作黑名单语义，不受影响。

### 细粒度权限设置

`PermissionSettings` 在三档策略之上提供规则级配置，由内置 `PermissionGate` 执行：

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
    permission_settings=PermissionSettings(
        policy=PermissionPolicy.CONFIRM,
        rules=[
            PermissionRule(PermissionRuleAction.DENY, tool_name="shell", command_prefix="rm "),
            PermissionRule(PermissionRuleAction.ALLOW, tool_name="shell", command_prefix="git "),
        ],
        category_policies={ToolCategory.SHELL: PermissionPolicy.CONFIRM},
    ),
)
```

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `policy` | `READONLY` | 基础档位；`TaiyiAgent` 未传 settings 时按 `permission_policy`（默认 `CONFIRM`）生成 |
| `rules` | 空 | `PermissionRule(action, tool_name, command_prefix)`；原始字符串配置经 `PermissionRule.of()` 归一（非法 action→`ask`，空选择器丢弃） |
| `write_confirmation` | `CONFIRM` | `file_edit`/`write_file` 写确认：`direct` 直接放行，`confirm` 进入 ASK |
| `browser_permission_mode` | `ASK` | 浏览器工具：`ask`、`follow_a_plan`、`skip_all_permission_checks` |
| `category_policies` | 空 | 按工具类别（`shell`/`file`/`browser`/`skill`/`schedule`）覆盖基础档位 |

决策顺序：浏览器分支 → READONLY 拒写（黑名单内写工具）→ 写确认（deny 规则 → direct 放行 → ask）→ 显式 deny/ask 规则 → 不可解析命令 → 显式 allow 规则 → READONLY 白名单外拒绝 → AUTO 高危守卫 → 非写操作放行 → ASK。显式 deny/ask 规则先于 AUTO 豁免；显式 allow 规则先于 READONLY 白名单拒绝（豁免通道）；规则命中 deny 时其 reason 作为工具错误文本回传模型。

AUTO 档的 Shell 命令经过静态分析与高危命令守卫（shutdown/reboot/sudo/dd 写设备文件/rm 系统目录/fork bomb/反向 shell 等，含六类绕过加固，刻意严于 Electron）。间接执行载荷同样拦截（跨 SDK 提案 M2）：`find -exec/-execdir/-ok/-okdir` 与 `find -delete` 一律拒绝（保守粒度）；`git -c`/`--config-env` 注入可执行配置键按三层矩阵拒绝（对齐 Electron `ff1c50e2` / Java `a80fcd2`，大小写不敏感）：

- **17 个固定键**（精确匹配）：`core.editor/pager/sshCommand/fsmonitor/askpass/gitProxy/hooksPath/alternateRefsCommand`、`diff.external`、`sequence.editor`、`interactive.diffFilter`、`gpg.program`、`gpg.ssh.program`、`sendemail.sendmailcmd`、`uploadpack.packObjectsHook`、`instaweb.httpd`、`man.cmd`。
- **整段前缀**：`alias.`、`credential.`、`pager.`（段内子键可嵌任意子串，如 `credential.<url>.helper`、`pager.<cmd>`，逐键穷举不可靠）。
- **8 个子键族**：`filter.*.clean/smudge/process`、`diff.*.textconv/command`、`difftool.*.cmd`、`mergetool.*.cmd/path`、`browser.*.cmd/path`、`man.*.cmd/path`、`merge.*.driver`、`tar.*.command`。

`--config-env` 命中注入键**直接拒绝**——其值是环境变量名而非配置值，真实载荷在 argv 中不可见，`!` 前缀复查无法覆盖；`-c` 的 `!` 前缀 alias 定义体另按现有守卫递归复查。良性用法（`find . -name '*.py'`、`git -c color.ui=always status`、`git --config-env user.name=NAME_ENV commit`）不受影响；确需被拦形式时切换到 `CONFIRM` 或配置显式 allow 规则。静态不可解析的命令（未闭合引号、命令替换、变量展开、超尺寸等）在 AUTO 档仍过守卫，其余档位 ASK 并附原因。

设置不可变：规则只能在配置层修改，技能正文与模型参数不能反向修改权限设置。工作目录限制不是操作系统沙盒，SDK 不伪装沙盒隔离。

```python
from taiyiagent import PermissionDecision, PermissionHook


class Permission(PermissionHook):
    async def on_permission(self, session_id: str, tool_call):
        if tool_call.name == "shell":
            return PermissionDecision.DENY
        return PermissionDecision.ALLOW


agent.on_permission(Permission())
```

### 本地 ASK 审批

默认策略返回 ASK 后，调用进入会话级等待：

```python
session.approve(call_id)
session.deny(call_id, "not allowed")
```

批准后才执行；拒绝或超时形成失败工具结果并回报平台。超时不是 DENY：失败结果携带显式超时文案（工具名、等待时长与换方案提示）；`permission_timeout=0` 表示永不超时。排队期间失效的审批项会被清队，未知或重复回执返回 `False`。

### 策略级 permission_hook

构造 `TaiyiAgent(permission_hook=...)` 会替换默认本地策略入口，适合把审批委托给平台：

```python
agent = TaiyiAgent(
    ...,
    permission_policy="confirm",
    permission_hook=platform_permission_hook,
)
```

这与 `on_permission()` / `permission_hooks` 不同，后者是在默认策略之后追加 Hook。显式 `permission_hook` 完全替换内置 `PermissionGate`。DigitalWorker 使用策略级入口接入平台审批，避免平台裁决之前被本地 ASK 等待阻断。

## 注册自定义工具

```python
from taiyiagent import ToolExecutionContext, ToolResult


async def business_lookup(context: ToolExecutionContext, call) -> ToolResult:
    return ToolResult(
        tool_call_id=call.id,
        success=True,
        result={"session": context.session_id},
    )


agent.register_tool("business_lookup", business_lookup)
```

自定义工具与内置工具、HTTP MCP、stdio MCP 使用同一权限、Hook、并发、取消和回报链。自定义工具若产生外部副作用，必须自行保证幂等键与平台对账，不能依赖结果回报失败后重跑来修复。

## Worker 审批

Worker 默认使用平台审批通道。平台通道需要 `approval-handler.on_permission()`；本地通道还需要 `approval-audit.record()` 完成平台审计。缺少必要适配器时写工具失败关闭，不会静默降级为无审计的本地批准。
