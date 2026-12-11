# 内置工具插件

内置工具通过 `PluginManager` 注册，实际调用统一经过 ToolDispatcher。默认启用内置工具，但 Shell 白名单为空，写操作仍受权限策略约束。

## 能力概览

| 能力 | 约束 |
|------|------|
| File | workspace 内读写与细粒度编辑，阻断路径穿越和符号链接逃逸 |
| Search | workspace 内文本/正则搜索（`search`/`grep`/`glob_files`），以及平台契约的 `search_files` |
| Shell | 显式命令白名单，不使用 `shell=True`，支持超时与取消 |
| 后台进程 | SDK 私有句柄、增量输出、有界缓冲和进程树清理 |
| 媒体理解 | 文档、图像、音频、视频经当前 Flow 上传后调用专用理解 Flow |
| 用户交互与辅助工具 | 按注册配置供应，不自动扩大请求权限 |

```python
from pathlib import Path
from taiyiagent import TaiyiAgent

agent = TaiyiAgent(
    ...,
    workspace=Path("./workspace"),
    allowed_shell_commands=("ls", "cat", "echo"),
    enable_builtin_tools=True,
)
```

只关闭 File/Search/Shell、保留媒体理解：

```python
agent = TaiyiAgent(
    ...,
    enable_builtin_tools=False,
    enable_media_tools=True,
)
```

## 文件与搜索边界

- 相对路径以配置的 workspace 为根，不接受逃逸 workspace 的路径。
- 符号链接解析后的真实路径仍必须位于 workspace 内。
- 工具输出与搜索结果有规模限制，不能作为无界文件传输通道。
- workspace 是应用层路径约束，不是操作系统级安全沙盒。

### read_file 读取契约

`read_file` 支持可选参数 `start_line`/`end_line`（1 起始的行窗口，越界返回空窗口）、`max_bytes`（输出上限，与构造层 `max_file_bytes` 取小）。编码自动探测：UTF-8（含 BOM）、UTF-16/32（含 BOM）、GBK、Big5 等，返回 `encoding` 标记；无法解码时安全失败。二进制文件（首 512 字节含 NUL 且无文本 BOM）返回 `binary: true` 与空 `content`，不报错。结果携带 `total_lines`/`total_bytes`/`sha256` 元数据；输出超限按 UTF-8 字符边界安全截断并标记 `truncated: true`，不会切断多字节字符。

### write_file 写入模式

`write_file` 支持可选 `mode`：

| mode | 行为 |
|------|------|
| `overwrite`（默认） | 原子替换目标文件，与既有行为一致 |
| `create` | 目标已存在时报错，不覆盖 |
| `append` | 追加到既有内容之后；目标不存在时创建 |

追加后的总大小仍受 `max_file_bytes` 限制；原子写与 workspace/符号链接守卫语义不变。

### file_edit 冲突诊断

`file_edit` 冲突（`STALE_CONTENT`/`MATCH_NOT_FOUND`/`AMBIGUOUS_MATCH`）的失败结果除 `status: "conflict"`、`reason`、`sha256_before` 外，还携带：

- `prefetched_read`：当前文件全文与 `encoding`/`total_lines`/`total_bytes`/`sha256`，模型无需再发一次 `read_file`。
- `nearest_excerpt`：与 `old_string` 首行最接近的带行号摘录（前后各 2 行）。
- `retry_hint.recommended_args`：可直接用于下一次 `file_edit` 的参数（含最新 `expected_sha256_before`；`AMBIGUOUS_MATCH` 时附 `replace_all: true` 建议）。

CRLF/LF 自适应与 `expected_sha256_before` 乐观并发校验语义保持不变。

## search_files 平台契约

