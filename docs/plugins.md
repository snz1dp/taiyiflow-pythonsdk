# 内置工具插件

模型本身运行在平台上，它发出的「调用工具」请求要由你的 Python 进程执行。内置工具插件就是 SDK 自带的一组本地工具：读写工作区文件、搜索、在白名单内执行命令、管理后台进程、把文档与音视频交给平台的理解 Flow、向用户提问等。它们与你通过 `register_tool` 注册的自定义工具走完全相同的调度链——权限判定、Hook、并发、取消与结果回报，没有任何旁路。

适用场景：用 `TaiyiAgent` 或数字员工驱动智能体，并希望模型能操作本地工作区。本文说明每个工具的参数、边界与权限分类，以及这些边界为什么这样设计。工具如何被判定、改写与回报见[钩子与权限审批](hooks.md)。

## 概念模型

```mermaid
flowchart LR
    A["TaiyiAgent 构造参数"] -->|"enable_builtin_tools<br/>enable_media_tools<br/>allowed_shell_commands ..."| M["PluginManager<br/>工具名 → 处理函数 + 定义"]
    R["register_tool(...)"] --> M
    M -->|"定义（名称、描述、JSON Schema）"| C["发给模型的工具目录<br/>按权限策略与 Flow 特性过滤"]
    P["平台工具事件"] --> D["ToolDispatcher"]
    D -->|"权限、before/takeover 之后"| M
    M --> F["FilePlugin / SearchPlugin<br/>ShellPlugin / 媒体 / 交互 ..."]
    F -->|"ToolResult"| D
```

`PluginManager` 是一张「工具名 → 处理函数与定义」的注册表。工具定义（`ToolDefinition`：名称、描述、JSON Schema、可选的平台特性要求）在每次请求组装时被过滤后发给模型；平台回传的工具事件按名称找到处理函数执行。同一条处理函数可以注册多个别名（例如 `shell`、`bash`、`execute_command`、`shell_exec` 是同一个实现），别名之间行为完全一致，只是名称不同。

## 启用与注册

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

| 构造参数 | 类型 | 默认值 | 作用 |
|----------|------|--------|------|
| `enable_builtin_tools` | `bool` | `True` | 注册 Shell、File、Search、媒体、调度、会话上下文、Todo 与用户交互工具 |
| `enable_media_tools` | `bool \| None` | `None`（跟随 `enable_builtin_tools`） | 单独控制四个媒体理解工具；`enable_builtin_tools=False` 且本项为 `True` 时只注册媒体工具 |
| `allowed_shell_commands` | `str` 序列 | 空 | Shell 可执行名白名单，按 argv[0] 精确匹配；空白名单拒绝所有命令 |
| `shell_command_timeout` | `float` | `30.0` | 前台命令默认超时秒数，必须为正；工具调用可用 `timeout` 参数覆盖 |
| `workspace` | `str \| Path \| None` | 当前目录 | 工作区根目录，File/Search/Shell 的工作目录限制都以它派生 |
| `user_interaction_handler` | `UserInteractionHandler \| None` | `None` | 提供后才会注册 `ask_user`，并供 `shell_exec` 的 `stdinPrompt` 使用 |
| `enable_request_user_action` | `bool` | `False` | 注册 `request_user_action`（请用户本人完成登录、授权等操作） |
| `skill_supplier` + `skill_manager` | — | `None` | 两者同时提供时注册 `skill_*` 工具，见[技能](skills.md) |
| `browser_settings` | `BrowserSettings \| None` | 禁用 | 非 `DISABLED` 模式时注册 `taiyiflow-in-chrome__*` 浏览器工具，见[浏览器](browser.md) |

关闭 File/Search/Shell 但保留媒体理解：

```python
agent = TaiyiAgent(
    ...,
    enable_builtin_tools=False,
    enable_media_tools=True,
)
```

## 内置工具一览

