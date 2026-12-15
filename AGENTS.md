# AGENTS.md — TaiyiFlow Python SDK

## 当前状态

本仓库已完成 Phase 0–12 的离线代码与自动化测试：Phase 0–10 按 Java SDK `cb9b303..1a3fcfa` 新变更复刻默认 Flow、媒体理解、SKILL 与可选浏览器能力；Phase 11（Java `1a3fcfa..9f2ebf3` AH–AL 对齐复刻）11.1–11.5 与 Phase 12（后端 license 授权硬限制适配）于 2026-11-22 完成离线实施。工程化缺口修复 Phase 13（13.1–13.5：Python 下界收尾、License、sdist 治理、联调脚本、核心示例）与 Phase 14（14.1–14.4：Worker 部署、CI/CD、安全合规基线、工程化）已于 2026-11-24 完成离线实施与本地验证，Ruff 门禁全绿、`dist/` 已按 3.12 下界重建；Phase 15（15.1–15.5：测试基础设施、文档补齐、可观测性、性能基准、长期运行测试）已于 2026-11-29 完成离线实施与本地验证（`make stress` 运行 slow 长稳测试，默认 pytest 与 CI 排除）；Phase 16（16.1–16.6：Windows 实验性标注、Notebook 示例、同步用法说明、协议版本说明、版本策略、OpenTelemetry）已于 2026-11-29 全部完成离线实施与本地验证（`otel` 为可选 extra，核心包不依赖）。14.3 审计加固已按决策 Q13（方案 B）于 2026-11-29 完成四项定向加固（脱敏扩展与换牌异常链、指令目录符号链接、凭证权限告警、`list_files` lstat）的离线实施与验证，H1/M2 跨 SDK 对齐提案已于 2026-11-29 提交 Java 仓（`377dfac`），D1/D2/D3 同日按推荐 A/A/A 定案（用户确认），Python 已先行跟随实施：`READONLY` 改只读白名单制（fail-closed，显式 allow 规则可豁免，破坏性收紧见 CHANGELOG 迁移指引）、`run_subtask` 入写黑名单、AUTO 守卫补 `find -exec/-delete` 与 `git -c` 配置注入拦截；Java 侧已于 `ee3571a` 落地，2026-12-02 逐项核对语义一致；Electron `security.js` 的 M2 守卫补盲已于同日在 Electron 仓完成离线实施与验证（find `-exec/-delete` DENY 矩阵、git `-c` 配置注入拦截、eval/env -S 嵌套递归接线修复；281 守卫用例 + 1735 回归 passed、ESLint 全绿，未提交），三端 H1/M2 对齐闭环。Phase 17（工具挂起 SUSPEND 与检查点终态对齐，17.1–17.5：挂起生产者与回报链、检查点终态三态区分含 Java fc769db 同源修复、回填/查询/投票 REST 客户端、waiting 恢复对账、Worker/文档收尾）已于 2026-11-30 完成离线实施与本地验证（931 passed、Ruff/Mypy 全绿；`ToolResult.success` 改 `bool | None` 为破坏性变更，迁移指引见 CHANGELOG；外部回填入口原按 Q16=B 仅文档说明，2026-12-01 改案 Q16=A 由 17.6 封装 `ExternalToolResultClient`），真实平台闭环已于 2026-11-30–12-01 分批验证通过（网关 JWT+结果令牌 12/12、SDK 封装通道 14/14、服务账号分支 14/14、登录态标准脚本 2/2，详见计划 7.2 #15）；Worker 冻结/收养/detach 路径（17.7）仍待联调。17.8（Java `bc4ab4d`/`d6aa402` 对齐：NotificationClient 路径纠正为 `/api/v1/client/notifications`、attach 冻结 ready 快照不误判 DONE 的 run_snapshot 恢复语义）已于 2026-12-01 完成离线实施与本地验证（981 passed、Ruff/Mypy 全绿），真实 attach→resume 冻结快照闭环待联调。17.9（Java `0a75f3a` D-AI4-CANCEL 对齐：非 schedule 任务取消终态确认改走协同 WS `task.status(status=cancelled)`——后端 REST PATCH 拒绝 cancelled 422；`send_task_status` 增 status_payload 且不可送达抛错、`PlatformTaskReporter` 增 CancelledStatusSender SPI、DigitalWorker 构造期接线，REPORT_UNKNOWN 补偿不静默丢弃）已于 2026-12-01 完成离线实施与本地验证（993 passed、Ruff/Mypy 全绿），真实取消契约闭环待联调。17.10（Java `ee3571a` 对齐跟进：D-AK3-RECONCILE 子任务对账兼容后端分页字段 `data`；H1/M2 与 scroll 序列化项核对无需改动）同日完成离线实施（994 passed、Ruff/Mypy 全绿）。17.8 补丁的 Java 同源核对定案：缺陷①（resume close 死循环）Java 不存在，缺陷②（run_snapshot 不重置 snapshotConsumed）Java 存在，D-AI2-CONSUMED 提案（`6f72f70`）已由 Java 按 D1=A 于 `1db654b` 实施最小修复，2026-12-02 核对与 Python 修复语义一致，双侧实施完成、Python 无需改动。CI 已在 GitHub Actions 实际运行：首跑/二跑失败（gitleaks 许可、docs pdoc 依赖）均已修复，最新提交 `6929c97`（2026-12-02 推送）CI 与 docs 工作流均 success（`7e3283c` 一次 CI failure 系 macOS 3.13 单作业 cancelled，非代码缺陷）；`build.yml` 尚无 tag 触发运行（0.1.0 未发布）。Phase 18（Electron 工具契约差距补齐，Q17–Q21 定案 A/B/A/B/B）18.1–18.4 已于 2026-12-02 完成离线实施与本地验证（1043 passed、Ruff/Mypy 全绿）：read_file 编码探测/按行读取/二进制识别、shell_exec 结构化 args/env/stdin/按调用 timeout（含 task_delete/task_cleanup 语义分离、gate 结构化分析接线与 guardLoaderEnv 移植）、SKILL skill_dir>slug>name 三级标识 + overwrite + 友好名 slug 推导 + upload 元数据透传、write_file mode 与 file_edit prefetched_read/retry_hint 冲突诊断；rawCommand 不引入（Q18=B）、MCP SSE 型与管理面不纳入（Q20=B）、负载节流暂缓（Q21=B），口径登记 docs/mcp.md。Phase 19（三端 2026-12-02 增量对齐，19.1–19.4）：19.1 M2 git 注入矩阵扩充已于 2026-12-02 完成离线实施与本地验证（1092 passed、Ruff/Mypy 全绿；17 固定键精确匹配 + `alias./credential./pager.` 整段 + 8 子键族 + `--config-env` fromEnv 直拒，对齐 Electron `ff1c50e2`/Java `a80fcd2`，Java 已自行跟随无需另提提案，破坏性收紧迁移指引见 CHANGELOG）；19.2 媒体 validation 收口（Java `cee51a3` D-MEDIA-VALIDATION 对齐）已于 2026-12-02 完成离线实施与本地验证（1102 passed、Ruff/Mypy 全绿；前置错误纳入 `failed_stage=validation`、`validate_files` 批量预检零上传并包根导出、`document()` 同步收口）；19.3 恢复请求 client_mcp_servers 回填已于 2026-12-02 完成离线实施与本地验证（1108 passed、Ruff/Mypy 全绿；RunContext 深拷贝快照 + attach/resume/retry/repeat/restart 回放，后端离线核实 resume 从 origin_message 恢复绑定、恢复首帧字段被忽略，属协议完整性对齐，真实行为核实项登记计划 7.2 #4）；19.4 FlowAdapter 定制钩子已于 2026-12-02 完成离线实施与本地验证（1116 passed、Ruff/Mypy 全绿；`TaiyiAgent(flow_adapter=...)` 同步回调 `Callable[[ChatRequest], ChatRequest | None]`，chat/retry/repeat/安全 restart 在 defaults 之后、身份装配之前定制，attach/resume 不经过，返回替换对象 session 重固定、非法返回抛 ConfigurationError），Phase 19 全部离线完成；Q22（resume 换模）/Q23（通知中心扩展）已于 2026-12-02 定案 B/B 不纳入（计划第 14 节）。Phase 20（Schedule 链路对齐 Java `a78c9c8`/`ce58518` 差距审查 S-1~S-13，用户定案范围 B/路由来源 A/command 模式 A）20.1–20.6 已于 2026-12-02 完成离线实施与本地验证（1161 passed、Ruff/Mypy 全绿）：创建/更新链路（metadata_payload 收敛、reasoning/model 快照、读合并写、`ScheduleRoute` 受信路由缺失拒绝、working_directory 兜底与互斥参数清理）、执行侧（metadata 消费、request_mode 路由——command 经 shell_exec 同一权限/守卫/Hook/白名单链、timeout_seconds 预算与独立 TIMEOUT 终态含 `TaskReporter.timeout()` SPI（默认回退 failure 向后兼容）、split_assistant_message 分段 summary/duration_ms/新会话标题）、断连 10 轮阶梯恢复（查询失败不计轮、延长等待、放弃不服务端 cancel）；G-1/G-2 已由 19.1 覆盖；真实联调登记计划 7.2 #16。Phase 21（后端契约跟进：`839f34b7ed` 挂起调用展示字段、`68944120f6`/`038224f83d` 主体口径）21.1–21.2 已于 2026-12-02 完成离线实施与本地验证（1162 passed、Ruff/Mypy 全绿）：`WaitingToolCall` 增 `session_title`/`requester_user_id`/`requester_name`/`requester_kind` 四个可空字段（`requester_kind` 字符串前向兼容 agentbot 改名，Java `SuspendedToolCall` 未建模、Python 先行，已合并 Phase 22 缺陷提交 Java 仓提案 `c136cf1`，Java 已于 2026-12-03 定案 D3=A 并实施；resolved 列表按 Q23=B 口径不纳入）；主体口径核查无需代码改动（client_type Literal 与后端一致、协同握手与 Java 同构由后端统一映射终端、principals() 透传兼容、todo 仅联系名单策略面），口径注记 docs/collaboration.md。Phase 22（14.1 遗留决策收口：Worker 显式暂停跨重连保持，Q24=A/Q25=A）已于 2026-12-02 完成离线实施与本地验证（1165 passed、Ruff/Mypy 全绿）：`WorkerRuntime` 增显式 `paused` 标志与只读属性、`online()` 遇暂停 no-op、新增 `resume()`（仅显式 resume 解除暂停，重连对账/恢复轮照常），Java `WorkerRuntime.online()` 与任务完成回调两处同源缺陷已合并 21.1 四字段缺口于 2026-12-02 提交 Java 仓跨 SDK 提案（`c136cf1`，D-WORKER-PAUSE / D-SUSPEND-FIELDS；Java 已于 2026-12-03 按用户定案 D1/D2/D3=A/A/A 实施——paused 标志 + online 守卫 + resume 清位 + 包内 paused() getter、SuspendedToolCall 四组件 + from() 解析，全仓 954 tests BUILD SUCCESS，两侧语义一致，双侧闭环）。Phase 23（Java 2026-12-03 WS 认证变更跟随）已于 2026-12-03 完成离线实施与本地验证：对话 WS 与协同 WS 握手移除 `__TOKEN__` query，鉴权统一 `Authorization: Bearer` 头（网关 ssoauth 与后端 `get_websocket_loginuser` 均只读 headers，query 无消费点，「直连兼容」理由不成立）；每次连接动态取最新令牌、显式 credential_headers 的 Authorization 优先、空令牌跳过，协同握手其余 query 不变，`redact()` 对 `__TOKEN__=` 的防御性脱敏保留；Electron 因浏览器 WebSocket API 无法带请求头不受影响。Phase 24–28（上游对齐 2026-12 批次：Java `17b8921`、后端 `ab0a98d2c9`、Electron `318a9897`，Q26–Q29 定案 A/A/A/A，差距清单与分项记录以 [plans/002-python-sdk-upstream-alignment.md](plans/002-python-sdk-upstream-alignment.md) 为准）：Phase 24（可靠性与现网契约修复，24.1–24.7）已于 2026-12-11 完成离线实施与本地验证（1242 passed / 49 deselected、Ruff/Mypy 全绿，已随 `0e53f3c` 提交并推送）——schedule WS 封套补 `task_id` 与 WS 优先终态回报（`TaskReporter.timeout()` 增 `duration_ms` 为破坏性变更）、补投偏移量分页（每连接 50 页上限）、remote_task 断连保持 RUNNING（300 秒等待上限）、服务端优雅停机网络冻结识别（冻结后 `run_finished:true` 不再判 DONE、`retry_after` 退避下限、关闭码 1012）、JSON 调用 2xx 非 JSON 响应体与任意调用 302 按 401 处理并触发一次换牌（2026-12-11 口径明确）、`schedule_task.cancel` 与取消补投（`cancel_all` 纳入 schedule）、派单缺 `flow_id` 时按 `request.default-flow-id` 处理（未配置即失败，`SERVER_DEFAULT` 哨兵才解析 `/config` 默认 flow，2026-12-11 更正为与 Java 一致）；真实平台行为登记计划 7.2 #17–#21 待联调，Phase 25（协同主体、通知与待办，25.1–25.8）已于 2026-12-11 完成离线实施与本地验证（1337 passed / 49 deselected、Ruff/Mypy 全绿，已随 `0e53f3c` 提交并推送）：`tyac-` 接入凭证叠加与握手类型按认证形态推导（API Key/JWT 缺省由 `text` 改为 `agentbot`，行为变更）、`auth-base-url` 换牌基址、`ChatRequest.principal_id`/`actor_principal_id` 惰性注入、todo 派发执行（子会话标识、附件、request_mode 校验、跨 flow 守卫）与来源主体两步探针转发、`WorkerHook.on_notification` 与 task_result 只读对账（去重 1000、失败冷却 60 秒）、`dispatch_todo`/`send_notice`/通知策略入口（`tyac-` 下本地拒绝）、通知类调度 `action_kind`/`notice_payload`、结果文本剥离 think（行为变更）；真实平台行为登记计划 7.2 #22–#23 待联调，差异与测试缺口见计划 002 第 9 节。Phase 26（执行面与连接诊断，26.1–26.4：连接错误摘要与就绪超时提示、握手 `device-name`、`notification.read_sync` 显式忽略、工作区扫描审计 `scan_workspace`/`fileOperations` 与 `file_operations`/`workspace_audit`，Q26=A/Q27=A）已于 2026-12-11 完成离线实施与本地验证（1404 passed / 49 deselected、Ruff/Mypy 全绿，已随 `0e53f3c` 提交并推送）：解释器与构建类命令缺省开启扫描为行为变更，后台目录声明一次性展开、声明条目空值丢弃两点经核对与 Electron 一致，Java 已于 2026-12-12 按用户指示对齐（记录见 002 第 9 节）；真实平台行为登记计划 7.2 #25 待联调。Phase 27（介入事项，27.1–27.3：`request_user_action` 显式开启并按平台 `feature_flags.support_suspend` 门控降级、归入需确认的写操作类；浏览器登录页探测在 `navigate`/`tabs_create`/`click` 命中时把结果变为「JSON + 提示」文本，`BrowserSettings` 增 `login_gate_detection`/`login_path_patterns`/`sso_login_url`；不封装 attention REST 面）与 Phase 28 收尾已于 2026-12-11 完成离线实施与本地验证（1456 passed / 49 deselected、Ruff/Mypy 全绿，已随 `0e53f3c` 提交并推送）；真实平台行为登记计划 7.2 #24 待联调。Phase 24–28 全部离线完成，#17–#25 待使用方联调。收尾补齐已于 2026-12-12 完成离线实施与本地验证（1467 passed / 49 deselected、Ruff/Mypy 全绿，已随 `0e53f3c` 提交并推送）：会话关闭停止该会话的后台进程、`FilePlugin` 原子写临时文件改为 `.taiyiflow-*.tmp`、Phase 26/27 测试缺口补齐；同日核对 Java 基线后的 `858315a`/`7f9d11b`，发现 worker 的 resume 通知早于冻结源流关闭时回 `already_running` 的缺陷（D-AT-RESUME-RACE）在 Python 同样存在；Q30/Q31 已于 2026-12-12 定案 A/A 并完成离线实施与本地验证（1475 passed / 49 deselected、Ruff/Mypy 全绿，已随 `0e53f3c` 提交并推送）：worker 把 resume 延迟到会话落定（120 秒上限，超时不回执由平台重投，运行已结束回 `ignored_stale`），core 侧 ready 的 `tool_suspend` 检查点复位挂起标志、close 落 DONE（行为变更，ready 检查点后不再落 SUSPENDED）；真实平台行为登记计划 7.2 #26 待联调。Java 跟进批次（Java `61aa9e6`/`f85c875`/`8ec6e70`，后端 `a203a4222e`/`8006605956`）已于 2026-12-12 完成离线实施与本地验证并提交为 `25788b5`（未推送；1490 passed / 49 deselected、Ruff/Mypy 全绿）：REST 登录重定向改按 `Location` 是否命中登录路径片段判定（301/302/303/307/308，内置 `/login`）并新增 `login-path-patterns` 配置、2xx 标量 JSON 视为登录页、`get_bytes` 补齐重定向判定；通知补投带 `unread_only` 并沿 `next_cursor` 续取（单次最多 20 页）；恢复通知回执与 cancelled 终态确认改 REST 优先、WS 兜底，经 Worker 可换牌的 REST 客户端调用；真实平台行为登记计划 7.2 #27–#29 待联调，记录见计划 002 第 9 节。文件搜索与递归 grep 的默认排除目录（对齐 Java 与 Electron 2026-12-12 的工作区改动，Q32=A）已于 2026-12-12 完成离线实施与本地验证（1508 passed / 49 deselected、Ruff/Mypy 全绿，已提交为 `52162be` 并推送至 `origin` 与 `github`）：递归 `grep` 自动追加 `--exclude-dir`（调用方自带排除时不追加）、`search_files` 增 `includeExcludedDirs`、`includePatterns`/`excludePatterns` 改 ripgrep `-g` 语义、简易 `search`/`grep` 跳过默认排除目录、清单补 `*.egg-info`；前三项含行为变更，迁移指引见 CHANGELOG，记录见计划 002 第 5、9 节。重连通知补投只拉未回执（后端 `522a57cf6d` 新增 `unacked_only`，Java 同日跟进为 `8ab0c75`）已于 2026-12-12 完成离线实施并提交为 `1bb3115`（未推送）：`fetch_recent_notifications` 请求固定带 `unacked_only: true`，并保留 `unread_only: true` 兼容不支持该字段的后端（行为变更，说明见 CHANGELOG）；数字员工处理通知后只回执、不标记已读，此前已处理的通知会在每次重连时被重复补投，积压超过 20 页时最新的通知取不到。本次只跑了 `test_collaboration.py` 与 `test_worker_runtime.py`（57 passed），全量测试、Ruff/Mypy 与真实平台验收未执行；Electron 收到通知即回执、按已读过虑即为正确口径，无需跟进。排队补投任务修复（2026-12-15，真实平台闭环）：离线期间 `queue_until_online` 排队的协同任务上线后永不执行，根因是 `TaskExecutor.reconcile()` 把 `tasks.recent` 回放的 `pending` 快照占入执行注册表，导致随后的 `task.dispatch` 被 `prepare()` 判为重复而丢弃；现 `reconcile()` 不再为 `pending` 占位（`dispatched`/`acknowledged`/`running` 语义不变），真实平台已验证 派单→重连→`running`/`execute`/`success` 闭环，全量 1617 passed、Ruff/Mypy 全绿，联调登记 001 的 7.2 #31，记录见 002 第 9 节 Phase 29。Java 侧 `reconcile` 有同一映射，且经代码核实**没有兜底**（`DigitalWorker.dispatch()` 在 `reservation.accepted()` 为 false 时直接 `return false`），Java 同样受影响；已于同日按同一方案在 Java 仓修复（`TaskExecutor.reconcile` 对 `pending` 直接返回），补 `TaskExecutorTest.pendingSnapshotDoesNotBlockBackfillDispatch`，worker 模块 282 tests、全仓 839 tests BUILD SUCCESS，`docs/digital-worker.md` 对账表同步。健康探针鉴权修正（2026-12-14，行为变更）：真实平台联调（FINDINGS V.2）证实网关对 `/health` 与 `/api/health_check` 匿名访问返回 302/401，`PlatformProbeClient` 两探针由 `get_anonymous` 改为鉴权 `get`（401 触发一次换牌重试），`get_anonymous` 保留为通用匿名能力；Java/Node 仓同日同改，三端测试全绿（Python 1609 passed、Java 839 tests、Node 1684 passed）。Worker 部署配置环境变量化（2026-12-15）：`deploy/worker.yml` 全面占位符化（`${ENV:默认值}`），同一份配置文件可跨环境复用，零环境变量时默认值生效可直接加载；配套修复 `_boolean_value`/`_optional_boolean` 不接受字符串布尔值的缺陷（新增 `_coerce_bool`，对齐 Java SDK Jackson 字符串到布尔的强制转换行为），修复 `test_quotas_probes.py` 联调测试从 Dashserv 专用变量改为通用服务通道 JWT 变量；新增 `BUILD.yaml` 容器构建描述文件与 `Dockerfile` 配合；全量测试 1617 passed / 49 deselected、Ruff/Mypy 全绿，未提交。详见计划 Phase 13–28 各小节。目标部署平台、真实平台、媒体 Flow、平台技能、Chromium/CDP、MCP 服务端、协同 Worker、第三方身份与 SSO 行为仍待使用方验收。实施以 [plans/001-python-sdk-implementation.md](plans/001-python-sdk-implementation.md) 为唯一权威总计划，应随实际进度更新计划状态，不得仅修改 README 宣称功能已完成或通过真实验收。