`search_files` 按平台工具契约实现，参数使用线上 camelCase 拼写：

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `pattern` | 必填 | 搜索文本；`isRegexp=true` 时按正则解析，否则字面量 |
| `path` | `.` | 搜索根，必须位于 workspace 内；可以是单个文件 |
| `caseSensitive` | `true` | 大小写敏感 |
| `isRegexp` | `false` | 正则开关 |
| `includeHidden` | `false` | 包含点开头文件/目录；跳过目录清单不受此开关豁免 |
| `outputMode` | `content` | `content`/`files_with_matches`/`count`，未知值回落 `content` |
| `maxResults` | 200 | 硬上限 200；`<=0` 重置为 200 |
| `offset` | 0 | 仅 `content` 模式生效，负值归 0 |
| `glob` / `includePatterns` / `excludePatterns` | 空 | 相对搜索根的 posix 路径过滤 |

返回 `root`（搜索根等于 workspace 时为 `.`）、`engine: "python"`、`output_mode`、`total_matches`：

- `content`：`matches[{path, relative_path, line, text}]`（`path` 相对 workspace，`relative_path` 相对搜索根，`text` 去行尾空白）、`count`、`offset`、`has_more`。窗口写满 `maxResults` 即停止扫描，`has_more` 是「窗口写满」的启发式判断，`total_matches` 累计到停止点（含 offset 跳过的命中），不是全量精确值。
- `files_with_matches`：`files[{relative_path, count}]` 按路径排序，`count` 为文件数；窗口写满 `maxResults` 个文件即停止。
- `count`：`matches=[]`、`count=total_matches`，全量扫描不设窗口。

候选文件按路径排序后逐个处理：跳过目录清单（`node_modules`、`.git`、`.snz1dp` 等）始终剪枝；二进制扩展名与首 512 字节 NUL 探测跳过二进制文件；不跟随符号链接；读取失败的文件跳过。glob 翻译跟随 Java 实现（`**/` 可匹配零层目录，`+()|^$` 按字面量转义），不解析 `.gitignore`（与 Electron 的已记录差异）。

错误返回 `Search files failed: <原因>`，缺少 pattern 为 `Missing 'pattern' argument`，越界路径为 `Path escapes sandbox`。

## Shell 与后台进程

Shell 不使用系统 shell 字符串解析，白名单按可执行命令收敛。空白名单拒绝所有命令。工作目录限制不能阻止一个已允许的程序访问其操作系统权限范围内的其他资源。

`AUTO` 档高危守卫对间接执行载荷一律拦截（跨 SDK 提案 M2）：`find -exec/-execdir/-ok/-okdir`、`find -delete`，以及 `git -c`/`--config-env` 注入可执行配置键（17 固定键 + `alias./credential./pager.` 整段 + 8 子键族三层矩阵，`--config-env` 命中即拒；完整清单见[权限策略](hooks.md)）。即使 `find`/`git` 在白名单内，这些形式也会被拒绝；良性用法（`find . -name '*.py'`、`git log`）不受影响。

`AUTO` 档同时拦截显式 `env` 中的加载器类变量（`LD_*`/`DYLD_*`/`NODE_OPTIONS`/`PYTHON*`/`PERL5*`/`BASH_ENV`/`GIT_CONFIG_*`/`GIT_SSH*` 等）：这类变量可在被分析命令之外加载任意代码，命中即拒绝并提示切换确认模式；`CONFIRM` 档仍走 ASK 由用户裁决。

前台命令超时默认 30 秒，超时返回 `Command timed out after Ns`。构造层 `shell_command_timeout` 与 Worker YAML `tools.shell.command-timeout` 是同一能力的两层入口，必须为正。

### shell_exec 参数契约