| 工具名 | 用途 | 权限分类 | 注册条件 |
|--------|------|----------|----------|
| `read_file`、`list_files`、`glob_files`、`search`、`grep`、`search_files` | 读取与搜索工作区 | 只读白名单 | `enable_builtin_tools` |
| `write_file`、`file_edit` | 写入与精确替换文件 | 写操作（`CONFIRM` 下 ASK） | 同上 |
| `shell`、`bash`、`execute_command`、`shell_exec` | 执行白名单内命令 | 写操作；`AUTO` 下过高危守卫 | 同上，且需要非空白名单才能真正执行 |
| `process_list`/`task_list`、`process_output`/`task_output` | 查看后台进程与增量输出 | 只读白名单 | 同上 |
| `process_stop`/`task_stop`、`process_cleanup`/`task_cleanup`、`task_delete` | 停止与清理后台进程 | 写操作 | 同上 |
| `document_unstructured`、`image_understanding`、`audio_understanding`、`video_understanding` | 媒体理解 | 前者为写操作，其余只读 | 媒体工具开启且 Flow 元数据声明对应特性 |
| `schedule_list`、`schedule_runs`、`schedule_create`、`schedule_update`、`schedule_delete`、`schedule_toggle` | 平台定时任务 | 前两者只读，其余写操作 | `enable_builtin_tools`，见[协同与定时任务](collaboration.md) |
| `todo_write` | 会话内瞬态待办列表 | 写操作 | `enable_builtin_tools` |
| `session_context` | 读取会话身份、能力与 Flow 元数据 | 只读白名单 | 同上 |
| `ask_user` | 通过注入的处理器向用户提问 | 只读白名单 | 配置了 `user_interaction_handler` |
| `request_user_action` | 请用户本人完成操作并挂起等待 | 写操作 | `enable_request_user_action=True` |
| `skill_list`、`skill_fetch`、`skill_create`、`skill_upload`、`skill_delete` | 技能管理 | 前两者只读，其余写操作 | 提供 `skill_supplier` 与 `skill_manager` |