## 项目定位

面向 Python 后台、CLI 与服务的 TaiyiFlow SDK：

- `TaiyiAgent` 主动驱动平台智能体，支持多会话并行、WS/SSE 流式对话、REST 能力、工具执行和 Hook。
- `DigitalWorker` 作为常驻数字员工，支持协同任务、身份与认证、审批、状态回报、恢复对账和受控子任务。
- 平台负责 LLM 编排；SDK 不实现前端 UI、语音 dialogue 链路或另一套 Agent 大脑。

参考 `../taiyiflow-javasdk` 的功能与行为，但不要逐行翻译 Java。Python 公开 API 使用 `snake_case`、类型标注、`asyncio`、异步迭代器与异步上下文管理器；线上 JSON 字段和协议字符串保持原样。

## 权威来源与参考顺序

1. **协议事实以 `../taiyiflow-dev` 后端代码为准**，包括路由、schema、事件、关闭码、执行控制与协同封套。
2. **功能与可靠性语义参考 `../taiyiflow-javasdk`**；Phase 11 当前对齐目标为提交 `9f2ebf35a6c1ac822d06975ffe917701ae1eb71b`（AH–AL），Phase 10 基线为 `1a3fcfa5423649fe22e1f1210ddd321a5f3914ba`，此前基线为 `cb9b303a6fadaa4d8869d773931b5242831c37f8`。Java 权威计划位于其 `.github/prompts/plan-taiyiflowJavaSdk-capability-alignment.prompt.md`，差距审查位于 `review-taiyiflowJavaSdk-capability-gap.prompt.md`。
3. 桌面端执行控制与工具运行时可参考 `../taiyiflow-electron`，但不能越过后端协议。
4. 文档或注释与代码冲突时，先核查并记录差异，不得选择更方便实现的一种静默通过。