| 参数 | 说明 |
|------|------|
| `command` | 必填。字符串形式经 `shlex.split` 解析；也可与 `args` 组合为结构化形式 |
| `args` | 可选字符串数组。提供时 `command` 必须是单个可执行名，argv 逐项字面量传递，不经 shell 再解析；AUTO 守卫按结构化 argv 分析 |
| `env` | 可选显式环境变量映射，与进程环境合并；敏感值走统一脱敏链，不落日志 |
| `stdin` | 可选文本，直接送入子进程标准输入（与 `stdinPrompt` 互斥） |
| `stdinPrompt` | 可选输入提示，经配置的 `UserInteractionHandler` SPI 收集一行输入；未配置处理器时安全失败 |
| `timeout` | 可选按调用超时秒数（正数，上限 6000），覆盖构造层默认值 |
| `workingDirectory` / `working_directory` / `cwd` | 工作目录，三种拼写等价（前者优先），仍限制在 workspace 内 |
| `background` / `taskName` | 转后台任务并返回私有句柄；`taskName` 仅作展示标记 |
| `expectJson` | 前台输出尝试 JSON 解析，结果附 `json` 字段（解析失败不报错） |
| `scan_workspace` / `scanWorkspace` | 是否做工作区扫描审计，见下节；缺省时按命令判定 |
| `fileOperations` / `file_operations` | 命令声明会创建、修改、移动或删除的文件，见下节 |

不提供 `rawCommand`（管道/重定向 shell 模式）：「不使用 `shell=True`」是本 SDK 的安全底线（决策 Q18=B），与 Electron 的刻意差异，需要管道时请在业务代码中自行组合命令或使用结构化参数。

### 工作区扫描审计

命令结束后，结果可带两个附加字段：`file_operations`（文件变更列表）与 `workspace_audit`（本次审计的完整性说明）。它们是尽力而为的产物发现，不是事务记录，也不提供回滚。

是否扫描：显式 `scan_workspace` 优先；缺省时按命令判定——`python`、`python3`、`node`、`deno`、`bun`、`bash`、`sh`、`zsh` 恒扫描，`npm`、`yarn`、`pnpm`、`mvn`、`mvnw`、`gradle`、`gradlew`、`cargo`、`go`、`make` 仅在带 `run`、`build`、`install`、`test`、`generate`、`compile`、`package` 时扫描。不扫描的命令只有声明类变更。

扫描规则：

- 只比对元数据（大小、毫秒修改时间），符号链接、非常规文件、`.taiyiflow-*.tmp` 临时文件（`write_file` 与 `file_edit` 原子写的临时文件也用此命名）与依赖/构建/缓存/状态/凭证目录（`node_modules`、`dist`、`build`、`out`、`target`、`third_party`、`__pycache__`、`.venv`、`.git`、`state`、`credentials`、`secrets` 等）不计入。
- 扫描有上限（深度 12、条目 20000、耗时 250 毫秒），命中上限、读取失败或扫描期间目录被修改时，本次审计标记为不完整，不输出部分结果。
- 变更条目为 `{type, path, size, mtime, sha256?, source?}`，`type` 取 `create`/`edit`/`delete`，`path` 为绝对路径；`sha256` 只对不超过 16 MiB 的前 256 个候选计算，删除与超限的条目不带哈希。

`fileOperations` 是对象数组，每项为：

| 字段 | 说明 |
|------|------|
| `type` | `create`、`edit`、`rename`、`delete`、`read` 等 |
| `path` | 相对或绝对路径；以 `/` 结尾或指向已存在目录表示整个目录 |
| `newPath` | 仅 `rename` 使用 |
| `is_artifact` | 默认 `true`；`false` 的声明只用于排除扫描上报，不进入变更列表 |

声明路径必须位于 workspace 内且不经过符号链接，否则整条声明丢弃。目录声明（仅 `create`/`edit`）在命令结束后展开为逐个文件，超过 1000 个文件时截断并在 `workspace_audit.degradation_reasons` 中标记 `DIRECTORY_OPS_TRUNCATED`。同一路径不重复上报：扫描结果与声明重叠时以声明为准。

`workspace_audit` 字段：`enabled`、`complete`、`degradation_reasons`、`scanned_entries`、`scan_changes`、`declared_operations`、`note`。前台命令上报扫描发现的全部变更（含其他进程的修改）；后台任务只上报本会话写过或声明过的文件的修改。

