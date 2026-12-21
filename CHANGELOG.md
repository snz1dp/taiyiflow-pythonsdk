# 变更日志

本文件记录项目的所有重要变更，格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本 2.0.0](https://semver.org/lang/zh-CN/)。完整版本策略见[版本策略](docs/versioning.md)。

0.x 阶段的 minor 版本可能包含破坏性变更，并在对应条目标注；1.0 之后严格遵循语义化版本。内部模块（`taiyiagent` 包根未导出的内容）不承诺兼容。

## [Unreleased]

### 新增（代码模式，2026-12-21）

- 新增代码模式（代码编排）：`TaiyiAgent(code_mode_enabled=True)` 开启后，模型通过 `run_code` 提交一段 JavaScript 脚本编排多次工具调用，脚本由本机 Node.js 22+ 子进程执行（可用环境变量 `TAIYI_CODE_MODE_NODE` 指定可执行文件）。默认关闭；`agent.session(code_mode_override="on" | "off")` 与 `AgentSession.code_mode_override` 可按会话覆盖。
- 开启后首帧的 `client_mcp_servers.local` 只保留 `run_code` 与对话控制工具，`available_tools` 列出脚本可调的 `c_local_<工具名>`、`c_<组名>_<工具名>`，并追加 `code_mode` 指令层；服务端工具经 `GET /api/v1/agents/client/tool/list` 发现，脚本里的 `p_`/`s_` 调用经 `POST /api/v1/agents/client/tool/call` 执行，本机子调用在结果之前一次性上报到 `POST /api/v1/agents/client/tool/sub-calls`。
- 脚本内的工具调用按预批准派发：权限 Hook 的 `ASK` 视为 `ALLOW`、`DENY` 照常拒绝，问答、计划模式对变更类工具的拦截同样生效；`run_code` 自身按变更类工具审批。单次脚本最多 200 次调用、同时 3 个、默认 600 秒。Java 与 Node SDK 同日做相同修改。详见[代码模式](docs/code-mode.md)。

### 变更（交付文件提示词改走系统提示词，2026-12-18）

- 数字员工挂了文件交付能力时，不再把「需要交给用户的文件，请调用 `deliver_file` 工具发送给用户。」拼在任务正文末尾，而是通过 `client_instructions` 随每个请求发送，由服务端注入系统提示词（**行为变更**）。任务正文与用户消息里不再出现这句话；Worker 的所有会话都带上这句提示，不再限于派发任务。
- 智能体新增 `extra_client_instructions` 属性，用于追加这段文字；它与指令目录加载的项目指令文件合并后一起发送。

### 变更（平台 stdio MCP 服务按配置原样启动，2026-12-18）

- Worker 自动装配平台的 stdio 类 MCP 服务时，不再检查命令白名单，按平台上的配置原样启动命令并传入其环境变量，与桌面端一致（**行为变更**）。此前命令不在白名单内的服务会被跳过并记录 `Stdio MCP command is not allowed`。
- `mcp.allowed-commands` 配置项随之删除，配置文件里保留该项不会报错，也不再起作用。
- 直接使用 `StdioMcpPolicy` 的应用默认行为不变；需要免白名单时可设置 `trust_server_config=True`。Java 与 Node SDK 同日做相同修改。

### 变更（待办结果取最后一条回复、自定义模型不再下发，2026-12-18）

- 数字员工执行待办时，结果里的 `text` 改为最后一条 AI 回复（去掉思考内容），不再包含之前调用工具的中间输出；定时任务的结果不受影响。
- 待办随单下发的 `model` 为自定义模型（`custom:` 开头）时不再发送，对话使用默认模型（**行为变更**）。自定义模型可能需要经派活人的桌面客户端转发请求，后台 Worker 没有这条网络通道。Java 与 Node SDK 同日做相同修改。

### 修复（排队补投任务被自身 pending 快照挡住，2026-12-15）

离线期间排队（`delivery_policy=queue_until_online`）的协同任务在 Worker 重新上线后始终不执行，平台侧长期停在 `pending`。

- **根因**：重连时 `tasks.recent` 会先回放该任务的 `pending` 快照，紧接着才下发 `task.dispatch`。`TaskExecutor.reconcile()` 把 `pending` 也映射为 `REPORT_UNKNOWN` 并写入执行注册表，而 `pending` 属非终态；随后真正的 dispatch 被 `prepare()` 判为「已有非终态记录」直接拒绝，任务永不执行。
- **修复**：`reconcile()` 不再为 `status == "pending"` 的快照占位。`pending` 语义是平台尚未把任务交给本终端，本就不该登记为本地执行记录；`dispatched`/`acknowledged`/`running` 的占位语义保持不变（防止重复执行平台已在跑的任务）。
- **验证**：真实平台闭环复现并修复（派单 → 重连 → `running`/`execute`/`success`，平台终态 `success`）；`tests/unit/test_worker_tasks_coverage.py` 新增回归用例，原参数化用例移除 `pending` 行。
- **Java 同源**：`taiyiflow-javasdk` 的 `TaskExecutor.reconcile` 存在同一映射（`pending -> REPORT_UNKNOWN`），且**没有兜底**——`DigitalWorker.dispatch()` 在 `reservation.accepted()` 为 false 时直接返回，Java 侧同样受影响。已于 2026-12-15 在 Java 仓按同一方案修复（`reconcile` 对 `pending` 直接返回），补 `TaskExecutorTest.pendingSnapshotDoesNotBlockBackfillDispatch`，worker 模块 282 tests、全仓 839 tests BUILD SUCCESS，两侧语义一致。

### 变更（Worker 部署配置环境变量化，2026-12-15）

`deploy/worker.yml` 全面占位符化（`${ENV:默认值}`），同一份配置文件可跨环境复用：

- **占位符约定**：`${ENV_VAR}` 或 `${ENV_VAR:默认值}`，默认值保证零环境变量时本文件可直接加载。未定义且无默认值的变量会导致启动失败（仅报告变量名，不泄漏值）。`$${...}` 转义为字面 `${...}`。
- **刻意不 ENV 化的字段**：`*-secret`（凭证 secret 间接引用，占位符会把凭证值写进配置）、安全白名单（shell 命令/主机/CIDR/权限规则，保持配置面显式声明防环境注入绕过）、`extensions.*`（代码装配导入路径，编译期绑定）、列表结构（abilities/default-names/hooks，按实际实现显式声明）。
- **配套修复**：`_boolean_value`/`_optional_boolean` 此前只接受 YAML 原生布尔值，环境变量注入的字符串 `"true"`/`"false"` 会抛 `ConfigurationError`。新增 `_coerce_bool` 接受 `true`/`false`/`yes`/`no`/`1`/`0`/`on`/`off`（大小写不敏感），对齐 Java SDK Jackson 字符串到布尔的强制转换行为。
- **新增文件**：`BUILD.yaml`（容器构建描述，声明镜像名、平台、环境变量与数据卷）、`Dockerfile`（多阶段构建，非 root 用户运行）。
- **联调测试调整**：`test_quotas_probes.py` 从 Dashserv 专用变量（`TAIYIFLOW_IT_DASHSERV_*`）改为通用服务通道 JWT 变量（`TAIYIFLOW_EXTERNAL_JWT`），服务通道地址从 `base_url` 推导。

### 变更（健康探针改为鉴权调用，2026-12-14）

`PlatformProbeClient.health()`/`health_check()` 此前以匿名请求访问 `/health` 与 `/api/health_check`（**行为变更**）。真实平台联调（2026-12-14，见 `scripts/integration/FINDINGS-localhost-2026-12-13.md` V.2）证实网关对这两个路径的匿名访问返回 302/401，匿名探针在实际部署中不可用。现三个探针端点统一走鉴权 `get`：携带 `Authorization: Bearer` 与凭证头，401 时按既有链路触发一次换牌重试。`RestClient.get_anonymous` 保留为通用匿名能力，不再被探针使用。Java 与 Node SDK 同日做相同修改。

### 修复（恢复请求补带 request_type，2026-12-14）

`AgentSession._recovery_request`（attach/resume 首帧）此前不携带 `request_type`，导致后端按 `client_type` 缺省回退（desktop → agent → hermes），与检查点冻结时的 `runtime_strategy` 不一致，ask/plan 运行的 resume 会被拒绝。现与 Java `AgentSessionImpl.recoveryRequest` 对齐，恢复请求固定回填 `run_context.request_type`；`tests/unit/test_recovery.py` 新增回归用例。

### 变更（AUTO 高危守卫补齐包装命令、行内变量与 git 间接执行盲区，2026-12-12）

对齐 Electron `574fb275` 的守卫修复，`AUTO` 模式下拒绝范围扩大（**行为变更**，此前放行；`CONFIRM` 不受影响）：

- **包装命令不再遮蔽内层命令**：`FOO=bar rm -rf /`、`xargs`/`timeout`/`nice`/`doas`/`strace`/`watch`/`busybox`/`toybox` 包装的高危命令按内层命令判定；命令段开头的 `VAR=value` 只记为环境变量赋值，`command_prefix` 权限规则按其后的命令匹配。
- **命令行内的加载器类环境变量**（`GIT_CONFIG_*`、`GIT_PAGER`、`PAGER`、`EDITOR`、`VISUAL` 等，与 `shell_exec` 的 `env` 参数共用清单）在 `AUTO` 下拒绝；`env` 参数的清单同步补入 git 自身的执行类变量与 `PAGER`/`EDITOR`/`VISUAL`。
- **git 间接执行入口**：`git config` 写入可执行配置键（读取、`--unset`、非可执行键的写入不受影响）、`git difftool -x/--extcmd`、`ext::` 远程传输、带值的 `--exec-path`、`submodule.<name>.update` 注入键。
- **分析预算耗尽**：候选数或输入长度超出默认预算时按放宽预算（16384 个候选、1 MB）重新分析，仍耗尽则拒绝并提示拆分命令或切换到确认模式。边界说明见 [SECURITY.md](SECURITY.md)。

### 变更（重连通知补投只拉未回执，2026-12-12）

对齐后端 `522a57cf6d` 与 Java `8ab0c75` 的新契约：

- **通知补投只拉未回执**：`fetch_recent_notifications` 请求在 `unread_only: true` 之外固定带 `unacked_only: true`（**行为变更**），只补投尚未回执的通知。数字员工处理完通知后只回执、不标记已读，此前已处理的通知会在每次重连时被重复补投，积压超过 20 页时最新的通知取不到。不支持该字段的后端会忽略它，行为与此前相同。

### 变更（文件搜索与递归 grep 的默认排除目录，2026-12-12）

对齐 Java 与 Electron 同日的工作区改动（两仓截至对齐时均未提交）：

- **递归 `grep` 自动排除重目录**：`shell_exec`（及 `shell`、`bash`、`execute_command`）执行 `grep` 且带 `-r`/`-R`/`--recursive`/`--dereference-recursive` 时，自动追加 `--exclude-dir`，跳过与 `search_files` 相同的默认排除目录（`node_modules`、`.git`、`dist`、`build` 等）。**行为变更**：此前递归 `grep` 会遍历这些目录，依赖较多时一次搜索可能长时间占满 CPU。调用方自己传了 `--exclude-dir` 或 `--no-exclude-dir` 时不追加；非递归 `grep`、`egrep`、`rg` 与其他命令不受影响。
- **`search_files` 新增 `includeExcludedDirs`**（默认 `false`）：为 `true` 时搜索默认排除目录；隐藏文件与目录仍受 `includeHidden` 约束。
- **`search_files` 的 `includePatterns`/`excludePatterns` 改为 ripgrep `-g` 语义**。**行为变更**：不含 `/` 的模式（如 `*.js`）此前只匹配搜索根顶层的文件，现在匹配任意层级的同名文件；排除模式（如 `src`）命中任意一层上级目录时，该目录下的文件一并排除。含 `/` 的模式仍按相对搜索根的完整路径匹配。
- **`search`/`grep` 跳过默认排除目录**。**行为变更**：此前不跳过任何目录。搜索根本身位于排除目录内时（如 `path="node_modules"`）照常搜索，没有开关可以关闭。
- 默认排除目录清单补入 `*.egg-info`（仅对递归 `grep` 的 `--exclude-dir` 生效）。规则见[搜索工具](docs/plugins.md#搜索工具)与[Shell 与后台进程](docs/plugins.md#shell-与后台进程)。

### 变更（Java SDK 跟进，2026-12-12）

对齐 Java `61aa9e6`、`f85c875`、`8ec6e70` 与后端 `a203a4222e`、`8006605956` 的新契约：

- **REST 登录重定向按目标路径判定**。**行为变更**：此前任意 302 都按凭证失效处理（触发一次换牌，最终抛 `ApiError(401)`）；现在仅当 301/302/303/307/308 的 `Location` 路径命中登录路径片段（内置 `/login`，大小写不敏感）时才如此，指向其他路径的 3xx（如后端自身的 307 斜杠规范化）保持原始状态码且不触发换牌。重定向形态的错误 detail 为「凭证已失效（网关重定向至登录页）…」。
- **登录路径可配置**：`RestClient(login_path_patterns=[...])` 与 `worker.yml` 顶层 `login-path-patterns`（`DigitalWorker` 同名参数），声明即替换默认值，空白条目丢弃，全空回落默认。
- **2xx 标量 JSON 视为登录页**（对齐 Java `isNonJsonSuccess`）：JSON 调用收到 `200` 且响应体不是 JSON 对象或数组（如 `"ok"`、`123`）时按登录页处理；空响应体仍返回 `{}`。
- `get_bytes` 下载路径补齐登录重定向判定（先换牌一次再重试）。
- **通知补投翻页**：`fetch_recent_notifications` 请求固定带 `unread_only: true`（**行为变更**），并沿回复的 `next_cursor` 自动续取，单次请求最多 20 页，游标不前进即停。此前只取一页，离线通知较多时会漏掉最新的投递。
- **恢复通知回执 REST 优先**：`send_resume_notification_ack` 先调用 `POST /api/v1/run/checkpoints/{checkpoint_id}/resume-notification-ack`，失败时回落 WS 帧；只有送达成功才抑制平台对同一 `notification_id` 的重投，未送达时返回 `False` 并释放本地认领（此前 WS 掉线时回执未送达也会吞掉重投）。`CollaborationPlugin` 新增 `rest_poster` 参数。
- **cancelled 终态确认 REST 优先**：`PlatformTaskReporter` 新增 `set_cancelled_feedback_identity()`，登记后先调用 `POST /api/v1/agents/client/collaborations/{task_id}/feedback`，接口被拒或受理后快照未流转为 cancelled 时回落 WS `task.status`；409 重读一次快照后重试，401 交给换牌重试而不回落 WS。`DigitalWorker` 启动时自动登记，并让默认回报器与协同插件共用 Worker 可换牌的 REST 客户端。

### 变更（Phase 26–28 收尾补齐，2026-12-12）

- **会话关闭时停止后台进程**：`AgentSession.aclose()` 会停止该会话仍在运行的后台进程（对齐 Java `ShellPlugin` 的 `onClose`）。**行为变更**：此前关闭会话后这些进程会继续运行，直到自然退出或 Agent/Worker 关闭。一次运行到达终态（如 DONE）不停止后台进程。
- `write_file` 与 `file_edit` 原子写的临时文件改名为 `.taiyiflow-*.tmp`，与工作区扫描的跳过规则一致，扫描进行期间的写入不再可能被计为文件变更。
- **修复 Worker 的平台恢复通知竞态**（对齐 Java D-AT-RESUME-RACE）：恢复通知早于被冻结的源流关闭到达时，此前回 `already_running`，任务随后永久搁浅；现在把恢复延迟到会话落定后执行，运行已直接结束则回 `ignored_stale`。等待上限 120 秒，到期不回执，由平台重投通知。
- **ready 检查点复位挂起标志**（对齐 Java D-AT-RESUME-RACE-2）。**行为变更**：同一次运行的流上先出现 waiting、后出现 ready 的 `tool_suspend` 检查点时，流正常结束后会话状态由 SUSPENDED 改为 DONE；未出现 ready 检查点的挂起运行仍为 SUSPENDED。`RunContext` 新增 `has_outstanding_suspensions`，并以 `tool_suspend` 检查点事件中的 `waiting_call_ids`/`uncertain_call_ids`（如有）作为权威挂起集。

### 新增（Phase 27：介入事项，上游对齐 2026-12 批次，2026-12-11）

- **`request_user_action`（27.1，对齐 Java AT-A）**：请用户本人完成登录、授权、扫码等操作并挂起会话，等待用户在待办中确认。`TaiyiAgent(enable_request_user_action=True)` 或 Worker 配置 `tools.request-user-action.enabled: true` 显式开启，默认不注册。参数为 `title`、`reason`、`url`、`timeout_seconds`；平台 `/config` 的 `feature_flags.support_suspend` 不为 `true`（含读取失败）时返回降级提示而不挂起。该工具归入需要确认的写操作类。用法见[插件](docs/plugins.md#request_user_action)。
- **浏览器登录页探测（27.2，对齐 Java AT-B）**：`navigate`、`tabs_create`、`click` 后判断当前页面是否为登录/授权页，命中时在结果末尾追加系统提示。**行为变更**：命中时这三个工具的结果由对象变为文本（原结果的 JSON 加提示）。`BrowserSettings` 新增 `login_gate_detection`（默认开）、`login_path_patterns`、`sso_login_url`，Worker 对应 `tools.browser.login-gate-detection`、`login-path-patterns`、`sso-login-url`；未显式配置 `sso_login_url` 时会读取一次平台 `/config` 的 `xeai_sso_login_url`。规则见[浏览器工具](docs/browser.md#登录页探测)。
- `ServiceConfig` 新增 `support_suspend()` 与 `sso_login_url()`。

### 新增（Phase 26：执行面与连接诊断，上游对齐 2026-12 批次，2026-12-11）

- **工作区扫描审计（26.4，对齐 Java XD-A）**：`shell_exec`（及 `shell`、`bash`、`execute_command`）新增 `scan_workspace` 与 `fileOperations` 参数，结果新增 `file_operations` 与 `workspace_audit`。命令结束后按元数据比对工作区（忽略依赖、构建、缓存、状态与凭证目录），上报 `create`/`edit`/`delete`；命令也可以声明自己创建、修改、移动或删除的文件，目录声明展开为逐个文件（上限 1000）。扫描有硬上限（深度 12、条目 20000、耗时 250 毫秒），命中上限、读取失败或扫描期间目录被修改时标记为不完整，不输出部分结果。新增 `taiyiagent.WorkspaceAudit`。**行为变更**：(1) 解释器与构建类命令缺省开启扫描，这类命令的结果多了上述两个字段，按字段集合做严格断言的调用方需同步；(2) 四个别名的工具描述改为中文，与平台其他工具一致；(3) 工具注册时新增会话结束回调，`PluginManager` 新增 `register_session_finish()`。规则见[插件](docs/plugins.md#工作区扫描审计)。
- **协同连接诊断（26.1）**：就绪超时的异常文案改为 `Collaboration connection was not ready before timeout`，期间有过连接失败时附上最近一次错误的摘要（仅异常类名与 HTTP 状态码，不含消息、URL 与凭证）。
- **握手 `device-name`（26.2）**：协同握手 query 新增 `device-name`，取 Worker 配置 `identity.device-name`，留空时取主机名（截断到 64 字符）。
- **`notification.read_sync` 显式忽略（26.3）**：该事件此前落入未知消息分支，现在显式忽略并做去重日志，行为不变。

### 新增（Phase 25：协同主体、通知与待办，上游对齐 2026-12 批次，2026-12-11）

- **接入凭证与握手类型（25.1/25.2，对齐 Java PN-B/D4）**：`WorkerAuth.with_principal_credential()` 把 `tyac-` 接入凭证叠加在账号凭证上，仅经 `X-Taiyi-Principal-Credential` 头发送；配置新增 `auth.principal-credential-secret`、`identity.principal-id`、`auth-base-url`（persistentToken 的换牌基址，首次换牌与 401 刷新都使用）与 `collaboration-client-type`。握手 `client-type` 缺省按认证形态推导：接入凭证 `assistant`、API Key/JWT `agentbot`、persistentToken `text`；人账号自报 `assistant`/`agentbot` 在认证前报错。
- **行为变更：API Key/JWT 形态 Worker 的协同握手 `client-type` 由固定 `text` 改为 `agentbot`**。依赖旧值的部署请显式配置 `collaboration-client-type: text`。
- **会话归属主体（25.2）**：`ChatRequest` 新增可空的 `principal_id` 与 `actor_principal_id`；`TaiyiAgent(principal_id_supplier=...)` 在每次发起对话时读取并填充未设置的 `principal_id`（显式值优先）。
- **todo 派发执行（25.3/25.4，PN-C）**：能力串补 `task.todo.v1` 与 `coordination.v1`；`TaskDispatch` 新增 `target_principal_id`、`source_principal_type`、`source_principal_id`、`files`。todo 与 remote_task 走同一 Flow 会话链路：`child_session_id`/`child_run_id` 作为会话与运行标识，`files` 进入 `input_files`，`request_mode` 非空时必须是 `ask`/`plan`/`agent`；与 Worker 绑定 flow 不一致时拒绝执行。来源主体为其他 `agent` 且两步只读确认同账号时转发 `actor_principal_id`，其余情况不转发。
- **通知回调与结果对账（25.5，PN-A）**：`WorkerHook.on_notification(delivery)`；就绪后补拉最近 50 条通知；`intent=task_result` 触发只读对账——平台终态与本地不一致时告警并回调 `on_error("task-result-reconcile", ...)`，不取消、不重放。同一 `任务:状态` 只对账一次（上限 1000 条），查询失败的任务冷却 60 秒，本地无执行记录的任务不查询平台。带接入凭证的 Worker 被踢出且原因含「凭证」时按 `on_error("credential", ...)` 通知。
- **派发待办与知会（25.6，PN-D/D2）**：新增 `TodoCreate`、`NoticeCreate`、`NotificationPolicy`、`PrincipalClient`（包根与 `taiyiagent.worker` 均导出）；`DigitalWorker.dispatch_todo()`、`dispatched_todo_status()`、`send_notice()`、`notification_policy()`、`update_notification_policy()`。带 `tyac-` 接入凭证时这些调用在本地拒绝（不在后端 REST 白名单内）。
- **通知类调度（25.7，S-14）**：`schedule_create`/`schedule_update` 新增 `action_kind` 与 `notice_payload`（白名单键，`text` 必填）；`ScheduleRoute` 新增 `principal_id`。
- **行为变更：任务结果文本剥离 think 块（25.8）**：默认任务路由与 schedule 的结果 `text` 去除 `<think>…</think>` 块，可见段以空行拼接，未闭合块之后的内容丢弃；此前结果文本保留 think 标签。`summary` 的取值不变。
- `PlatformTaskReporter` 新增可选参数 `credential_headers`；`WorkerConfig` 新增 `auth_base_url`、`collaboration_client_type`。

### 修复（Phase 24：可靠性与现网契约修复，上游对齐 2026-12 批次，2026-12-11）

- **定时任务终态回报改走协同 WS（破坏性：`TaskReporter.timeout()` 签名变更）**（24.1，对齐 Java S-7/D1）：schedule 的 ack 与终态回报封套补 `task_id=run_record_id`（后端对 `task.*` 事件必填，此前被封套校验拒绝、只能靠 REST 兜底）。`DigitalWorker` 为默认 `PlatformTaskReporter` 接线 WS 发送器后，success/failed/running/timeout/cancelled **只走 WS**，WS 不可达时抛错并进入 `REPORT_UNKNOWN`，待 `connection.ready` 后补传（只补回报，不重新执行）；未启动协同插件的 Worker 仍回退 REST。新增 `ScheduleStatusReport`、`ScheduleStatusSender`、`PlatformTaskReporter.set_schedule_status_sender()`；`TaskTimeoutError` 增 `duration_ms`。**迁移**：`TaskReporter.timeout` 签名由 `(task, error)` 改为 `(task, error, duration_ms=0)`，执行器以三个位置参数调用——自定义 reporter 必须同步增加该参数，否则回报抛 `TypeError` 并落入 `REPORT_UNKNOWN`。`CollaborationPlugin.send_schedule_status` 增可选 `duration_ms`（仅正整数时发送）与 `cancel_request_id`。
- **平台取消正在执行的定时任务（D6）**：新增入站分支 `schedule_task.cancel`（`on_schedule_cancel` 回调、`ScheduleCancel` 模型）与重连后的 `schedule_runs.recent` 取消补投（按 `cancel_request_id` 去重）。`TaskExecutor.schedule_cancel` 以 `run_record_id` 为锚点：取消先于派发到达时暂存并在派发时拒绝启动，重复取消幂等，已终态返回 `False`。**行为变更**：`TaskExecutor.cancel_all` 现在同时取消在途的 schedule 运行（此前显式跳过）。
- **重连补投改用偏移量分页（D2）**：`tasks.fetch_recent` 与新增的 `schedule_runs.fetch_recent` 使用 `{limit, offset}`，不再依赖后端已不返回的 `next_cursor`；未完成任务超过 20 条时可继续拉取后续页。**Python 新增的有界保护**：每次连接每个事件最多续拉 50 页（Java 不设上限），剩余条目留待下一次重连补投。
- **任务执行中断连不再误报失败（D3）**：默认任务路由的会话在执行中进入断连后，任务保持 RUNNING 等待重连恢复续跑。**Python 新增的有界保护**：等待上限 300 秒（Java 不设上限），超时后仍按失败收尾。
- **服务端优雅停机的网络冻结不再误判为执行成功（D4）**：收到 `agent_loop_network_freeze_requested` 或 `pause_reason=network` 检查点后，WS 关闭即使带 `run_finished:true` 也落 `DISCONNECTED` 而非 `DONE`，截断的输出不再作为成功结果回报。恢复退避以冻结事件的 `retry_after` 与 503 `server_draining` 的 `retry_after` 为下限，并受 `recovery_max_backoff` 封顶。新增关闭码 `CloseCode.SERVICE_RESTART = 1012`：MANUAL 下该关闭码按可恢复断连处理（此前按错误失败）。用户暂停/取消、工具挂起与 license 终态错误的既有优先级不变。
- **网关登录页按凭证失效处理（D5）**：凭证失效时部分网关对 JSON 调用返回 200 的 HTML 登录页，此前抛通用 `TransportError`（JSON 解析失败）。现在 JSON 调用路径收到「2xx 但响应体不是 JSON」（不限于 `text/html`）时，先触发一次换牌重试，仍为异常则抛 `ApiError(401)` 并带明确 detail；空响应体仍按无内容处理返回 `{}`。**行为变更（2026-12-11 口径明确）**：任意调用（含 `get_bytes`、`request_raw`、`stream`）收到 302 时同样按凭证失效处理并触发一次换牌重试，此前抛 `ApiError(302)`；JSON 调用收到 2xx 非 JSON 响应体此前抛通用 `TransportError`，现在按 401 处理。其他 3xx 与非 2xx 的 HTML 保持原状态码；原始字节与下载路径的 2xx 响应体不做 JSON 判定。persistentToken 换牌端点返回登录页时抛明确文案的 `AuthenticationError`（不清除已存凭证）。依赖旧解析错误的调用方需改为按 `ApiError.status_code == 401` 分支。
- **派单缺 `flow_id` 时回填默认 flow（G5）**：新增 Worker 配置 `request.default-flow-id` 与 `DigitalWorker(default_flow_id=...)`；payload 缺 `flow_id` 时按 `request.default-flow-id` 的取值处理：留空则任务快速失败，不发起任何执行；显式 flow 用它回填；哨兵 `SERVER_DEFAULT` 解析平台 `/config` 的 `default_flow_id`。回填的 flow 同时作为 todo 的跨 flow 绑定 flow。payload 自带的 `flow_id` 不受影响。与 Java 一致；唯一的差异是 `SERVER_DEFAULT` 按需解析，而不是在 Worker 启动时解析。用法见[数字员工](docs/digital-worker.md)。

### 变更（Phase 23：WS 握手移除 `__TOKEN__` query，统一 Bearer 头，2026-12-03）

- **对话 WS 与协同 WS 握手不再携带 `__TOKEN__` query，鉴权统一 `Authorization: Bearer` 头**（对齐 Java SDK 同日变更）：生产网关 ssoauth 对 WS 握手只认 Bearer 头，后端身份解析（`get_websocket_loginuser`）同样只读 headers，`__TOKEN__` query 在网关与后端均无消费点，此前「保留以兼容直连后端」的说法不成立；移除后令牌不再进入 URL（访问日志/代理日志/URL 留存的泄漏面收敛）。每次连接/重连仍动态取最新令牌注入 Bearer 头，`credential_headers` 显式提供的 Authorization 优先，空令牌不注入头。协同 WS 的 client-id/device-id/connection-role 等握手 query 不变；日志与异常脱敏对 `__TOKEN__=` 的防御性覆盖保留。**迁移**：正常调用方无需改动；依赖「从 WS URL query 读取令牌」的自建代理/网关旁路需改为读取 Authorization 头。直连后端时协同 WS 身份解析只读凭证头的既有要求不变（`credential_headers` 提供 `X-Credential-Username` 等），详见[部署指南](docs/deployment.md)。

### 修复（Phase 17.11：执行控制死锁与 pause 终态缺口，2026-12-03）

- **本地 `pause()` 受理（`pause_requested`）后将正确终态化 `PAUSED`**：服务端用户暂停检查点事件到达、或检查点事件丢失但流 close 到达时，会话不再被误读 `DONE` 或悬挂在 `PAUSING`（对齐 Java `finalizeUserPause`/`handleStreamClose` PAUSING 分支）。
- **消费者回调内调用 `pause()`/`cancel()` 不再死锁**：工具分派改为并发任务执行，等待审批的工具不再阻塞事件流读取；控制调用可正常观察服务端检查点/close。终态转换（`interrupt`/失败/新流）统一取消在飞工具任务，不留后台孤儿；流结束前在飞工具的 REST 回报仍先完成再终态化（工具结果回报契约不变）。
- **并发化配套时序保障**：工具调用在分派前同步标记观察（AUTO 恢复不会在「工具事件+立即断流」时误判可安全 restart）；消费者读到工具事件后立即 `approve(call_id)` 能命中已注册的审批请求；流终态后完成的工具分派不再抛 `Cannot change state of finished Timeout`。
- **`pause`/`cancel`/`interrupt` 不再吞掉消费者未读事件**：终止标记追加在已排队事件之后（如暂停检查点事件本身可被消费）；事件队列背压语义不变（慢消费者不丢消息，仅心跳可丢弃）。

### 修复（Phase 22：Worker 显式暂停不再被协同重连覆盖，2026-12-02）

- **`DigitalWorker.pause()` 后协同连接就绪（首连晚到或断线重连）不再意外恢复接单**（14.1 遗留缺陷收口，Q24=A）：`WorkerRuntime` 增显式暂停标志，`online()` 遇暂停保持 `PAUSED` 不接单，仅显式 `resume()` 解除；重连后的 Outbox 补传、死信对账与断连会话恢复轮照常执行（对账不是接新任务）。新增只读属性 `WorkerRuntime.paused` 与 `WorkerRuntime.resume()` 方法（`DigitalWorker` 公开 API 不变，`health_status()` 字段不变）。修复只会更严不会更宽：此前暂停被重连解除属缺陷行为。Java `WorkerRuntime.online()` 存在同源缺陷（且其任务完成回调在暂停期间也会翻转状态），Python 先行修复，跨 SDK 提案待提交。语义见[数字员工](docs/digital-worker.md)。

### 新增（Phase 21：后端挂起调用展示字段与主体口径对齐，2026-12-02）

- **`WaitingToolCall` 展示字段补齐**（21.1，后端 `839f34b7ed`）：waiting 列表与详情模型增 `session_title`（会话无标题为 `None`）、`requester_user_id`、`requester_name`（服务端回退用户名→userid，用户不存在为 `None`）、`requester_kind`（主体类型：人账号 `desktop`，服务账号 `agentbot`）四个可空字段。`requester_kind` 保持字符串前向兼容（后端 `68944120f6` 已把 `virtual_person` 改名 `agentbot`，未来新增 kind 无需模型改动）。纯增量字段，旧载荷解析与既有调用不受影响。已办审批列表（`/agents/client/tool-calls/resolved`）按 Q23=B 口径不纳入客户端面。
- **主体口径核查注记**（21.2，后端 `68944120f6`/`038224f83d`，无代码改动）：`ChatRequest.client_type` 取值与后端一致；协同握手终端映射由后端统一负责（SDK 自报 `device-type=python` 与 Java 同构）；`client_directory.principals()` 透传天然兼容 agentbot 改名与新增部门字段；`task_kinds` 新增 `todo` 仅存在于主体联系名单策略面，协同任务派发枚举不变。口径见[协同与定时任务](docs/collaboration.md)。

### 新增（Phase 20：Schedule 链路对齐 Java a78c9c8/ce58518 差距审查，2026-12-02）

- **Schedule 创建/更新链路对齐 Electron**（20.1/20.2，S-1~S-6）：`schedule_create`/`schedule_update` 的 `session_mode`/`timeout_seconds`/`mcp_server_ids`/`skill_names` 收敛进 `metadata_payload`（后端顶层静默丢弃这些字段）；`reasoning`/`model` 运行策略快照持久化（缺省取会话 RequestDefaults）；update 先读 saved 合并 metadata 再 PATCH（防整体替换丢字段）；`timeout_seconds` 取整并接受数字字符串，参数类型非法报错不静默清除；existing 会话终态校验；working_directory 以 workspace 兜底；调度类型切换清理互斥参数。
- **`ScheduleRoute` 受信路由**（S-4，包根导出）：`TaiyiAgent` 以自身 `client_type`/`client_id`/`device_id` 接线默认路由；create/update/list/toggle 强制覆盖模型传入的路由字段（不可伪造）；**缺路由或路由不完整时 create/update 直接拒绝**（避免平台缺省派往 desktop）。`ScheduleRoute.worker(client_id, device_id)` 工厂映射 cli。
- **schedule 执行侧对齐**（20.3~20.5，S-8/S-9/S-11/S-13）：下发 payload 的 `metadata.reasoning`/`metadata.model` 生效；`request_mode` 路由——`ask`/`plan` 设置对应请求类型，`command` 把 prompt 经 **shell_exec 同一权限/AUTO 守卫/Hook/白名单链**执行（不另开执行通道）；结果增 `summary`（按 `split_assistant_message` 分段取末条可见 AI 消息、剥 think、≤100 字）与 `duration_ms`；新建会话执行后设标题「定时任务标题：{name}」。`StreamEvent` 增 `is_split_assistant_message` 访问器。
- **timeout 客户端预算与独立终态**（20.4，S-10）：schedule 执行按 `timeout_seconds`（缺省 300s）预算包裹，超时仅 interrupt 本地执行并回报 `status=timeout`；新增 `TaskTimeoutError`、`TaskExecutionState.TIMEOUT`（不再折入 FAILED）与 `TaskReporter.timeout()` SPI（协议带默认实现回退 failure，自定义 reporter 无需改动即可工作，覆写后可回报独立 timeout 终态）；回报失败进 REPORT_UNKNOWN 补偿重试。**行为变更**：reconcile 快照 `timeout` 状态映射由 FAILED 改为独立 TIMEOUT，对其做终态断言的调用方需同步。
- **断连 10 轮阶梯恢复**（20.6，S-12）：schedule prompt 执行中断连后按 Electron 同款阶梯（1/2/5/10/20/30×4 秒）恢复——运行记录预检（final 静默停止/superseded 与任务禁用过期回报 cancelled）、每轮查会话 executing 标志（已结束放弃且**不服务端 cancel**）、检查点发现失败独立退避不计轮、仅 network 且无需用户确认的检查点续跑（不重发提示词）、服务端仍在执行时延长等待、剩余预算耗尽回报 timeout。

### 新增（Phase 19.4：flow_adapter 请求定制钩子，2026-12-02）

- **`TaiyiAgent(flow_adapter=...)` 可选同步回调**（对齐 Java `FlowAdapter.customize`）：`Callable[[ChatRequest], ChatRequest | None]`，在每次新执行请求（`chat()`/`retry()`/`repeat()`/执行丢失安全 restart）出站前调用，时序与 Java 一致——`request_defaults` 之后、客户端身份与 `execution_mode` 装配之前；`attach()`/`resume()` 恢复请求不经过定制。返回 `None` 保留就地修改，返回 `ChatRequest` 替换请求（`session_id` 重新固定为当前会话），其他返回类型抛 `ConfigurationError`；回调异常向调用方传播、请求不发出。新增可选参数，无 API 破坏。用法见[Agent 与会话](docs/agent-and-session.md#flow_adapter-请求定制)。

### 修复（Phase 19.3：恢复请求回放 client_mcp_servers 快照，2026-12-02）

- **attach/resume/retry/repeat 与执行丢失安全 restart 的首帧回放 `client_mcp_servers` 绑定快照**（对齐 Java `RunContext.clientMcpServers` / `recoveryRequest()`）：`RunContext` 新增 `client_mcp_servers` 深拷贝快照，在 start 路径工具装配完成后捕获；恢复与模板路径回放快照而非按当前插件重新派生——运行中注销插件不再导致恢复首帧丢失工具绑定。无本地工具时字段保持省略（线上 JSON 不变）。后端 resume 实际从落库 origin_message 恢复绑定（恢复首帧同名字段被忽略），本项为协议完整性对齐，不改变平台侧绑定行为；无 API 破坏。恢复首帧字段口径见[执行控制与恢复](docs/execution-control.md)。

### 修复（Phase 19.2：媒体理解 validation 阶段结构化收口，2026-12-02）

- **媒体工具前置错误统一纳入 `failed_stage="validation"` 结构化失败**（对齐 Java `cee51a3` D-MEDIA-VALIDATION）：`/config` 拉取失败（平台不可达）、路径解析失败、扩展名不支持、业务 Flow 缺失此前落入无载荷的裸 `ToolResult.fail`，现与 upload/understanding 阶段一致携带 `failed_stage` 与 `uploaded_files` 回执；`document_unstructured` 同步收口。**上传前批量本地预检**（非普通文件/空文件/超限/超数量）提前到任何上传动作之前：任一文件非法则整批失败且零上传（原逐文件校验，第 2 个文件非法时第 1 个已上传）。行为收紧仅限失败路径的结构与上传时机，成功路径不变。
- 新增包根导出 `validate_files(files, limits=None, allowed_extensions=None)`（对齐 Java `FileClient.validateFiles` 批量预检）；`FileClient.upload_many` 改为先整批预检再上传。失败载荷口径见[插件与工具](docs/plugins.md#媒体理解)。

### 变更（破坏性收紧，Phase 19.1：git 配置注入守卫矩阵扩充，2026-12-02）

- **AUTO 高危守卫的 `git -c`/`--config-env` 注入键矩阵扩充**（对齐 Electron `ff1c50e2` / Java `a80fcd2`，三层拦截）：① 固定键由 5 个扩至 17 个精确匹配（新增 `core.askpass/gitProxy/hooksPath/alternateRefsCommand`、`sequence.editor`、`interactive.diffFilter`、`gpg.program`、`gpg.ssh.program`、`sendemail.sendmailcmd`、`uploadpack.packObjectsHook`、`instaweb.httpd`、`man.cmd`）；② 整段前缀拦截 `alias.`/`credential.`/`pager.`（原仅 `alias.` 前缀 + `credential.helper` 单键，`credential.<url>.helper`、`pager.<cmd>` 等此前放行）；③ 子键族由 `filter.*.clean/smudge/process` 1 族扩至 8 族（新增 `diff.*.textconv/command`、`difftool.*.cmd`、`mergetool.*.cmd/path`、`browser.*.cmd/path`、`man.*.cmd/path`、`merge.*.driver`、`tar.*.command`）。固定键改精确匹配（原前缀匹配），`core.pageroff` 等良性近似键不再误拦。④ `--config-env` 命中注入键**直接拒绝**：其值是环境变量名而非配置值，真实载荷在 argv 中不可见，`!` 前缀复查无法覆盖（原按 `-c` 同路径处理，无 `!` 前缀时放行）。**迁移**：AUTO 档依赖上述被拦形式的自动化需切换 `CONFIRM` 档（ASK 裁决不受影响）或配置显式 allow 权限规则；良性键（`user.name`、`color.ui`、`--config-env user.name=NAME_ENV` 等）不受影响。守卫口径见[权限策略](docs/hooks.md)与 SECURITY.md。

### 新增（Phase 18：Electron 工具契约差距补齐，2026-12-02）

- **read_file 读取契约**（18.1）：可选 `start_line`/`end_line` 按行窗口、`max_bytes` 输出上限；GBK/Big5/UTF-16/32（含 BOM）自动编码探测转换（返回 `encoding`）；二进制文件返回 `binary: true` 而非报错；结果携带 `total_lines`/`total_bytes` 元数据；超限按 UTF-8 字符边界安全截断（`truncated: true`）。workspace 与符号链接守卫不变。
- **shell_exec 参数面**（18.2）：`command + args` 结构化 argv（字面量传递，不经 shell 再解析；AUTO 守卫按结构化 argv 分析）、显式 `env` 合并（敏感值统一脱敏）、`stdin`/`stdinPrompt`（后者经 `UserInteractionHandler` SPI 收集）、按调用 `timeout`（上限 6000s）、`workingDirectory`/`working_directory` 别名（`cwd` 兼容保留）、`taskName`/`expectJson`。不提供 `rawCommand`（Q18=B，「不使用 shell=True」安全底线）。`task_delete` 与 `task_cleanup` 语义分离（Q19=A）：单删必须携带句柄且拒绝运行中进程，批量清理保持原语义。配套安全加固：AUTO 档新增加载器类 env 注入守卫（`guard_loader_env`，键清单与 Electron 一致——`LD_*`/`DYLD_*`/`NODE_OPTIONS`/`PYTHON*`/`BASH_ENV`/`GIT_CONFIG_*` 等命中即 DENY，CONFIRM 档保持 ASK），封堵显式 env 引入后绕过命令文本分析的任意代码加载面。
- **SKILL 标识面**（18.3）：`skill_fetch/upload/delete` 支持 `skill_dir > slug > name` 三级标识（大小写不敏感）；`skill_create` 增 `overwrite`（默认不覆盖）与友好名称自动 slug 推导（`AI Deploy Helper` → `ai-deploy-helper`，纯中文名回退稳定 `skill-<digest>` 目录）；frontmatter `name` 不再要求等于目录名（本地技能 slug 以目录名为准）；`skill_upload` 增 `display_name`/`summary`/`version` 透传（后端 multipart 契约支持）。
- **write_file mode 与 file_edit 冲突诊断**（18.4）：`write_file` 增 `mode: create/overwrite/append`（create 已存在报错、append 追加，默认 overwrite 兼容不变）；`file_edit` 冲突结果携带 `prefetched_read`（当前全文与元数据）、`nearest_excerpt`（带行号邻近摘录）与 `retry_hint.recommended_args`（可直接构成下一次 edit 参数，含最新 `expected_sha256_before`），省去一次 read_file 往返。
- 范围定案：18.5 legacy SSE 型 MCP 与运行时管理工具 7 件套不纳入（Q20=B）、18.6 负载感知节流暂缓（Q21=B），口径登记 [MCP 接入](docs/mcp.md)。全部新增参数可选、既有调用行为不变；文档同步 [插件与工具](docs/plugins.md)、[技能配置与供应](docs/skills.md)。

### 变更（破坏性）

- **`ToolResult.success` 类型由 `bool` 改为 `bool | None`（Phase 17.1 挂起支持）**：挂起结果（`ToolResult.suspended(...)`）不携带 `success`，由平台等待外部终态。**迁移**：对 `ToolResult.success` 做无条件布尔运算或直接断言 `is True/is False` 的调用方需先判 `result.is_suspend`（或 `success is None`）；`ToolResult.ok/fail` 行为不变。

### 新增（Phase 17：工具挂起 SUSPEND 与检查点终态对齐）

- 挂起生产者：`ToolResult.suspended(...)` 工厂与 `ToolSuspendPayload`（wire 字段 `result`/`response`/`deadline`，extra=forbid；`result` 内 `correlation_id`≤128、`result_token`、`approvers`≤64、`approval` any/all/quorum、`notify`）；reporter 载荷携带 `suspend`，ack 解析 `ToolSuspendAck`（`correlation_id`/`deadline`/`notify`/`todo_url`）；`result_token` 沿用统一脱敏链，不落日志/事件/Outbox 明文。新错误码 `tool_call_success_required`/`invalid_suspend_payload`/`invalid_approval_rule` 按 400 类不重试。非流式请求的 SUSPEND 由后端降级 error，SDK 不做本地降级。
- 会话状态机三态区分（含 Java `fc769db` 用户暂停检查点识别同源修复）：`agent_loop_checkpoint_created` 按 `pause_reason` 区分 `tool_suspend` → 新终态 `SessionState.SUSPENDED`、`user` → `PAUSED`、`network` → 既有恢复路径；close 不再无条件判完成。支持 `agent_loop_waiting` 消息与 `tool_call_status` 事件（`StreamEvent.tool_call_status` 读取脱敏 `suspend_metadata` 与 `approval_tally`，前向兼容）。
- 回填/查询/投票客户端 `agent.suspended_tools`（`SuspendedToolCallClient`，包根导出）：`submit_results`（幂等回填，`submission_id`≤64，`call_id`/`correlation_id` 二选一）、`list_waiting`（limit 1–200）、`get`（详情含 approval 规则与 tally）、`decide`（approve/reject，驳回 comment 必填≤2000，改投 409）。新模型 `SuspendedToolResultItem`、`SuspendedToolResultSubmitResult`、`ApprovalTally`、`WaitingToolCall`、`ToolDecisionResult`。
- 外部系统回填客户端 `agent.external_tool_results`（`ExternalToolResultClient`，包根导出；Phase 17.6，决策 Q16 由 B 改 A，2026-12-01 用户确认，对齐 Java `externalToolResults()` / `Builder.externalCredential`）：`submit_with_result_token`（结果令牌只走每请求 `X-Taiyi-Result-Token` 头，一次性传入，不进凭证供应器/日志/异常/workspace；错误令牌 401 `result_token_invalid`）与 `submit_as_service_account`（服务账号 Bearer + 网关注入 `x-app-id`）。`TaiyiAgent` 新增 `external_credential` 供应器与 `external_base_url` 路由基址参数：生产外部回填走后台 JWT 网关路由（BUILD.yaml `jwt: /taiyi/backend/api`），composer SSO token 过不了该路由，agent 凭证为 SSO token 时必须配置专用供应器；agent 自身走 SSO 路由、外部回填走 JWT 路由时用 `external_base_url` 单独指定外部客户端基址（缺省沿用 agent `base_url`）；未配置凭证时回退 agent 自身凭证，无有效凭证本地快速失败（不发匿名请求）。真实网关 JWT 闭环复验 14/14 PASS、服务账号分支（x-app-id→Dashserv）闭环复验 14/14 PASS（均 2026-12-01，计划 7.2 #15；服务账号 JWT `iss` 为 Dashserv consumer 凭证 key，异应用 403 `tool_call_forbidden`）。`submission_id` 必填≤64 不自动生成（外部重试必须复用同一幂等键）；模型与登录态回填共享（Java 决策 D3）。用法见[传输协议参考](docs/protocol.md#外部系统回填入口agentexternal_tool_results)。
- 恢复对账：waiting run 状态不视为执行丢失、不触发安全 start；`/run/checkpoints/resumable` 只回 paused/ready，SDK 不对 waiting 检查点发起租约恢复；`ResumableCheckpoint` 增加 `pause_reason`/`resume_stage`/`requires_user_resume` 字段。挂起 ack 不入 Outbox 重放；deadline 到期由后端按失败回填。
- Worker：`SUSPENDED` 会话可被平台 `resume_requested`（reason=`tool_results_ready`）推送采纳；复用既有 `notification.deliver`（tool_approval / tool_approval_resolved）通道，不新增主备/选举抽象。
- 网关双通道地址推导（Phase 17.7，对齐 Java `c396989` ServiceEndpoints）：`taiyiagent.transport.resolve_service_base_url`（尾段 `/taiyi/composer` → `/taiyi/backend`，显式优先、非网关复用、去尾斜杠）；`TaiyiAgent(service_base_url=...)` 与 `agent.service_base_url` 属性，外部回填客户端基址优先级 `external_base_url` > `service_base_url`（含推导）> `base_url`（既有显式 `external_base_url` 用法不变，向后兼容）；`WorkerConfig.service_base_url`（worker.yml `service-base-url`）、`DigitalWorker(service_base_url=...)` 与 CLI 透传。
- Worker 挂起任务闭环（Phase 17.7，对齐 Java `bc2baa8` TS-D）：`RunContext` 增 `waiting_call_ids`/`uncertain_call_ids` 观察集（仅观察不回填恢复请求）；`AgentSession.attach_waiting(run_id)` 被动收养（仅 IDLE 且无 run 身份，置 SUSPENDED，无流无重放，cancel 仍达服务端）；`interrupt()` 对冻结态（PAUSED/SUSPENDED）为 no-op，保持服务端冻结；默认任务路由 SUSPENDED 与 PAUSED 同走等待唤醒（任务保持 RUNNING 不回报终态，冻结期零平台进度），`WorkerHook.on_task_waiting(task_id, waiting_call_ids)` 本地单次通知（防重、观察者异常隔离）；SUSPENDED 会话的平台 resume 通知即唤醒源（不再回 already_running）；重启对账 `adopt_waiting_task` 对 running 的 agent-session 任务只读探查 `tool-calls/waiting`，命中被动收养（零重放零回报，探查失败 fail-closed 留待下轮）。
- stop() 本地脱离与收养终态回报（Phase 17.7，对齐 Java `568225e` TS-7 缺陷修复）：`TaskControl.detach()`（默认回退 cancel）+ `TaskDetachedError` + `TaskExecutor.detach_all()`（drain 前本地脱离，不回报终态，平台任务保持 RUNNING）；`DigitalWorker.aclose()` 改先 detach 再 drain（冻结任务不自行结束，用户取消仍走 task.cancel 通道）；`TaskExecutor.complete_adopted(task, result, error)`（幂等、绝不重执行）+ 收养会话终态观察（平台 resume 驱动到 DONE/ERROR 后单次回报，再冻结继续观察）+ `on_task_finish` 通知。
- 文档：[传输协议参考](docs/protocol.md)新增「工具挂起（SUSPEND）协议」节（含外部回填协议说明）；[插件与工具](docs/plugins.md)新增「挂起工具（SUSPEND）」用法与示例。真实平台挂起-回填-恢复闭环待使用方联调。

### 变更（破坏性收紧）

- **`READONLY` 策略改为只读白名单制（fail-closed，跨 SDK 对齐提案 H1，决策 D1-A/D3-A）**：白名单之外的工具（MCP `c_*` 工具、自定义注册工具、`run_subtask` 及其他未知名称）由放行改为拒绝，工具目录同步隐藏。**迁移**：依赖「READONLY + MCP/自定义工具放行」的部署需为相应工具配置显式 `allow` 权限规则（白名单拒绝判定位于规则匹配之后，allow 规则可豁免）、提供自定义 `PermissionHook`，或按类别用 `category_policies` 放宽；详见[权限策略](docs/hooks.md)。`CONFIRM` 的 ASK 范围与 ask/plan 请求模式过滤维持写操作黑名单语义，不受影响。
- `run_subtask` 加入写操作黑名单（与桌面端对齐）：`CONFIRM` 下改为 ASK，ask/plan 请求模式下禁用并从目录隐藏——均为收紧。

### 修复

- 子任务创建响应丢失后的平台对账兼容后端分页字段 `data`（Phase 17.10，对齐 Java `ee3571a` D-AK3-RECONCILE）：后端 `ClientCollaborationTaskPage` 的分页字段是 `data`（非 `items`），`worker/subtasks.py` 原只读 `items`/`tasks` 导致真实平台上创建结果未知时对账恒失败（任务已创建却报 unknown 不收养）。现 `data` 优先，`items`/`tasks` 保留为旧格式回退；无 API 变更。
- 取消终态确认改走协同 WS `task.status(status=cancelled)`（Phase 17.9，对齐 Java `0a75f3a` D-AI4-CANCEL）：后端 REST PATCH 的 status 枚举不含 cancelled（`ClientCollaborationTaskUpdate` 仅 acknowledged/running/success/failed/offline），此前 `PlatformTaskReporter.cancelled` 走 REST PATCH 在真实平台必 422 后进入 REPORT_UNKNOWN 无限重试。现非 schedule 任务的 cancelled 回报先 REST 只读快照幂等短路（已 cancelled 且 `cancel_request_id` 一致不重发），再经协同 WS 发送；`CollaborationPlugin.send_task_status` 新增可选 `status_payload` 参数，socket 缺失时抛 `TransportError`（终态确认必须可送达，不静默返回 False）；`PlatformTaskReporter.set_cancelled_status_sender` SPI 由 `DigitalWorker` 构造期默认接线，发送器未接线或 WS 不可用抛异常进入 `REPORT_UNKNOWN`，`connection.ready` 后 `flush_unknown_reports()` 补传。schedule 任务仍走 Schedule REST report（后端接受 cancelled，不变）；`CollaborationTaskClient.cancelled()` REST 方法保留但后端 422 拒绝，文档已标注。**迁移**：自定义 `TaskReporter` 不受影响；直接使用 `CollaborationTaskClient.cancelled()` 或裸 `send_task_status` 且依赖断连时返回 False 的调用方需改为捕获 `TransportError` 或改用 `PlatformTaskReporter`。真实平台取消契约闭环待使用方联调。
- attach 到网络冻结 ready 快照不再误判 DONE（对齐 Java `d6aa402` D-AI2-SNAPSHOT）：`StreamEvent` 新增 `is_run_snapshot`/`run_status`/`snapshot_checkpoint` 权威态识别；`RunContext` 记录快照可恢复态（`run_status=ready` 且 checkpoint ready、非用户暂停、无 waiting/uncertain 调用）并吸收 checkpoint id/version，`is_snapshot_resumable`/`consume_snapshot()` 控制消费；server close + 快照可恢复时会话落 `DISCONNECTED`（MANUAL 可继续 attach→resume，AUTO 直接检查点恢复），仅 `resume()`/新 start 消费快照，恢复执行自身的终态 close 才判 DONE。`run_status=running` 快照不受影响。快照兜底仅限 attach 模式流：resume 流的 `run_finished=true` close 一律权威终态（即使平台仍列出同一 ready checkpoint），修复 AUTO 恢复反复 resume 的死循环；新 run_snapshot 到达会重置已消费标志，避免后续 attach 的冻结快照被陈旧消费态误判。
- `NotificationClient` 路径纠正为 `/api/v1/client/notifications`（对齐 Java `bc4ab4d`；后端权威 `api/v1/client_notification.py` 前缀 `/client/notifications`，桌面端同源）：旧 `/api/v1/agents/client/notifications` 路径后端不存在，重启未读拉取与 REST 已读此前必然 404。**迁移**：直接调用 `agent.notifications` 的调用方无需改动；自行拼接旧路径的代码需改用新路径。
- 已取消工具调用的迟到结果与 message_id 重绑对账（对齐 Java SDK R5 跟进 + 后端 `9a77f158e6`）：① 回报分类对 400 `tool_call_cancelled` 与 `tool_call_paused` 同样直接丢弃（不入队、不重放，对齐 Electron `TERMINAL_REJECT_CODES`）；② `ToolCallRecord` 新增 `cancelled`/`suspend_accepted` 判定，对账将 cancelled 记录归入 `DISCARD_PAUSED`；③ 新增 run/call 键兜底查询（`GET /run/tool-calls/{run}/{call}`，经 `SuspendedToolCallClient`）：智能体循环取消后后端悬空锚点收尾会把在途记录的 message_id 重绑到存活消息，message 维度查不到记录时按 run/call 查，仅 success/error/client_paused/cancelled/waiting/uncertain 等确定性状态才用于对账，其余保持 UNKNOWN 不重放；`reconcile_outbox_dead_letters`、`TaiyiAgent.reconcile_dead_letters`、`AgentSession.recover_report`、`CheckpointToolResultsAdapter.reconcile_with_records` 与 Worker 重连对账均已接入兜底（可选参数，向后兼容）；④ 挂起声明死信仅在平台证明声明已受理（waiting/uncertain/终态）时关闭，绝不重放声明本身。
- 文件上传契约对齐后端（对齐 Java SDK R4 修复 `8275dca`）：`FileClient.upload` 的 `session_id` 由 multipart 表单字段改为 **query 参数**（后端 FastAPI bare str 声明，表单字段会被忽略导致 422）；上传响应解析兼容 camelCase `flowId`（后端 `UploadFileResponse` 的 Pydantic serialization alias，此前只认 `flow_id` 会误报缺失）与 snake_case `flow_id`。媒体理解插件与 Worker `upload_artifact` 复用同一客户端，一并生效。
- 协同任务状态机对齐（对齐 Java SDK R5 D-STATE 修复 `8275dca`）：平台生命周期为 `dispatched → acknowledged → running → success`，带 `expected_version` 时严格校验流转。`CollaborationTaskClient` 新增 `acknowledged()`（dispatched → acknowledged）与 `progress()`（仅 `status_payload`、不带 `status`，避免 `running → running` 409）；`PlatformTaskReporter.running(task, progress)` 带进度时改走进度回报，不带进度保持 `status=running` 流转；`TaskReporter` 协议补 `acknowledged()` 默认回退 `running`（兼容自定义 reporter）。执行器仍只回报 running——派单受理时的 WS `task.ack` 已把任务置 acknowledged，不再 REST 重复回报（409）。定时任务无 acknowledged 生命周期，沿用 running 语义。
- 协同 WS 握手补 `Authorization: Bearer` 头（对齐 Java SDK R5 修复）：生产网关对协同 WS 握手只认 Bearer 头，不识别 `__TOKEN__` query，此前仅带 query 的连接经网关时无法完成身份认证；现每次连接/重连动态取最新令牌注入 Bearer 头（`credential_headers` 显式提供的 Authorization 优先），`__TOKEN__` query 保留以兼容直连后端。直连后端（无网关）时协同 WS 身份解析只读凭证头，需通过 `credential_headers` 提供 `X-Credential-Username` 等身份头，详见[部署指南](docs/deployment.md)。

- AUTO 高危守卫补间接执行盲区（跨 SDK 对齐提案 M2，决策 D2-A，保守粒度）：`find -exec/-execdir/-ok/-okdir` 与 `find -delete` 一律拒绝；`git -c`/`--config-env` 注入可执行配置键（`alias.*`、`core.pager/editor/sshCommand/fsmonitor`、`diff.external`、`filter.*.clean/smudge/process`、`credential.helper`）拒绝，`!` 前缀 alias 定义体另按现有守卫递归复查；`eval`/`env -S` 嵌套内的间接执行同样拦截。良性用法（`find . -name '*.py'`、`git -c color.ui=always status`、`git log`）不受影响；确需被拦形式时切换 `CONFIRM` 或配置显式 allow 规则。

- Outbox 状态变更（`mark_reporting`/`mark_retry`/`mark_dead_letter`）的容量记账由全量重算改为增量更新，消除大规模积压下补传的 O(n²) 退化；语义与默认容量不变。
- 安全加固（计划 14.3 审计决策 Q13，方案 B）：`redact()` 扩展覆盖 `access_token` / `persistent_token` 键值与 JSON 形式、`Authorization: Basic` 与 URL userinfo；persistentToken 换牌失败不再把携带令牌的原始 httpx 异常挂入异常链；项目指令目录读取前解析符号链接并复查包含关系，指向目录外的链接被跳过；加密凭证与密钥文件读取时权限宽于 0600 记录告警（不拒绝）；`list_files` 改用 `lstat`，符号链接不再跟随目标元数据。

### 新增

- License 到期专门识别与预警（对齐 Java SDK `1830900`）：REST/SSE 403 的 detail 精确等于后端授权守卫常量（已到期/尚未生效两条文案）时，终态错误由通用 `ApiError(403)` 升级为 `LicenseExpiredError`（`code="license_expired"`，detail 保留原文案）；WS close 4003 兜底的 reason 含授权文案时同样升级。其他 403/4003（权限、配额、模型 key）保持 `ApiError`/`StreamClosedError`，不重试语义不变。`DigitalWorker` 启动拉取 `/config` 时若 `license.expired=true`，经 `WorkerHook.on_error("license", ...)` 发非阻塞到期预警，不阻断启动。识别仅做后端常量精确等值匹配，不做子串/模糊文案分支。
- `RedactingFormatter`（包根导出）：纯文本日志 formatter，消息与异常 traceback 统一脱敏，供保留文本 handler 的调用方显式挂载；库代码不自动安装。
- 离线性能基准 `benchmarks/`（事件吞吐、工具调度、会话并发、Outbox）与 `make bench` 入口，结果记入 `benchmarks/RESULTS.md`，只做趋势参考，不进 CI 门禁。
- 长期运行测试 `tests/unit/test_long_running.py`（`slow` marker，`make stress` 触发）：1000 次会话生命周期循环（tracemalloc 泄漏检查）、100 次 WS 断线重连（本地回环假服务）、10000 条 Outbox 容量控制与补传、模拟 30 分钟持续事件流与慢消费者背压；默认 pytest 与 CI 排除。
- 可选 OpenTelemetry 集成（`otel` extra）：`taiyiagent.otel.setup(agent=..., worker=...)` 显式启用，提供 `session.chat`、`tool.execute`、`ws.connect`、`mcp.call`、`worker.task` 五类 span 与 `chat_duration`、`tool_duration`、`ws_reconnect_count`、`outbox_depth` 四个指标；核心包不依赖 OpenTelemetry，`OtelIntegration.aclose()` 幂等解除布线且由 `agent.aclose()` 自动调用。用法与边界见[可观测性](docs/observability.md)。
- Notebook 示例 `examples/jupyter_notebook.ipynb`（ipykernel 内直接 `async for`、增量刷新、多会话并行）；快速开始新增「在同步代码中使用」（最小 `asyncio.run` 包装）与「在 Jupyter / Notebook 中使用」两节。不新增 `taiyiagent.sync` 模块。
- 文档：[版本策略](docs/versioning.md)（SemVer、0.x 例外、废弃流程）；[传输协议参考](docs/protocol.md)新增「协议版本与兼容性」一节（后端版本自查方式与已知差异入口，SDK 不做运行时版本协商）。

## [0.1.0] - 未发布

首个发布候选版本。代码、契约 fixtures 与离线测试已完成；真实平台、媒体 Flow、平台技能、Chromium/CDP、MCP 服务端、协同 Worker、第三方身份与 SSO 的验收尚未完成，见[质量验证与验收](docs/verification.md)。

### 新增

- `TaiyiAgent`：绑定单个 Flow，支持多会话并行、WS/SSE 流式对话、REST 能力、工具执行与四类 Hook。
- 会话与执行控制：`pause`、`cancel`、`interrupt`、`attach`、`resume`、`retry`、`repeat`；MANUAL 与 AUTO 两种恢复策略；Outbox 补传工具结果与 checkpoint，不重新执行工具。
- 首帧请求默认值与项目指令：模型、推理、联网搜索、知识库范围、`auto-loop`、关联会话、`client-type` 等可按会话配置；项目指令只从显式目录加载。
- 工具与插件：File、Search、Shell（命令白名单、后台进程）、媒体理解、SKILL 供应与同步、受控子任务。
- 浏览器（可选 extra）：本机 Chromium 与远端 CDP 两种模式，主机与 CIDR 网络策略。
- MCP：Streamable HTTP 与 stdio 传输，与内置工具共用权限、Hook、取消与回报链。
- `DigitalWorker`：协同连接、任务执行与回报、平台与本地审批、状态对账、恢复策略、加密持久凭证、`taiyiagent-worker` 命令行。
- 授权适配：对话 `license_expired`、协同 `license_terminal_limit` 与 REST 403 不触发重连或重跑。
- 部署与运维：Worker 健康检查端点、JSON 结构化日志、有界 drain 的停止顺序、`Dockerfile`、Compose 与 systemd 样例。
- 工程化：CI（Python 3.12/3.13 × Ubuntu/macOS）、覆盖率门禁、依赖漏洞审计、密钥扫描、CycloneDX SBOM、发布脚本、联调脚本与示例。
- 许可证：MIT。

[Unreleased]: https://github.com/snz1dp/taiyiflow-pythonsdk/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/snz1dp/taiyiflow-pythonsdk/releases/tag/v0.1.0