修改协议模型、事件常量或端点时，必须同步更新契约 fixtures、对照测试和相关文档。

## 目标技术栈

- Python 3.12+（2026-11-22 起与任务服务两仓下界统一）；分发名 `taiyiflow-sdk`，导入名 `taiyiagent`。
- PEP 517/518 + `pyproject.toml` + `src/taiyiagent` 布局。
- `asyncio`；HTTP/SSE 使用 `httpx`；WS 使用 `websockets`；模型使用 Pydantic v2。
- Pytest、pytest-asyncio、respx、本地假 WS/SSE 服务；Ruff、Mypy、Coverage、build。
- Worker 的 YAML 与加密凭证依赖放可选 extra，核心依赖保持最小。

## 常用命令

以下命令是工程标准入口：

```bash
python -m pip install -e '.[dev]'
pytest
pytest -m 'not integration and not slow'
pytest -m integration             # 仅在真实环境变量与后端就绪后使用
ruff check .
ruff format --check .
mypy src
python -m build
```

新增或修改代码时，至少运行受影响测试及静态检查；发布前运行完整质量门禁并在干净虚拟环境安装构建产物。真实后端与第三方系统联调由使用方执行，不擅自启动、部署或修改外部服务。

## 目标模块边界

```text
src/taiyiagent/
├── agent.py                 # TaiyiAgent 门面、配置与资源所有权
├── session.py               # AgentSession、状态机、执行控制
├── hooks.py                 # 四类 Hook
├── models.py                # 协议模型与 wire alias
├── errors.py                # 公共异常层级
├── transport/               # REST、WS、SSE、协议解析
├── tools/                   # 插件管理、工具调度、运行时、进程管理
├── plugins/                 # File、Search、Shell、媒体与高价值工具
├── skills/                  # SKILL 来源、供应、管理与同步
├── browser/                 # 可选 Chromium 运行时与网络策略
├── mcp/                     # Streamable HTTP 与 stdio MCP
├── collaboration/           # 可选协同连接与定时任务
└── worker/                  # 数字员工、任务、认证、凭证、配置与 CLI
```