后台进程句柄是 SDK 私有句柄，不是平台 taskId，也不应被当作可长期信任的 PID。停止和清理只针对当前注册表内匹配的进程树；会话取消与 Agent/Worker 关闭会清理所属资源。会话关闭（`aclose()`）会停止该会话仍在运行的后台进程；一次运行到达终态（如 DONE）不停止，后续运行仍可读取其输出。

`task_delete` 与 `task_cleanup` 语义分离（决策 Q19=A）：`task_delete` 必须携带 `process_handle`（或 `handle`），只删除单个已结束任务，运行中进程拒绝删除；`task_cleanup`（别名 `process_cleanup`）批量清理当前会话已结束任务。

生产部署建议：

1. 仅放行业务必需命令，避免放行可再启动任意程序的通用解释器。
2. 使用独立低权限系统用户和容器/进程隔离。
3. 限制 CPU、内存、进程数、文件系统和网络权限。
4. 不把 workspace 当作凭证或长期权威业务结果的存储位置。

## 媒体理解

文档使用同步 FlowRun；图像、音频和视频使用异步任务轮询。媒体先通过当前业务 Flow 上传，再调用服务端配置的专用理解 Flow。

失败结果是结构化的，`result` 载荷携带 `failed_stage` 与 `uploaded_files`（已上传文件回执，含 `local_path`/`extension`/`remote_path`）：

- `validation`：`/config` 拉取失败（平台不可达）、路径解析失败（不存在/越出 workspace）、扩展名不支持、业务 Flow 缺失，以及**上传前批量本地预检**失败（非普通文件、空文件、超过 `max_file_size_upload`、超过 `once_max_file_count`）。预检在任何上传动作之前对整批文件执行，任一文件非法则整批失败且**零上传**（`uploaded_files` 为空）。
- `upload`：某个文件上传失败，`uploaded_files` 保留此前已成功上传文件的回执。
- `understanding`：理解 Flow 提交/轮询失败，保留完整上传回执；轮询超时额外携带 `task_id` 与 `cancellation_requested`。

其余约束：

- workspace 内符号链接解析为真实路径后使用（与 Java `toRealPath` 一致）；指向 workspace 外的链接在 validation 阶段拒绝。
- FlowRun 提交结果未知时抛出不确定状态，不自动重新 POST。
- 轮询超时保留 task ID 与取消状态，不伪报成功。
- 媒体工具不会隐式要求开启 Shell，也不会提升权限策略。
- 真实媒体 Flow 与平台配置仍需使用方联调验收。

批量预检独立能力从包根导出：`validate_files(files, limits=None, allowed_extensions=None)`（对齐 Java `FileClient.validateFiles`），`FileClient.upload_many` 同样先整批预检再上传。

## 工具结果可靠性

工具最终结果先写入有界 Outbox，再通过 REST 回报。网络失败可补传已保存结果，补传不会重新执行工具。结果冲突或重试预算耗尽进入死信；不得通过重跑副作用操作修复回报失败。

`state_dir` 用于瞬态结果与 checkpoint 记录，不是长期任务历史或权威业务数据库。

### request_user_action

请用户本人完成一件只有本人能做的事（登录网站、授权、扫码、输入验证码），并挂起会话等待其确认。默认不注册，`TaiyiAgent(enable_request_user_action=True)` 显式开启。

参数：`title`（必填，不超过 40 字）、`reason`（必填）、`url`（可选，完整的 http/https 地址）、`timeout_seconds`（可选，1–86400，默认 1800）。参数不合法时直接返回错误文案，不挂起。

执行时读取平台 `/api/v1/config` 的 `feature_flags.support_suspend`（读取失败按不支持处理，30 秒内不重复请求）。平台不支持挂起恢复时返回降级提示，不产生无法恢复的挂起会话：