「只读白名单」与「写操作」的判定规则见[权限判定](hooks.md#三档策略)。

## 工作区：根目录与会话子目录

`workspace` 是根目录，不是工具直接操作的目录。每个会话在根目录下得到一个独立的子目录，名称由 `flow_id` 与 `session_id` 确定性地派生（`agent.workspace_for(flow_id, session_id)` 可查询）。File/Search 工具的相对路径、Shell 的默认工作目录、媒体工具的文件路径都以**会话子目录**为根；Shell 的工作区扫描与 `fileOperations` 声明路径则以**配置的根目录**为基准。这样多个会话并行时不会互相覆盖文件，同时扫描仍能看到整个根目录下的变化。

工作目录限制是应用层的路径校验，不是操作系统沙盒：它不能阻止一个已放行的程序访问其系统权限范围内的其他资源。

## 文件工具

四个文件工具都把路径解析到会话工作目录内，并遵循同样的边界：

- 读取时路径先解析符号链接（`resolve(strict=True)`），解析后的真实路径必须仍在工作区内；指向工作区外的链接被拒绝。
- 写入时目标本身不能是符号链接（`Symbolic link writes are not allowed`），最近的已存在祖先目录解析后必须在工作区内，否则报 `Path escapes sandbox`。
- 单文件上限 1,000,000 字节（`FilePlugin` 的 `max_file_bytes`，`TaiyiAgent` 未单独暴露该参数）：超过上限的文件读取、写入、编辑都直接失败，`read_file` 的 `max_bytes` 只能在这个上限之内再收紧。
- 文件 I/O 在线程中执行，不阻塞事件循环；所有失败都返回结构化失败结果（`Read failed: ...`、`Write failed: ...`、`Edit failed: ...`），不向调度链抛异常。

### read_file 读取契约

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `path` | 必填 | 工作区内文件路径 |
| `start_line` / `end_line` | 无 | 1 起始的行窗口，必须是正整数且 `end_line` 不小于 `start_line`；越界返回空窗口 |
| `max_bytes` | 单文件上限 | 输出上限（按 UTF-8 字节数），与单文件上限取小 |

编码自动探测：UTF-8（含 BOM）、UTF-16/32（含 BOM）、Big5、GB18030，无法严格解码时以替换字符解码并标记 `utf-8 (lossy)`；结果携带 `encoding`、`total_lines`、`total_bytes`、`size`、`sha256` 与 `binary`。二进制文件（首 512 字节含 NUL 且无文本 BOM）返回 `binary: true` 与空 `content`，不报错。输出超限按 UTF-8 字符边界安全截断并标记 `truncated: true`，不会切断多字节字符。

### write_file 写入模式

| 参数 | 说明 |
|------|------|
| `path`、`content` | 必填；`content` 按 UTF-8 写入，允许为空 |
| `mode` | `overwrite`（默认）：原子替换；`create`：目标已存在时报错；`append`：追加到既有内容之后，目标不存在时创建 |

写入是原子的：内容先写入同目录下的 `.taiyiflow-*.tmp` 临时文件并 `fsync`，再 `os.replace` 到目标；新文件权限为 `0o600`，已有文件保留原权限。追加后的总大小仍受单文件上限约束。成功结果携带 `sha256_after`。

### file_edit 冲突诊断

`file_edit` 做精确字符串替换，参数为 `path`、`old_string`（不能为空）、`new_string`（可为空），以及可选的 `expected_sha256_before`（乐观并发校验）、`replace_all`（多处命中时全部替换）、`dry_run`（只计算不写入）。CRLF/LF 自适应：`old_string` 以 LF 书写而文件使用 CRLF 时自动匹配，并在结果中标记 `normalized_old_string_match`。

冲突（`STALE_CONTENT` 哈希不符、`MATCH_NOT_FOUND` 未找到、`AMBIGUOUS_MATCH` 多处命中且未设 `replace_all`）的失败结果除 `status: "conflict"`、`reason`、`sha256_before` 外，还携带：

- `prefetched_read`：当前文件全文与 `encoding`/`total_lines`/`total_bytes`/`sha256`，模型无需再发一次 `read_file`；
- `nearest_excerpt`：与 `old_string` 首行最接近的带行号摘录（前后各 2 行）；
- `retry_hint.recommended_args`：可直接用于下一次 `file_edit` 的参数（含最新 `expected_sha256_before`；`AMBIGUOUS_MATCH` 时附 `replace_all: true` 建议）。

成功结果包含 `occurrences`、`replacements`、`bytes_before`/`bytes_after`、`sha256_before`/`sha256_after` 与 `changed`。

`list_files` 列出目录直接子项（`name`、`directory`、`size`），使用 `lstat`：符号链接按其自身名称报告，不跟随到目标。

## 搜索工具

| 工具 | 参数 | 行为与限制 |
|------|------|------------|
| `search`、`grep` | `pattern`（必填）、`path`（默认 `.`）、`regex`（默认 `false`） | 逐行搜索；默认按字面量匹配，`regex=true` 时按 Python 正则。最多返回 100 条命中并标记 `truncated`；跳过与 `search_files` 相同的默认排除目录、符号链接与超过单文件上限的文件；非 UTF-8 文件跳过 |
| `glob_files` | `pattern`（必填，相对路径，不含 `..`）、`path` | 按路径模式列出文件，最多 100 个；只返回常规文件 |
| `search_files` | 见下表 | 平台 `search_files` 契约的实现，参数为线上 camelCase 拼写 |

`search_files` 参数：

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `pattern` | 必填 | 搜索文本；`isRegexp=true` 时按正则解析，否则字面量 |
| `path` | `.` | 搜索根，必须位于工作区内；可以是单个文件 |
| `caseSensitive` | `true` | 大小写敏感 |
| `isRegexp` | `false` | 正则开关 |
| `includeHidden` | `false` | 包含点开头文件/目录；不受 `includeExcludedDirs` 影响 |
| `includeExcludedDirs` | `false` | 搜索默认排除目录（`node_modules`、`dist`、`.git` 等）；隐藏目录仍受 `includeHidden` 约束 |
| `outputMode` | `content` | `content`/`files_with_matches`/`count`，未知值回落 `content` |
| `maxResults` | 200 | 硬上限 200；`<=0` 重置为 200 |
| `offset` | 0 | 仅 `content` 模式生效，负值归 0 |
| `glob` / `includePatterns` / `excludePatterns` | 空 | 文件过滤，语义与 ripgrep 的 `-g` 一致，见下文 |

返回 `root`（搜索根等于工作区时为 `.`）、`engine: "python"`、`output_mode`、`total_matches`：

- `content`：`matches[{path, relative_path, line, text}]`（`path` 相对工作区，`relative_path` 相对搜索根，`text` 去行尾空白）、`count`、`offset`、`has_more`。窗口写满 `maxResults` 即停止扫描，`has_more` 是「窗口写满」的启发式判断，`total_matches` 累计到停止点（含 offset 跳过的命中），不是全量精确值。
- `files_with_matches`：`files[{relative_path, count}]` 按路径排序，`count` 为文件数；窗口写满 `maxResults` 个文件即停止。
- `count`：`matches=[]`、`count=total_matches`，全量扫描不设窗口。

候选文件按路径排序后逐个处理：默认跳过排除目录（`node_modules`、`.git`、`dist`、`build`、`.snz1dp` 等），`includeExcludedDirs=true` 时才进入这些目录；二进制扩展名与首 512 字节 NUL 探测跳过二进制文件；不跟随符号链接；读取失败的文件跳过。`glob` 按相对搜索根的路径匹配；`includePatterns` 与 `excludePatterns` 的语义与 ripgrep 的 `-g` 一致：不含 `/` 的模式按文件名匹配任意层级，含 `/` 的模式按相对搜索根的完整路径匹配，排除模式命中任意一层上级目录时该目录下的文件一并排除。glob 翻译跟随 Java 实现（`**/` 可匹配零层目录，`+()|^$` 按字面量转义），不解析 `.gitignore`。错误返回 `Search files failed: <原因>`，缺少 pattern 为 `Missing 'pattern' argument`，越界路径为 `Path escapes sandbox`。

## Shell 与后台进程

### 为什么不使用系统 shell

`shell_exec` 不使用 `shell=True`，也不把命令交给 `sh -c`：它直接以 `asyncio.create_subprocess_exec` 启动进程，argv 逐项传递。这带来三个直接后果：

- 模型给出的字符串命令只经过 `shlex.split` 做引号与转义分词；`|`、`>`、`&&`、`;` 都是普通字符参数，不会形成管道或重定向。需要管道时在业务代码里组合命令，或用结构化参数。
- 第一个词元（argv[0]）必须精确命中 `allowed_shell_commands`，路径形式（如 `/bin/ls`）与别名都不会自动匹配。
- 权限判定对命令做的是静态分析（见[Shell 命令的静态分析](hooks.md#shell-命令的静态分析与-auto-守卫)），而执行时不存在 shell 展开，因此命令替换、变量展开等形式在执行层面本就是字面量；真正需要防守的是 `bash -c "..."` 这类显式启动 shell 的形式，分析器会递归检查其脚本体。

工作目录限制不能阻止一个已允许的程序访问其操作系统权限范围内的其他资源。

### shell_exec 参数契约

| 参数 | 说明 |
|------|------|
| `command` | 必填。字符串形式经 `shlex.split` 解析；与 `args` 组合时必须是单个可执行名，`args` 逐项作为字面量参数，不再分词 |
| `args` | 可选字符串数组。提供时 `command` 必须是可执行名本身 |
| `env` | 可选环境变量映射（键不能含 `=` 或 NUL），与进程环境合并后传给子进程；AUTO 档拒绝其中的加载器类变量 |
| `stdin` | 可选文本，写入子进程标准输入（上限 1,000,000 字符）；与 `stdinPrompt` 互斥 |
| `stdinPrompt` | 可选输入提示，经 `UserInteractionHandler` 收集一行输入；未配置处理器时安全失败 |
| `timeout` | 可选按调用超时秒数，范围 (0, 6000]，覆盖构造层的 `shell_command_timeout` |
| `workingDirectory` / `working_directory` / `cwd` | 工作目录，三种拼写等价（前者优先），必须位于会话工作目录内且已存在 |
| `background` / `taskName` | `background=true` 转为后台任务并立即返回句柄；`taskName` 仅作展示标记 |
| `expectJson` | 前台输出尝试 JSON 解析，结果附 `json` 字段（解析失败时为 `null`，不报错） |
| `scan_workspace` / `scanWorkspace` | 是否做工作区扫描审计，见下节；缺省时按命令判定 |
| `fileOperations` / `file_operations` | 声明命令会创建、修改、移动或删除的文件，见下节 |

前台命令的行为：

- 标准错误合并进标准输出；输出上限 1,000,000 字符，超出部分丢弃并标记 `outputTruncated: true`（保留开头）。
- 超时后进程组被强制结束（POSIX 下以独立会话启动并 `SIGKILL` 整个进程组），结果标记 `timedOut: true`，失败文本为 `Command timed out after Ns`，已捕获的输出仍随结果返回。
- 会话取消时在途命令同样被终止。
- 成功结果包含 `output`、`outputTruncated`、`exitCode`；非零退出码不视为失败。

**递归 grep 的默认排除目录**：命令是 `grep` 且带 `-r`、`-R`、`--recursive` 或 `--dereference-recursive` 时，执行前自动在参数最前面追加 `--exclude-dir=<目录>`，跳过与 `search_files` 相同的默认排除目录（`node_modules`、`.git`、`dist`、`build` 等）。依赖与构建目录可能有十万级文件，不加排除时一次全目录搜索会长时间占满 CPU。调用方自己传了 `--exclude-dir` 或 `--no-exclude-dir` 时不追加，按调用方的排除为准；`--` 之后的参数不参与判断；非递归 `grep`、`egrep`、`rg` 与其他命令不受影响。

### 工作区扫描审计

命令结束后，结果可带两个附加字段：`file_operations`（文件变更列表）与 `workspace_audit`（本次审计的完整性说明）。它们是尽力而为的产物发现，不是事务记录，也不提供回滚。

是否扫描：显式 `scan_workspace` 优先；缺省时按命令判定——`python`、`python3`、`node`、`deno`、`bun`、`bash`、`sh`、`zsh` 恒扫描，`npm`、`yarn`、`pnpm`、`mvn`、`mvnw`、`gradle`、`gradlew`、`cargo`、`go`、`make` 仅在带 `run`、`build`、`install`、`test`、`generate`、`compile`、`package` 时扫描。不扫描的命令只有声明类变更。

扫描规则：

- 只比对元数据（大小、毫秒修改时间）；符号链接、非常规文件、`.taiyiflow-*.tmp` 临时文件（`write_file` 与 `file_edit` 原子写的临时文件也用此命名）与依赖/构建/缓存/状态/凭证目录（`node_modules`、`dist`、`build`、`out`、`target`、`third_party`、`__pycache__`、`.venv`、`.git`、`state`、`credentials`、`secrets` 等）不计入。
- 扫描有上限（深度 12、条目 20000、耗时 250 毫秒）；命中上限、读取失败或扫描期间目录被修改时，本次审计标记为不完整（`complete: false` 并给出 `degradation_reasons`），不输出部分结果。
- 变更条目为 `{type, path, size, mtime, sha256?, source?}`，`type` 取 `create`/`edit`/`delete`，`path` 为绝对路径；`sha256` 只对不超过 16 MiB 的前 256 个候选计算，删除与超限的条目不带哈希。

`fileOperations` 是对象数组，每项为：

| 字段 | 说明 |
|------|------|
| `type` | `read`、`create`、`edit`、`rename`、`delete` |
| `path` | 相对或绝对路径；以 `/` 结尾或指向已存在目录表示整个目录 |
| `newPath` | 仅 `rename` 使用 |
| `is_artifact` | 默认 `true`；`false` 的声明只用于把路径排除出扫描上报，不进入变更列表 |

声明路径必须位于工作区根目录内且不经过符号链接，否则整条声明丢弃。目录声明（仅 `create`/`edit`）在命令结束后展开为逐个文件，超过 1000 个文件时截断并在 `workspace_audit.degradation_reasons` 中标记 `DIRECTORY_OPS_TRUNCATED`。同一路径不重复上报：扫描结果与声明重叠时以声明为准。

`workspace_audit` 字段：`enabled`、`complete`、`degradation_reasons`、`scanned_entries`、`scan_changes`、`declared_operations`、`note`。前台命令上报扫描发现的全部变更（含其他进程的修改）；后台任务只上报本会话写过或声明过的文件的修改。

### 后台进程

```mermaid
flowchart LR
    S["shell_exec<br/>background=true"] -->|"立即返回 process_handle"| R["进程注册表<br/>每 Agent 最多 64 个"]
    R --> O["process_output / task_output<br/>按 offset 增量读取"]
    R --> L["process_list / task_list"]
    R --> P["process_stop / task_stop<br/>结束进程组"]
    R --> C["process_cleanup / task_cleanup<br/>批量清理已结束"]
    R --> D["task_delete<br/>删除单个已结束任务"]
    X["会话 aclose()"] -->|"停止该会话全部进程"| R
```

后台进程句柄（`process_handle`）是 SDK 私有句柄：不是平台 taskId，也不应被当作可长期信任的 PID。停止和清理只针对当前注册表内、属于当前会话的进程树。

- 启动时若注册表已满（每个 Agent 最多 64 个），新进程立即被终止并失败（`Background process limit reached`）；注册时顺带清除已结束的条目。
- 标准输出与标准错误分别进入有界缓冲（各 65,536 字符，超出时丢弃最旧内容），`process_output` 用 `stdout_offset`/`stderr_offset` 增量读取，返回 `data`、`next_offset`、`dropped_chars`；偏移量落后于缓冲起点时 `offset_reset` 为 `true`。
- `process_list` 返回本会话的后台进程，状态为 `running`、`finished` 或 `stopped`。
- `process_stop` 请求停止（结束进程组），`process_cleanup` 不带句柄时批量清理本会话已结束的任务，带句柄时只清理该句柄且进程必须已结束（`Process is still running`）。
- `task_delete` 必须携带 `process_handle`（或 `handle`），只删除单个已结束任务；运行中的进程拒绝删除。它与 `task_cleanup` 的区别在于：前者是针对单个任务的精确删除，后者是按会话的批量清理。

会话关闭（`aclose()`）会停止该会话仍在运行的后台进程；一次运行到达终态（如 `DONE`）不停止，后续运行仍可读取其输出。Agent 关闭时停止全部进程。

生产部署建议：

1. 仅放行业务必需命令，避免放行可再启动任意程序的通用解释器。
2. 使用独立低权限系统用户和容器/进程隔离。
3. 限制 CPU、内存、进程数、文件系统和网络权限。
4. 不把 workspace 当作凭证或长期权威业务结果的存储位置。

## 媒体理解

媒体工具把本地文件先通过当前业务 Flow 上传，再调用服务端配置的专用理解 Flow。文档使用同步 FlowRun；图像、音频和视频使用异步任务轮询。四个工具都要求 Flow 元数据声明对应特性，否则不出现在工具目录里。

| 工具 | 接受的扩展名 | 平台特性 | 最长等待 |
|------|--------------|----------|----------|
| `document_unstructured` | `pdf`、`doc`、`docx`、`xls`、`xlsx`、`ppt`、`pptx`，以及音频/视频扩展名 | `document_understanding` | 29 分钟（同步） |
| `image_understanding` | `jpg`、`jpeg`、`png`、`gif`、`svg`、`webp`、`bmp`、`tif`、`tiff` | `image_understanding` | 29 分钟 |
| `audio_understanding` | `mp3`、`wav`、`ogg`、`flac`、`aif`、`m4a`、`aac` | `audio_understanding` | 59 分钟 |
| `video_understanding` | `mp4`、`webm`、`avi`、`mov`、`flv`、`wmv`、`rmvb`、`mkv` | `video_understanding` | 59 分钟 |

通用参数：`path`（或 `paths`，也接受 `file_path`/`filePath` 等别名）为工作区内的本地路径；`input`（或 `input_value`、`prompt`）为提问；`input_type` 默认 `any`；`working_directory` 为工作区内的相对基目录。`document_unstructured` 另有 `output_type`（默认 `any`）。图像输入不能走 `document_unstructured`，会提示改用 `image_understanding`。

图像理解会沿用会话当前选中的多模态模型；若模型目录显示该模型不支持图像，或平台以「模型不可用」类错误拒绝，则按理解 Flow 的默认模型重新提交。返回的文本上限为 4 MiB。

失败结果是结构化的，`result` 载荷携带 `failed_stage` 与 `uploaded_files`（已上传文件回执，含 `local_path`/`extension`/`remote_path`）：

- `validation`：`/config` 拉取失败（平台不可达）、路径解析失败（不存在/越出工作区）、扩展名不支持、业务 Flow 缺失，以及上传前批量本地预检失败（非普通文件、空文件、超过 `max_file_size_upload`、超过 `once_max_file_count`）。预检在任何上传动作之前对整批文件执行，任一文件非法则整批失败且零上传（`uploaded_files` 为空）。
- `upload`：某个文件上传失败，`uploaded_files` 保留此前已成功上传文件的回执。
- `understanding`：理解 Flow 提交/轮询失败，保留完整上传回执；轮询超时额外携带 `task_id` 与 `cancellation_requested`。

其余约束：

- 工作区内符号链接解析为真实路径后使用；指向工作区外的链接在 validation 阶段拒绝。
- FlowRun 提交结果未知时抛出不确定状态，不自动重新 POST。
- 轮询超时保留 task ID 与取消状态，不伪报成功。
- 媒体工具不会隐式要求开启 Shell，也不会提升权限策略。真实媒体 Flow 与平台配置需要在目标环境联调确认。

批量预检可单独使用：`validate_files(files, limits=None, allowed_extensions=None)`（从包根导出），`agent.files.upload_many` 同样先整批预检再上传。

## 用户交互与辅助工具

### ask_user

仅在配置 `user_interaction_handler` 后注册。模型通过它向处理器提交 1–10 个结构化问题（`id` 需匹配 `[A-Za-z0-9_-]{1,64}`，`prompt` 1–4000 字符，可选最多 20 个选项），最多 4 张图片（png/jpeg/webp，合计不超过 2,000,000 字符），`timeout_seconds` 取值 1–1800、默认 300。处理器返回 `UserInteractionResponse(answers={question_id: (值, ...)}, cancelled=False)`；答案按问题 ID 校验，未知的 ID 或超长答案使调用失败。超时或取消时返回失败（`User interaction timed out` / `User interaction cancelled`）。

### todo_write 与 session_context

`todo_write` 整体替换当前会话的待办列表（最多 100 项，状态为 `not_started`/`in_progress`/`completed`），列表只保存在内存中，会话关闭即清除，返回 `transient: true`——它不是平台的任务或待办权威数据。`session_context` 返回当前会话的身份字段、能力快照、可见工具列表与 Flow 元数据，供模型在需要时读取。

### request_user_action

请用户本人完成一件只有本人能做的事（登录网站、授权、扫码、输入验证码），并挂起会话等待其确认。默认不注册，`TaiyiAgent(enable_request_user_action=True)` 显式开启。

参数：`title`（必填，不超过 40 字）、`reason`（必填）、`url`（可选，完整的 http/https 地址）、`timeout_seconds`（可选，1–86400，默认 1800）。参数不合法时直接返回错误文案，不挂起。

执行时读取平台 `/api/v1/config` 的 `feature_flags.support_suspend`（读取失败按不支持处理）。平台不支持挂起恢复时返回降级提示，不产生无法恢复的挂起会话：

> 当前服务未开启挂起等待功能，无法等待用户完成操作。请改为告知用户需要其本人完成登录或授权，待用户回复已完成后再继续。

挂起内容为 `attention: {kind: "login", url?}` 与展示文本 `title\nreason`，deadline 为当前时间加 `timeout_seconds`。用户在待办中确认后，会话按[执行控制](execution-control.md)的挂起恢复链路续跑；用户选择「放弃」时工具返回错误。该工具属于写操作类：`CONFIRM` 策略下转 ASK，`READONLY` 下拒绝，`ask`/`plan` 请求模式下不出现在工具列表。SDK 不封装 attention 的 REST 接口。

## 工具结果可靠性

工具最终结果先写入有界 Outbox，再通过 REST 回报；网络失败时补传已保存结果，补传不会重新执行工具。结果冲突或重试预算耗尽进入死信，由 `agent.reconcile_dead_letters()` 与平台记录对账，不得通过重跑副作用操作修复回报失败。`state_dir` 用于瞬态结果与 checkpoint 记录，不是长期任务历史或权威业务数据库。回报分类与重试细节见[工具结果回报](hooks.md#工具结果回报)。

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

- `ToolResult.suspended(...)` 不设置 `success`；`result` 内可声明 `correlation_id`（缺省 uuid）、`result_token`、`approvers`（≤64）、`approval`（any/all/quorum）与 `notify`。`result_token` 只出现在回报载荷，脱敏链保证它不落日志、事件与 Outbox 明文。
- 平台 ack 携带 `suspend:{correlation_id, deadline, notify, todo_url?}`；挂起 ack 不入 Outbox 重放，deadline 到期由后端按失败回填，SDK 不做本地超时重报。
- 非流式请求的 SUSPEND 被后端一律降级为 error；需要挂起语义时使用流式对话。
- 会话侧：`tool_suspend` 检查点使会话落 `SUSPENDED`；结果齐备后平台经协同 `resume_requested`（reason=`tool_results_ready`）驱动恢复。同一次运行的流上随后出现 `checkpoint_status=ready` 的检查点时，会话不再视为挂起，流正常结束后落 `DONE`。协议细节见[传输协议参考](protocol.md#挂起结果)。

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

驳回必须携带 `comment`（≤2000 字符）；同人同决定幂等，改投返回 409。外部系统（无登录态）的回填走 `agent.external_tool_results`（`ExternalToolResultClient`：`submit_with_result_token` / `submit_as_service_account`，需配置 `external_credential` 网关 JWT 供应器），用法见[传输协议参考](protocol.md#回填、查询与投票)。

## 常见误区

- **在字符串命令里写管道或重定向**。`ls | grep x` 会把 `|` 和 `grep` 当作 `ls` 的参数；SDK 不提供 shell 模式，需要管道时在业务代码里组合。
- **用绝对路径或别名配置白名单**。`allowed_shell_commands` 按 argv[0] 精确匹配，`/bin/ls` 不会命中 `ls`；模型用哪个名字调用，就必须放行哪个名字。
- **以为 `AUTO` 档会自动放行写文件**。`write_file`/`file_edit` 由 `write_confirmation` 决定，默认仍需确认，详见[权限判定](hooks.md#permissiongate-的判定顺序)。
- **把后台句柄当平台任务 ID**。`process_handle` 只在当前 Agent 的注册表内有意义，重启后失效。
- **依赖扫描审计作为变更记录**。`file_operations` 与 `workspace_audit` 是尽力而为的发现，受深度、条目数与时间预算限制；需要精确记录时在命令中显式声明 `fileOperations`。
- **把 `todo_write` 当作平台待办**。它只是会话内存中的瞬态列表，不进入平台任务或通知体系。
- **读取超过 1,000,000 字节的文件**。文件工具对单文件有硬上限，大文件需要先在工作区外用业务代码切分。