模块可按实现规模合并，但传输、会话状态、工具副作用和 Worker 对账不得耦合成难以独立测试的单体。稳定公共 API 从包根显式导出，内部模块不承诺兼容。

## 核心设计约束

### 异步与资源管理

1. 首期只提供 asyncio 原生 API，不用隐式创建事件循环的方式维护同步镜像。
2. `session.chat()` 返回单一异步事件流；Hook 是观察者，不创建竞争消费通道。
3. 一个 Agent 绑定一个 flow；每个会话有独立连接、队列、RunContext、审批和取消状态。
4. 事件队列必须有界并实施背压；慢消费者、Hook 异常和关闭不得导致无界缓冲。
5. 所有任务、连接和子进程必须有明确所有者；取消和 `aclose()` 幂等清理，不留后台孤儿任务。
6. 不在库代码中配置全局 logging；使用命名 logger，调用方控制输出。

### 协议与模型

1. Python 属性用 `snake_case`，序列化使用线上 alias 并排除 `None`；出站字段拼写应被校验，入站模型保留合理前向兼容性。
2. WS 首帧在连接后 10 秒内发送；首帧之后服务端不再读取对话 WS。
3. 工具结果只走 `POST /api/v1/agents/client/call/result`，不得增加 WS 回传旁路。
4. 消息文本只从文本型 `data.chunk` 提取；11 类事件字符串必须与后端一致。
5. AUTO 协议读取 `/api/v1/config`；显式配置优先，SSE 回退不得导致执行被意外重复启动。
6. REST 保留状态码和结构化错误 detail/code，不依赖本地化错误文本分支。