> 当前服务未开启挂起等待功能，无法等待用户完成操作。请改为告知用户需要其本人完成登录或授权，待用户回复已完成后再继续。

挂起内容为 `attention: {kind: "login", url?}` 与展示文本 `title\nreason`，deadline 为当前时间加 `timeout_seconds`；在任务中执行时附带 `correlation_id`（任务 ID），不生成 `result_token`。用户在待办中确认后，会话按[挂起与恢复](execution-control.md)的既有链路续跑；用户选择「放弃」时工具返回错误。

该工具属于需要确认的写操作类：`CONFIRM` 策略下转 ASK，`READONLY` 下拒绝，`ask`/`plan` 请求模式下不出现在工具列表。

SDK 不封装 attention 的 REST 接口，也不在会话进入终态时发送 attention 知会（与 Java SDK 一致）。

## 挂起工具（SUSPEND）

工具可以回报「已受理、未完成」：平台把该调用挂起，等待外部最终结果（审批投票、提供方回填或 deadline 到期），会话进入 `SUSPENDED` 终态而不是 `DONE`。

```python
import os
from taiyiagent import ToolResult


def submit_order(context, call):
    order_id = create_order(call.arguments)  # 已受理，等待人工审批
    return ToolResult.suspended(
        call.id,
        result={
            "order_id": order_id,
            "approvers": ["alice", "bob"],
            "approval": {"mode": "all"},
            # result_token 从环境变量读取，绝不打印或写入日志
            "result_token": os.environ["ORDER_RESULT_TOKEN"],
        },
        response=f"订单 {order_id} 已提交，等待审批",
        deadline="2026-12-01T00:00:00+08:00",
    )


agent.register_tool("submit_order", submit_order)
```

要点：

- `ToolResult.suspended(...)` 不设置 `success`；`result` 内可声明 `correlation_id`（缺省 uuid）、`result_token`、`approvers`（≤64）、`approval`（any/all/quorum）与 `notify`。`result_token` 只出现在回报载荷，统一脱敏链保证不落日志/事件/Outbox 明文。
- 平台 ack 携带 `suspend:{correlation_id, deadline, notify, todo_url?}`；挂起 ack 不入 Outbox 重放，deadline 到期由后端按失败回填，SDK 不做本地超时重报。
- 非流式请求的 SUSPEND 被后端一律降级为 error；需要挂起语义时使用流式对话。
- 会话侧：`tool_suspend` 检查点 → `SUSPENDED`；结果齐备后平台经协同 `resume_requested`（reason=`tool_results_ready`）驱动恢复，同一次运行的流上随后出现 `checkpoint_status=ready` 的检查点时，会话不再视为挂起，流正常结束后落 `DONE`；SDK 不对 waiting 检查点发起租约恢复。协议细节见[传输协议参考](protocol.md#工具挂起suspend协议)。

登录态回填、查询与审批投票使用 `agent.suspended_tools`：

```python
from taiyiagent import SuspendedToolResultItem

waiting = await agent.suspended_tools.list_waiting(limit=50)
detail = await agent.suspended_tools.get(run_id, call_id)  # 含 approval 规则与 tally
await agent.suspended_tools.decide(run_id, call_id, "approve")
await agent.suspended_tools.decide(run_id, call_id, "reject", comment="金额超限")

outcome = await agent.suspended_tools.submit_results(
    session_id,
    [SuspendedToolResultItem(call_id=call_id, run_id=run_id, success=True, result={"ok": True})],
)
if outcome.ready:
    ...  # 全部结果齐备，平台驱动恢复
```

驳回必须携带 `comment`（≤2000 字符）；同人同决定幂等，改投返回 409。外部系统（无登录态）的回填走 `agent.external_tool_results`（`ExternalToolResultClient`：`submit_with_result_token` / `submit_as_service_account`，需配置 `external_credential` 网关 JWT 供应器），用法与协议见[传输协议参考](protocol.md#外部系统回填入口agentexternal_tool_results)。