### Hook 与工具安全

1. 工具链顺序固定为 `Permission -> before -> takeover 或插件 -> after -> REST 回报`。
2. `takeover` 只有返回非 `None` 才接管；`READONLY` 只放行只读白名单内工具（名单外 fail-closed，显式 allow 规则可豁免），`CONFIRM` 写操作转 ASK。
3. ASK 必须等待显式裁决；拒绝或超时形成失败结果并回报；未知/重复回执返回 `False`。
4. File/Search 必须限制在 workspace 内并测试路径穿越与符号链接逃逸。
5. Shell 不使用 `shell=True`，命令白名单默认收敛；工作目录不是操作系统沙盒。
6. stdio MCP 不经过 shell，命令与显式 env 默认全拒绝，cwd 限定 workspace，敏感 env 不持久化、不写日志。
7. 后台进程句柄是 SDK 私有句柄，不是 taskId/PID；停止操作只针对当前注册表内匹配进程树。
8. HTTP MCP、stdio MCP、内置工具和自定义工具必须经过同一权限、Hook、并发、取消与回报链。

### 执行控制与恢复

1. `pause`/`cancel` 调用服务端；`interrupt` 只取消本地资源。
2. `attach` 和 `resume` 不主动创建新执行；`retry` 和 `repeat` 才明确创建新 run。
3. 默认 MANUAL 恢复；AUTO 按 attach → checkpoint resume → 明确执行丢失后的安全 start。
4. 平台不可达、状态未知或存在不确定工具副作用时禁止自动 start，禁止以重跑任务修复结果回报失败。
5. Outbox 只保存有界瞬态结果/checkpoint 记录；补传不得重新执行工具，容量与重试必须受限，损坏记录隔离并告警。

### Worker、身份与凭证

1. 协同 WS 默认关闭，仅显式启用后建立被动连接。
2. 第三方身份 SPI 负责 workerId、角色、能力与认证主体的登记和绑定；SDK 不自动绕过身份治理。
3. 自定义 task handler 优先；默认任务路由到 flow 会话，同 flow + session 串行。
4. 任务必须先成功回报 running 才执行；只有平台明确 pending 且未取消的重连任务可自动执行。
5. 平台审批是默认通道；本地回调必须完成平台审计，缺少必要适配器时写工具失败关闭。
6. 记忆、任务、结果、产物和检查点以平台为权威；workspace 不保存权威业务结果或长期任务历史。
7. API Key、JWT、accessToken、persistentToken 不写入普通 workspace/state；持久令牌只放独立加密凭证存储。
8. URL query 的 `__TOKEN__`、Authorization、credential headers 和敏感 env 必须在日志、异常与诊断输出中脱敏。
9. 同一 workerId 仅单实例；不新增主备、选举或 fencing 抽象。

## 编码与测试约定

- 公开函数、方法和模型完整类型标注；避免无约束 `Any` 扩散到公共 API。
- 不使用 `except Exception: pass` 隐藏协议、取消或状态错误；`asyncio.CancelledError` 必须按取消语义传播。
- 仅在系统边界做校验，内部信任已建立的不变量；不重写网络库或 async 运行时已有能力。
- 测试默认不访问真实网络、不执行任意本机命令、不写用户目录；文件系统使用临时目录。
- 集成测试统一 marker 并默认跳过，通过 `TAIYIFLOW_BASE_URL`、`TAIYIFLOW_API_KEY`、`TAIYIFLOW_FLOW_ID` 等显式启用，不提交真实凭证。
- 对 Java 测试按行为移植，不要求类名一一对应；协议、Hook、恢复、安全和 Worker 关键用例必须能追溯到对照场景。
- 不用 mock 测试通过替代真实平台联调；未联调功能在计划中标记“待联调”。
- 示例只从环境变量读取配置，不硬编码密钥，不打印令牌。

## 文档与变更约束

- 小范围修复直接修改对应模块和测试，不顺带重构无关代码。
- 新需求若改变范围、API 或可靠性语义，先更新权威计划再实施。
- README 只描述已经实现或明确标为目标的能力；示例签名必须与实际 API 一致。
- 每阶段完成需同时满足代码、自动化测试、文档和必要联调条件；不能只按文件数量判断完成。
- 未经用户明确要求，不创建 Git 提交、不推送、不发布包、不部署 Worker。

## 计划入口

- [plans/001-python-sdk-implementation.md](plans/001-python-sdk-implementation.md)：范围、公共 API、协议清单、Phase 0–23、里程碑、联调记录表、验收标准与决策点（第 10–15 节）。
