# TaiyiFlow Python SDK 上游对齐实施计划（2026-12 批次）

- 状态：Q26–Q29 已定案 A/A/A/A（2026-12-11）；**Phase 24–28 已全部离线完成**，收尾补齐见第 9 节（2026-12-12）；Q30、Q31 已定案 A/A 并完成离线实施（2026-12-12）。实施记录见第 9 节。
- 范围：复刻上游 Java SDK 自 2026-12-03（Python Phase 23 基线）至 `17b8921` 的对齐成果，并以 `taiyiflow-dev` 后端代码为协议权威复核。
- 本文是本批次唯一的权威实施计划。定案后在 [001-python-sdk-implementation.md](001-python-sdk-implementation.md) 登记 Phase 24–28 的条目与指针，不在此复制 001 的内容。

## 1. 基线

| 仓库 | 基线提交 | 说明 |
| --- | --- | --- |
| Python SDK | `e0ac994` | 1170 passed，Ruff/Mypy 全绿；已对齐至 Java 2026-12-03 的 WS 认证变更 |
| Java SDK | `17b8921`（2026-12-11） | 1253 tests，本批次的复刻来源 |
| 后端 | `ab0a98d2c9` | 协议事实来源；`tasks.recent`/`schedule_runs.recent` 已改为偏移量分页，`task.*` 事件强校验 `task_id` |
| Electron | `318a9897` | 执行控制与工具运行时语义仲裁 |

本批次对应的 Java 提交：

| 提交 | 内容 | Python 现状 |
| --- | --- | --- |
| `29610d3` `f020c14` | GS 优雅停机冻结与恢复 | 未实现 |
| `17b8921` | AT 介入事项（A/B/D） | 未实现 |
| `fd540d3` | 断连期间任务假失败修复 | 未实现 |
| `cc68d7e` | payload 缺 flow_id 时回填默认 flow | 未实现 |
| `69da991` | PN-A 通知回调与 task_result 对账 | 未实现 |
| `8e82627` | PN-B 接入凭证与主体身份 | 未实现 |
| `489858d` `d3dfe39` | PN-C todo 路由、PN-D principals 客户端 | 未实现 |
| `277fab7` | PN-D 收尾与 S-14 通知类调度 | 未实现 |
| `fb55948` | D-RESULT-THINK 结果剥离 think | 仅 schedule summary 剥离 |
| `b747ee3` | D-AUTH-BASE 换牌独立基址 | 未实现 |
| `94f90f6` | S-7 schedule 终态 WS 优先回报 | 仅 REST |
| `a4b27f3` | 回报携带 `duration_ms` | 未实现 |
| `9e3381b` `aac7364` | SC 定时任务取消与补投 | 未实现 |
| `d50854c` | todo 子会话标识 `child_session_id`/`child_run_id` | 已解析未使用 |
| `1a3261b` | todo 附件 `files` 透传 | 未实现 |
| `b24ef76` `27ae3d6` | XD 执行面与 N 系列握手/诊断 | 未实现 |

## 2. 结论摘要

1. **先修缺陷，再补能力。** 当前后端下有 6 处会直接出错的行为（见 3.1），其中 GS 关闭被判成功、断连被判失败两项会把错误终态回报到平台，影响面最大。
2. **PN 整段缺失是本批次主体。** Python 的协同 Worker 目前没有接入凭证、todo 任务、通知回调与 principals 客户端，工作量约占一半以上。
3. **两项需要用户复议既有定案**：扫描补报（001 曾登记为刻意偏差，见 Q26）与 `notification.read_sync`（Q23=B，见 Q27）。

## 3. 缺口清单

编号规则：`D` 为现网缺陷，`G` 为能力缺口。证据路径相对 `src/taiyiagent/`。

### 3.1 现网缺陷（当前后端下行为错误）

| 编号 | 现象 | 证据 | 影响 |
| --- | --- | --- | --- |
| D1 | 协同 WS 的 schedule ack/终态封套缺 `task_id`，后端 `validate_client_event` 对 `task.*` 事件要求必填 | `collaboration/client.py:362-374`（封套仅 `schedule_id/run_record_id/task_type`），`:631`（派发 ack） | schedule 派发确认与 WS 回报被后端以 INVALID_ENVELOPE 拒绝；终态目前靠 REST 兜底 |
| D2 | 重连补投仍按 `next_cursor` 续拉，当前后端不返回该字段 | `collaboration/client.py:586`、`:646-648` | 未完成通知超过 20 条时只拉到第一页，其余任务不补投 |
| D3 | 任务执行中会话进入 DISCONNECTED 即抛失败 | `worker/session_tasks.py:750-751` → `worker/tasks.py:301-304` | 断连或服务端优雅停机期间，任务被误报 failed，重连后不会继续 |
| D4 | 服务端主动关闭且带 `run_finished:true` 时直接判 DONE，未识别先到的冻结事件 | `session.py:816-858` | GS 冻结被当成执行成功，截断的输出作为成功结果回报 |
| D5 | REST 2xx 但返回登录页 HTML 时抛通用 `TransportError`（换牌路径已包装为 `AuthenticationError`，但文案只报 `JSONDecodeError` 类型名，不指向凭证失效） | `transport/rest.py:161-168`；换牌 `worker/auth.py:246-249` | 不触发凭证失效重试，调用方拿到的是解析错误而非认证错误 |
| D6 | 无 `schedule_task.cancel` 入站分支，`cancel_all` 显式跳过 schedule | `collaboration/client.py:505-552`、`worker/tasks.py:362-407`、`:437` | 平台取消正在执行的定时任务不生效 |

### 3.2 能力缺口

| 编号 | 内容 | Python 现状证据 |
| --- | --- | --- |
| G1 | S-7 schedule 终态 WS 优先回报（running→`task.status`、success→`task.result`、failed→`task.error`、timeout/cancelled→`task.status`，失败进待补传） | `worker/tasks.py:820-825` 仅 REST |
| G2 | SC 取消：`cancel_request_id` 幂等、未命中暂存待派发回放、`schedule_runs.fetch_recent`/`recent` 补投与去重 | `client.py` 无对应分支 |
| G3 | GS：`agent_loop_network_freeze_requested` 识别、`pause_reason=network` 检查点判定、`retry_after` 作为退避下限、关闭码 1012 | `session.py:950-955` 固定退避，无冻结标记 |
| G4 | 断连等待恢复（Java `fd540d3`） | 同 D3 |
| G5 | payload 缺 `flow_id` 按 `request.default-flow-id` 处理：未配置快速失败，显式 flow 回填，`SERVER_DEFAULT` 哨兵解析 `/config default_flow_id` | `worker/session_tasks.py:345-346` 直接抛 `ConfigurationError` |
| G6 | PN-A：`WorkerHook.on_notification`、task_result 只读对账、就绪后补拉最近 50 条通知 | `worker/worker.py:448-455` 未装配，`:675-714` 不补拉 |
| G7 | PN-B：`tyac-` 接入凭证叠加（独立头 `X-Taiyi-Principal-Credential`）、握手 `client-type` 按认证形态取值、就绪回包 `principal_id`、chat 惰性注入 `principal_id`、kicked「凭证」语义 | `collaboration/client.py:404` 硬编码 `text`；`models.py:245-340` 无 `principal_id`/`actor_principal_id` |
| G8 | PN-C：能力串补 `task.todo.v1`/`coordination.v1`、todo 任务路由、`request_mode` 透传与快速失败、跨 flow 守卫、来源主体解析与 actor 转发 | `client.py:24-26`；`worker/worker.py:408` 无 todo |
| G9 | PN-D/D2：`PrincipalClient`（创建待办、通知策略读写、创建知会）与 Worker 入口，`tyac-` 下本地拒绝 | 仅有 `transport/capabilities.py:874-875` 的只读透传 |
| G10 | S-14：调度 `action_kind`（`agent_prompt`/`notice`/`voice_broadcast`）与 `notice_payload` 归一化、路由 `principal_id` | `plugins/runtime.py:22-40`、`:68-107`、`:286-290` |
| G11 | D-AUTH-BASE：换牌使用独立基址 `auth-base-url` | `worker/auth.py:171-195` 固定用业务基址 |
| G12 | D-RESULT-THINK：终态文本、adopted 文本、schedule 输出剥离 think，支持多段与未闭合块 | `worker/session_tasks.py:148-150` 仅用于 summary；`:196-197`、`:864` 原样输出 |
| G13 | todo 使用 `child_session_id`/`child_run_id` 作为会话与运行标识 | `worker/session_tasks.py:344-359`、`:902-903` 仅 dialogue_subtask 使用 |
| G14 | todo 附件 `files` 透传到 `ChatRequest.input_files` | `TaskDispatch` 无 `files` 字段 |
| G15 | XD-B2、OBS-XD-2、N-3：登录页防御后的 401 语义（见 D5）、连接错误摘要与就绪超时提示、握手 `device-name` | `collaboration/client.py:399-408`；`worker/worker.py:457-458` |
| G16 | AT-A：`request_user_action` 内置挂起工具，受 `/config feature_flags.support_suspend` 门控，Worker 默认关闭 | `transport/config.py` 无 `feature_flags`；挂起 payload 入口 `models.py:409`、`:470-483` 已具备 |
| G17 | AT-B：浏览器登录页探测并对 `navigate`/`tabs_create`/`click` 追加提示 | `browser/runtime.py:358/366/417`；`browser/settings.py:19-31` 无配置 |
| G18 | AT-D：冻结后恢复两次再遇 error 帧、冻结后 license 错误两组会话级对照测试 | 无对应用例 |
| G19 | XD-A：工作区扫描审计（`scan_workspace`、`fileOperations`、目录声明展开） | `plugins/shell.py:308-321` schema 无相关参数；见 Q26 |

## 4. 分阶段实施

每个阶段的完成条件相同：代码与测试完成、`pytest`/`ruff check`/`ruff format --check`/`mypy src` 全绿、文档与 CHANGELOG 同步。涉及协议模型或事件常量的改动必须同步契约 fixtures 与对照测试。真实平台行为一律登记 7.2 表标「待联调」，不以单测替代。

### Phase 24 可靠性与现网契约修复（D1–D6、G1–G5）

按下列顺序实施，每项独立可验证。

- **24.1 schedule WS 封套与回报通道（D1、G1）**
  - `collaboration/client.py` 的 schedule 封套补 `task_id=run_record_id`，新增可选 `duration_ms`（正整数）与 `cancel_request_id`。
  - `worker/tasks.py` 的 `_report_schedule` 改为：接线了 WS 回报发送方时只走 WS；未接线时回退现有 REST `ScheduleClient.report`；WS 发送失败进入现有 REPORT_UNKNOWN 补偿队列，待就绪后补传。`TaskReporter.timeout()` 增加时长参数，默认实现保持回退 failure。
  - 对照测试：五种终态的封套内容；WS 失败后不落 REST、不重执行；`duration_ms` 非正时不发送。
- **24.2 补投分页（D2）**
  - `tasks.fetch_recent` 改为 `{limit, offset}`；返回带 `total` 时按 `offset+size<total` 续拉，不带时按 `size==limit` 续拉，空页停止；续拉轮数设上限。
  - 对照测试：三页全量、`total` 缺失、空页、达到上限停止。
- **24.3 断连保持运行（D3、G4）**
  - remote_task 执行中会话进入 DISCONNECTED 时等待会话恢复后继续读流，任务保持 RUNNING。等待受任务超时与 Worker 恢复轮上限约束，两者任一到期才判失败。
  - 对照测试：断连后恢复继续并成功；超时后失败；恢复放弃后失败。
- **24.4 GS 冻结识别（D4、G3、G18）**
  - `models.py` 增加事件谓词：网络冻结请求、可恢复检查点（`pause_reason=network` 且不需用户恢复）、`retry_after` 秒数；`transport` 增加关闭码 1012 常量与说明。
  - `session.py` 关闭处理增加分支：收到过冻结请求时，无论是否带 `run_finished:true` 都落 DISCONNECTED 并走恢复；标记在下一次新执行开始时清除。恢复退避以 `retry_after` 为下限。
  - 对照测试：移植 Java AT-D 两组用例，并补「冻结 + `run_finished:true`」「无冻结 + `run_finished:true` 判成功」两例；所有新谓词对旧协议载荷不触发。
  - 核对项：Python Worker 的 `_resume_agent_loop`（`worker/worker.py:614`）在恢复通知重投时是否会撞本地会话注册表（Java 的 D-GS-RESUME-REG）。实施时先写重投用例，复现到再修。
- **24.5 登录页防御（D5）**
  - `transport/rest.py`：JSON 调用收到 2xx 但响应体不是 JSON、或任意调用收到 302 时抛带 401 语义的认证错误，文案与 Java 一致（2026-12-11 用户明确口径：两者都算不正常，首版仅识别 `text/html`）；换牌路径不再外泄 `JSONDecodeError`。
  - 对照测试：网关返回登录页触发换牌重试、换牌成功后请求成功、重试后仍为登录页时给出认证错误。
- **24.6 定时任务取消与补投（D6、G2）**
  - `client.py` 新增 `schedule_task.cancel`、`schedule_runs.fetch_recent`/`recent` 分支，`models.py` 新增取消模型。
  - `worker/tasks.py` 新增 `schedule_cancel`：key 为 `schedule:{run_record_id}`；未命中时暂存，待派发回放；同一 `cancel_request_id` 幂等；已终态返回 `False`。`cancel_all` 纳入 schedule。
  - 就绪后与任务补投并列触发 `schedule_runs.fetch_recent`，条目去重有界（1000）。
  - 对照测试：取消进行中的 schedule、派发前到达、重复取消、补投多页。
- **24.7 默认 flow 回填（G5）**
  - `WorkerToolsConfig` 同级新增 `request.default-flow-id`；payload 缺 `flow_id` 时按该配置处理，与 Java `AgentSessionTaskHandler.defaultFlowId` 一致：未配置抛 `ConfigurationError`，显式 flow 直接回填，哨兵 `SERVER_DEFAULT` 解析 `/config default_flow_id`。
  - 实施注记：首版未配置时自动回退 `/config`，与 Java 不一致（2026-12-11 用户定案「改成与 Java 一致」后更正）；Java 有可选哨兵 `USE_SERVER_DEFAULT_FLOW`，缺失即失败。差异仅剩解析时机：Java 在 `start()` 解析，Python 按需解析。

### Phase 25 协同主体、通知与待办（G6–G14）——✅ 2026-12-11 离线完成

- **25.1 换牌基址（G11）**：新增顶层配置 `auth-base-url`，为空时沿用业务基址。
- **25.2 PN-B 接入凭证与主体身份（G7）**
  - `worker/auth.py` 新增接入凭证叠加实现：校验 `tyac-` 前缀，仅通过 `X-Taiyi-Principal-Credential` 头发送，不进入 URL、日志与异常。
  - 配置新增 `auth.principal-credential-secret`（只存 secret）、`identity.principal-id`、`collaboration-client-type`（实施时由 `request.client-type` 改名：`request.client-type` 已被对话请求的 `client_type` 占用，见第 9 节）。
  - 握手 `client-type` 缺省规则：接入凭证→`assistant`；API Key 或 JWT→`agentbot`；持久令牌→`text`。持久令牌自报 `assistant`/`agentbot` 在连接前报错。
  - 就绪回包的 `principal_id` 保存在连接对象上；`ChatRequest` 增加可空 `principal_id`/`actor_principal_id`（协议字段，同步契约 fixtures）；缺省时按认证形态惰性注入，显式值优先。
  - kicked 原因含「凭证」时按凭证错误处理并转离线。
- **25.3 todo 任务路由（G8、G13、G14）**
  - 能力串补 `task.todo.v1`、`coordination.v1`。
  - `TaskDispatch` 新增 `target_principal_id`、`source_principal_type`、`source_principal_id`、`files`。
  - todo 走默认 flow 会话：`request_mode` 缺省沿用默认值，非 `ask`/`plan`/`agent` 快速失败；`child_session_id`/`child_run_id` 存在时作为会话与运行标识；`files` 原样透传 `input_files`，不下载、不做本地校验（后端 `ClientTodoCreate.files` 仅去空项）。
  - 跨 flow 守卫：目标 flow 与绑定 flow 不一致时拒绝执行。
- **25.4 来源主体转发（G8，见 Q29）**：来源类型为 `agent` 且标识非空、不等于自身时，经两步只读探针确认同主体后注入 `actor_principal_id`；`user` 形态不转发；探针异常按不转发处理，不阻塞任务。
- **25.5 PN-A 通知回调与对账（G6）**
  - `WorkerHook` 新增 `on_notification`；`DigitalWorker` 装配现有 `on_notification`。
  - 新增 task_result 对账：按 `task_id:状态` 去重（有界）；本地有执行记录时只读查询任务记录，不一致只告警并回调错误；本地命中已派发待办时仅更新缓存；其余按调试日志处理。查询失败按任务冷却 60 秒。
  - 就绪后补拉最近 50 条通知。
- **25.6 PN-D/D2 principals 客户端与 Worker 入口（G9）**
  - `transport/capabilities.py` 新增：创建待办（含 `files`）、读取与更新通知策略、创建知会。参数取值范围与后端一致，缺省项不发送。
  - `DigitalWorker` 新增 `dispatch_todo`（返回的待办 id 进入有界注册表）、`send_notice`、`dispatched_todo_status`。
  - `tyac-` 凭证下上述调用在本地拒绝，不发 HTTP。
- **25.7 S-14 通知类调度（G10）**：`ScheduleTools` 增 `action_kind` 与 `notice_payload` 归一化（白名单键，`text` 必填，`ttl_seconds` 范围校验），`ScheduleRoute` 增 `principal_id`，更新时切回 `agent_prompt` 清空并回填已存提示词。
- **25.8 结果剥离 think（G12）**：`_strip_think` 支持多段与未闭合块（未闭合块之后全部丢弃），应用于终态文本、adopted 文本与 schedule 输出。标签以 Python 现有 `<think>` 为准，实施时核对后端实际输出是否还有其他标签。

### Phase 26 执行面与连接诊断（G15、G19）

- **26.1 OBS-XD-2**：记录最近一次连接错误，摘要只含异常类名与 HTTP 状态码；就绪超时的异常信息附上摘要与检查凭证的提示。
- **26.2 N-3**：握手 query 增 `device-name`（主机名截断到 64，配置键 `identity.device-name`）。
- **26.3 N-4（见 Q27）**：若定案跟随，`notification.read_sync` 改为显式分支，首次 INFO、之后 DEBUG 去重日志，仍不暴露回调。
- **26.4 XD-A（见 Q26）**：按定案范围实施工作区扫描审计。

### Phase 27 介入事项（G16、G17）

- **27.1 AT-A `request_user_action`**
  - `ServiceConfig` 增加 `feature_flags`（保留现有 `features`）与 `xeai_sso_login_url`。
  - 新增内置工具，schema 为 `title`（必填，不超过 40 字）、`reason`（必填）、`url`（可选，须为 http/https）、`timeout_seconds`（默认 1800，范围 1–86400）。返回挂起 payload：`attention.kind=login`、附 `url`，任务执行时带 `correlation_id`，不生成 result_token。
  - 服务端未开启挂起时返回降级提示，文案与 Java 一致。归入写操作类权限（CONFIRM 下转 ASK）。Worker 配置新增 `tools.request-user-action.enabled`，默认 `false`。
- **27.2 AT-B 浏览器登录页探测**
  - `browser/settings.py` 新增 `login-gate-detection`（默认开）、`login-path-patterns`、`sso-login-url`。
  - 判定顺序：非 http(s) 与 about:blank 不判；URL 带 `ticket` 参数不判；声明模式命中则判；与配置的登录地址同源同路径则判；最后按路径含 `/login`、`/signin`、`/logout` 兜底。
  - 命中时在 `navigate`、`tabs_create`、`click` 的结果后追加提示，文案与 Java 一致。
- **27.3 AT-C 文档**：在 `docs/` 登记与 Java 一致的边界：不封装 attention REST 面，不做会话终态的 attention 知会。

### Phase 28 收尾

- 补齐 `docs/` 中协同、Worker 配置、调度、浏览器与协议说明；CHANGELOG 记录行为变更与迁移指引（握手 `client-type` 缺省值变化、GS 关闭语义变化、`TaskReporter.timeout()` 签名变化）。
- 在 001 的 7.2 表登记本批联调项，更新 AGENTS.md 当前状态段。

## 5. 决策点

| 编号 | 决策点 | 选项 | 推荐 |
| --- | --- | --- | --- |
| Q26 | XD-A 工作区扫描审计是否跟随。001 第 469、836、1156 行曾登记「Python 无扫描补报链路，不适用」为刻意偏差 | A 全量跟随：扫描审计模块、`shell_exec` 的 `scan_workspace` 与 `fileOperations`、目录声明展开<br>B 维持偏差：不实现，仅在文档说明<br>C 只做声明面：支持 `fileOperations` 并上报，不做基线扫描 | A。Java 与 Electron 均已实现并经真实平台验收，三端工具 schema 不一致时模型传入的参数会被 Python 静默丢弃；代价是新增一个模块与一组限额测试 |
| Q27 | `notification.read_sync` 是否改为显式分支。Q23=B 已定案不处理 | A 跟随 Java：显式分支加去重日志，仍不暴露回调<br>B 维持 Q23=B | A。改动很小，可避免该事件落入未知事件分支的调试噪音；需要推翻 Q23=B |
| Q28 | AT 范围。Java 只做了申请类（申请用户操作、浏览器登录页探测） | A 与 Java 一致<br>B 额外实现会话终态的 attention 知会 | A。Java 明确不做的两项没有后端依赖方的验收口径，Python 不先行 |
| Q29 | todo 来源主体转发前的两步只读探针 | A 跟随 Java：查任务记录，再查协同目录确认同主体<br>B 不转发：一律不注入 `actor_principal_id` | A。不转发会让 agentbot 之间派发的待办丢失来源主体，后端无法归属；开销是每个满足条件的 todo 多两次只读请求 |
| Q30 | D-AT-RESUME-RACE（worker）：resume 通知早于冻结源流关闭时的处理（2026-12-12 核对 `858315a` 时发现） | A 跟随 Java：源流仍活跃且已观察到挂起时，把 resume 延迟到会话落定（可收养态后重新校验并恢复；运行直接结束则回 `ignored_stale`；等待上限 120 秒，超时不回执，由平台重投）<br>B 维持现状：回 `already_running` | **已定案 A（2026-12-12）**。B 会让任务永久搁浅，且只有真实平台能复现；代价是每个执行多一个有界等待任务 |
| Q31 | D-AT-RESUME-RACE-2 的剩余差异（core）：同一流上见到 ready 的 `tool_suspend` 检查点后是否复位挂起标志 | A 跟随 Java：ready 检查点清标志与过期的挂起 id，close 落 DONE<br>B 维持现状：标志不复位，close 落 SUSPENDED | **已定案 A（2026-12-12）**。B 更保守（后续 resume 通知仍能收养 SUSPENDED 会话），但 run 已正常结束时任务会一直显示挂起；后端是否会在同一流上发布 ready 检查点登记 001 的 7.2 #26 待联调 |
| Q32 | 文件搜索与递归 grep 的默认排除目录（2026-12-12 核对 Java 与 Electron 工作区时发现，两仓当时均未提交）：(1) 递归 `grep` 自动追加 `--exclude-dir`；(2) `search_files` 的 `includeExcludedDirs`；(3) `includePatterns`/`excludePatterns` 的 ripgrep `-g` 语义；(4) 简易 `search`/`grep` 跳过排除目录（仅 Java 实施，Electron 无对应工具）；(5) 清单补 `*.egg-info` | A 五项全部跟随<br>B 只跟随 (1)(2)(3)(5)（三端一致的部分），简易 `search` 维持不跳过<br>C 均不跟随，仅文档登记差异 | **已定案 A（2026-12-12）**。(1)(2)(3)(5) Java 与 Electron 口径一致，不跟则同一 Flow 下模型换 SDK 后搜索结果不同；(4) 仅 Java 实施，但 Python 的简易 `search` 同样会遍历 `node_modules`，与 `search_files` 结果不一致。三项为行为变更，迁移指引见 CHANGELOG |

## 6. 明确不纳入

- attention REST 面封装、Electron 插件面板专属探测（会话过期与登录路径声明面除外）、302 加 Location 的登录页判定（Java 亦未实施）。
- 保留 schedule 派发 ack（Java N-5 同样保留）。
- Worker 接线 `ask_user`（Java OBS-AT-2 未做）。
- 引入 shell 原始命令模式（Q18=B 维持）；MCP SSE 型与管理面（Q20=B）；通知中心扩展（Q23=B，Q27 仅复议日志分支）；resume 换模（Q22=B）。
- Java `1830900` 授权到期（Python Phase 12 已覆盖）与仅含测试的提交。

## 7. 联调登记（定案后写入 001 的 7.2 表）

| 编号 | 事项 | 依赖 |
| --- | --- | --- |
| #17 | schedule 终态 WS 回报五种状态与 WS 失败后的补传 | Phase 24 |
| #18 | 服务端优雅停机：冻结事件、关闭带 `run_finished:true`、1012、恢复 | Phase 24 |
| #19 | 断连期间任务保持运行并在重连后完成 | Phase 24 |
| #20 | 定时任务取消（进行中、派发前、重复）与取消补投 | Phase 24 |
| #21 | 网关登录页返回时的凭证失效重试 | Phase 24 |
| #22 | `tyac-` 接入凭证全链路：握手、就绪 `principal_id`、chat 注入、principals 本地拒绝 | Phase 25 | ✅ 2026-12-14 客户端侧闭环（FINDINGS 第三部分）：tyac- 凭证签发、握手 `connection.ready`、Worker 派单/执行/回报/重启不重放全链路通过；剩余媒体 Flow 500 与模型行为为环境项 |
| #23 | todo 派发、附件、来源主体转发、通知回调与 task_result 对账 | Phase 25 |
| #24 | `request_user_action` 挂起与浏览器登录页提示 | Phase 27 |
| #25 | 协同握手 `device-name`、就绪超时文案与错误摘要、工作区扫描审计（`file_operations`/`workspace_audit`） | Phase 26 |

## 8. 实施顺序

1. 用户定案 Q26–Q29 并圈定批次范围。
2. 在 001 登记 Phase 24–28 条目，状态置为进行中。
3. 按 Phase 24 → 25 → 26 → 27 → 28 实施，每个 Phase 结束汇报测试结果与测试缺口。
4. 全部离线完成后由使用方按第 7 节执行真实平台联调。

## 9. 实施记录

### Phase 29（2026-12-15，离线修复 + 真实平台闭环）

**排队补投任务不执行（D-QUEUE-BACKFILL）**

- **现象**：离线期间以 `delivery_policy=queue_until_online` 排队的协同任务，Worker 重新上线后永不执行，平台侧长期停在 `pending`（`status=dispatched` 之外不再推进）。
- **取证**：旁路监听协同 WS 原始帧，确认 SDK 完整收到 `connection.ready`、`tasks.recent`（version=3，含 `command`）、`task.dispatch`（version=4，含 `command`），但自定义 handler 事件为空 → 丢弃发生在 SDK 内部而非网络层。进一步追踪 `_accept_dispatch`/`prepare`，得到 `prepare(...) accepted=False existing=v3,terminal=False`：注册表已被 v3 占用，而 v3 从未执行。
- **根因**：`TaskExecutor.reconcile()` 把 `tasks.recent` 回放的 `pending` 快照映射为 `REPORT_UNKNOWN` 并写入执行注册表。`pending` 属非终态，随后真正的 `task.dispatch` 在 `prepare()` 中被判为「已有非终态记录」直接拒绝。
- **修复**：`reconcile()` 对 `status == "pending"` 直接返回，不占位。`pending` 的语义是平台尚未把任务交给本终端，本就不该登记为本地执行记录；`dispatched`/`acknowledged`/`running` 的占位语义保持不变，仍用于防止重复执行平台已在跑的任务。
- **验证**：修复前真实平台复现（任务永停 `pending`）；修复后同一路径完整执行 `running` → `execute` → `success`，平台终态 `success`，重复的更高版本 dispatch 仍被正确去重。门禁：全量 `pytest` **1617 passed / 49 deselected**，改动文件 Ruff check/format 与 Mypy（81 源码文件）全绿。
- **测试**：`tests/unit/test_worker_tasks_coverage.py` 新增 `test_reconcile_pending_snapshot_does_not_block_backfill_dispatch`；原参数化用例移除 `pending` 行（该映射已不存在）。
- **Java 同源**：`taiyiflow-javasdk` 的 `TaskExecutor.reconcile` 存在同一 `pending -> REPORT_UNKNOWN` 映射。初稿曾据 `DigitalWorker` 中的 `handleTaskDispatch` 相关代码推断 Java 有兜底，**经逐行核实该推断不成立**：`DigitalWorker.dispatch()` 在 `taskExecutor.prepare(task)` 返回的 `reservation.accepted()` 为 false 时直接 `return false`，没有任何针对 `pending` 的补偿调用，Java 侧同样受影响。已于 2026-12-15 按同一方案在 Java 仓修复（`reconcile` 对 `pending` 直接返回、`dispatched`/`acknowledged`/`running` 语义不变），补 `TaskExecutorTest.pendingSnapshotDoesNotBlockBackfillDispatch`（缺陷态下 `registrySize()` 返回 1、`execute` 被拒；修复后为 0 并正常执行），worker 模块 282 tests、全仓 839 tests BUILD SUCCESS，`docs/digital-worker.md` 对账表同步，两侧语义一致。
- **联调登记**：001 的 7.2 #31（已完成）。

### Phase 28（2026-12-11，离线完成）

各阶段的 `docs/`、`deploy/worker.yml` 与 CHANGELOG 已随 Phase 24–27 同步；001 的 7.2 表登记 #17–#25，AGENTS.md 状态段已更新。本批最终门禁见 Phase 27 记录。

### Phase 27（2026-12-11，离线完成）

27.1–27.3 代码、测试与文档完成。门禁：全量 `pytest` **1456 passed / 49 deselected**（1404 + 52：`test_request_user_action.py` 24 例、`test_browser_login_gate.py` 28 例），Ruff check/format 与 Mypy（81 源码文件）全绿。真实平台行为登记 001 的 7.2 #24。

- **27.1**：新增 `plugins/interaction.py`（`RequestUserActionPlugin`）；`ServiceConfig.support_suspend()`（仅 `feature_flags.support_suspend` 为布尔 `true`）与 `sso_login_url()`；`TaiyiAgent(enable_request_user_action=False)` 与 `async support_suspend()`（复用 `/config` 缓存与 30 秒负缓存，读取失败按不支持）；`DigitalWorker(enable_request_user_action=False)` 与 Worker 配置 `tools.request-user-action.enabled`（默认 false）；工具加入 `MUTATING_TOOLS`。校验先于挂起门控，文案与 Java/Electron 一致。
- **27.2**：新增 `browser/login_gate.py`（`is_login_gate`）；`BrowserSettings` 增 `login_gate_detection`（默认 true）、`login_path_patterns`、`sso_login_url`；`navigate`/`tabs_create`/`click` 命中时结果变为「JSON 序列化 + 提示」文本；SSO 地址显式配置优先，否则读一次 `/config` 的 `xeai_sso_login_url`（失败 30 秒负缓存），以 `/` 开头的值按 `base_url` 解析；Worker 配置 `tools.browser.login-gate-detection`/`login-path-patterns`/`sso-login-url`。
- **实施中修正的缺陷**：登录页探测最初复用了 `BrowserRuntime._lock`，而动作执行期间已持有该锁，探测会把动作拖到超时；改为独立的 `_sso_lock`，由端到端用例发现。
- **与 Java 的差异（仅实现层）**：`url` 参数额外拒绝含空白字符的地址（Java `URI.create` 同样拒绝，Python `urlsplit` 较宽松，显式补齐）；超时秒数接受整数或浮点并向下取整，与 Java 一致。
- **27.3**：`docs/plugins.md` 登记不封装 attention REST 面、不做会话终态的 attention 知会。
- **测试缺口**：(1) 挂起后的平台通知、用户确认与恢复续跑属真实平台链路，离线只验证到「工具调用经会话挂起链路上报 REST 载荷」与「平台不支持时向模型回报降级文案」（2026-12-12 补齐）；(2) 登录页探测的 `navigate`/`tabs_create` 端到端用例已于 2026-12-12 补齐；(3) `url` 以 `/` 开头的 SSO 地址在带路径前缀的 `base_url` 下的解析只有一例。

### Phase 26（2026-12-11，离线完成）

26.1–26.4 代码与测试完成。门禁：全量 `pytest` **1404 passed / 49 deselected**（1337 + 67，含 `test_worker_auth.py` 新增 3 例、`test_worker_principal.py` 改造 2 例、新增 `test_workspace_audit.py` 19 例与 `test_shell_workspace_audit.py` 33 例），Ruff check/format 与 Mypy（79 源码文件）全绿。真实平台行为登记 001 的 7.2 #25。

- **26.1**：连接错误摘要 `connection_error_summary`——异常类名加沿 cause 链（最多 10 层）取到的第一个 3 位状态码，不含消息、URL、凭证。就绪超时文案 `Collaboration connection was not ready before timeout`，有摘要时追加检查凭证提示。
- **26.2**：握手 query 增 `device-name`（位于 `instance-id` 之后）；配置键 `identity.device-name`；缺省取主机名截断到 64 字符，回退 `python-worker`。空白 `device_name` 在 `DigitalWorker` 构造期抛 `ConfigurationError`（对齐 Java Builder）；YAML 空白值经 CLI 忽略并回落主机名（对齐 Java `DigitalWorkerMain`）。
- **26.3**：`notification.read_sync` 显式忽略分支，首次 INFO、之后 DEBUG，不消费、不回应、不暴露回调。
- **26.4**：新增 `plugins/workspace.py`（`WorkspaceAudit`：按 session+run 桶保存元数据基线，扫描限额、目录修改冲突、候选哈希、会话快照）；`ShellPlugin` 接入基线捕获、声明解析、目录声明展开、前台与后台两条上报路径；`FilePlugin` 写入后标记会话快照；`PluginManager.register_session_finish` 与会话 finish 钩子释放审计状态。
- **与 Java 的有意差异**：(1) 后台任务的目录声明在进程退出时展开一次并复用——Java 每次读取输出都重新展开，第二次读取会把 `create` 翻成 `edit`；(2) 声明条目的 `type` 与 `path` 必须是非空字符串——Java 对 `path:""` 会解析成审计根并展开整个工作区。2026-12-12 按用户指示以 Electron `318a9897` 为准复核（`src-electron/agent-runtime/shell-tools.js`）：后台任务在首次观测到结束状态时收割一次产物并写入 `task.fileOperations`，之后的 `task_output` 读取复用同一份结果；`type` 或 `path` 为空的声明条目直接跳过。两处 Electron 均与 Python 一致，Python 无需改动。同日按用户指示直接在 Java 侧对齐（`ShellPlugin.java`、`BackgroundProcessRegistry.java`，记录见 Java 仓 `plan-taiyiflowJavaSdk-xd-execution-alignment.prompt.md` §7.7，未提交），三端行为一致。
- **测试缺口**：三项（两次 stat 之间文件被改写的冲突、多会话与同桶并发扫描、真实规模工作区下的扫描预算）已于 2026-12-12 补齐，见下方「收尾补齐」。仍无直接用例的是 20000 条目上限在真实超限工作区下的表现（构造成本过高，由限额单元用例覆盖降级语义）。

### 收尾补齐（2026-12-12，离线完成）

用户圈定四项：补测试缺口、会话关闭停止后台进程、临时文件名统一到跳过规则、核对 Java 基线后的新提交。门禁：全量 `pytest` **1467 passed / 49 deselected**（1456 + 11），Ruff check/format 与 Mypy 全绿。

- **会话关闭停止后台进程**：`BackgroundProcessRegistry.stop_session()`；`ShellPlugin.close_session` 注册为会话清理钩子，会话 `aclose()` 时停止该会话仍在运行的后台进程。运行到达终态（`finish_session`）不停止，后续运行仍可读取输出，与 Java 一致。
- **临时文件名**：`FilePlugin` 原子写的临时文件由 `.taiyiagent-<随机串>` 改为 `.taiyiflow-<随机串>.tmp`，命名取自扫描模块的 `TEMPORARY_PREFIX`/`TEMPORARY_SUFFIX` 常量。此前记录的「前缀为 `.taiyiflow-`」有误，实际是 `.taiyiagent-`，已更正。
- **补齐的测试**（`test_session_process_cleanup.py` 3 例，其余并入既有文件）：会话关闭停止本会话进程、终态不停止、不影响其他会话；原子写临时文件在提交瞬间不被并发扫描计入；两次 stat 之间文件被改写判为 `SCAN_CONFLICT`；多会话与同桶并发扫描各自独立且同一变更只上报一次；2000 文件、40 个包的真实形态目录树在默认 250 毫秒预算内完成扫描（Windows 上跳过）；`navigate` 与 `tabs_create` 命中登录页的端到端用例；`request_user_action` 经会话挂起链路上报 REST 载荷（`attention` 与 `correlation_id`），以及平台不支持时向模型回报降级文案。
- **核对中发现**：会话路径下 `ToolExecutionContext.task_id` 是工具调用 id，因此 `correlation_id` 为工具调用 id；Java `AgentSessionImpl` 同样以 `call.getId()` 作为 `taskId`，两端一致。
- **Java 基线后新提交核对**（`858315a` 文档、`7f9d11b` 仅改 `.gitignore`）：`858315a` 补登记了随 `17b8921` 落地的两个缺陷修复，其余为观察项关闭、基线数字更正与后端议题归口说明，不涉及代码。逐项对照结果：(1) D-AT-RESUME-RACE（worker）在 Python 同样存在——平台 resume 通知先于冻结源流关闭到达时，本地状态仍为 CONNECTING/STREAMING/TOOL_CALLING，`resume_agent_loop` 回 `already_running` 把通知消费掉，源流随后落 SUSPENDED 后再无通知，任务永久搁浅（`worker/session_tasks.py` 的 `resume_agent_loop`）；(2) D-AT-RESUME-RACE-2（core）Python 不存在「挂起检查点已见却判 DONE」的缺陷——`_suspension_observed` 标志不依赖挂起集合，close 直接落 SUSPENDED；剩余差异是 Python 在同一流上见到 ready 的 `tool_suspend` 检查点事件后标志不复位，Java 会复位并落 DONE；(3) `MUTATING_TOOLS` 增 `request_user_action`、N-6 冻结计次对照测试、SchedulePlugin 口径、OBS-GS-1/OBS-1 关闭，Python 已覆盖或不适用。Q30、Q31 已于 2026-12-12 定案 A/A，实施见下方「resume 竞态修复」。

### resume 竞态修复（2026-12-12，Q30=A、Q31=A，离线完成）

- **Q30（worker，D-AT-RESUME-RACE）**：`resume_agent_loop` 发现本地会话仍在 CONNECTING/STREAMING/TOOL_CALLING 且已观察到挂起（`run_context.has_outstanding_suspensions`）时，不再回 `already_running`，改为把 resume 延迟到会话落定：状态变为 SUSPENDED 或其他可收养态后重新进入完整校验并恢复；运行直接结束（DONE/CANCELLED/INTERRUPTED）时回 `ignored_stale`；等待上限 120 秒，到期不回执并告警，由平台重投。每个执行最多一个等待任务，停驻期间的重投不回执，`handler.aclose()` 会取消等待任务。**等待有界**：单次通知最长占用 120 秒。
- **Q31（core，D-AT-RESUME-RACE-2 剩余差异）**：`StreamEvent` 新增 `checkpoint_status`；`RunContext.update` 处理 `tool_suspend` 检查点——`waiting` 时用事件里的 `waiting_call_ids`/`uncertain_call_ids` 数组作为权威挂起集（缺数组时保持已观测的集合），`ready` 时清空挂起 id；`RunContext` 新增 `has_outstanding_suspensions`。会话流循环中 ready 的 `tool_suspend` 检查点会复位挂起标志，随后正常 close 落 DONE。**行为变更**：此前同一流上先 waiting 后 ready 的运行，close 后落 SUSPENDED，现在落 DONE；没有 ready 检查点的挂起运行仍落 SUSPENDED。
- **对照测试**：`test_worker_suspend_adopt.py` 新增 5 例（落定后恢复且停驻期重投被吸收、无挂起观测仍回 `already_running`、运行结束回 `ignored_stale`、超时不回执且重投可再次停驻、关闭时取消等待任务）；`test_suspend_session.py` 新增 3 例（waiting 后无 ready 落 SUSPENDED、同流 ready 落 DONE、`RunContext` 播种/清空/缺数组保持）。
- **门禁**：全量 `pytest` **1475 passed / 49 deselected**，Ruff check 全绿、format 232 文件通过、Mypy 81 源码文件通过。已随 `0e53f3c` 提交并推送。
- **测试缺口**：(1) Q30 的竞态时序（通知先于冻结源流关闭）只有桩会话能构造，真实平台复现登记 001 的 7.2 #26；(2) 后端 `_publish_checkpoint_created_event` 载荷不含 `waiting_call_ids`/`uncertain_call_ids` 数组，Q31 的播种分支在现网不会触发，行为等同于「缺数组保持不变」；数组是否会在后续版本下发待联调确认；(3) 120 秒到期后平台是否按预期重投通知未在真实平台验证。

### 文件搜索与递归 grep 的默认排除目录（2026-12-12，Q32=A，离线完成）

用户核对 Java 仓工作区的未提交改动（`FileSearchSkipDirs` 抽取、`SearchPlugin` 与 `ShellPlugin` 改写）后指示五项全部复刻。Electron 仓同期有同源改动（`constants.js` 的 `FILE_SEARCH_SKIP_DIRS`、`file-tools.js`、`shell-tools.js`），截至对齐时两仓均未提交，无提交号可引用；重新核对时以两仓工作区或其后的提交为准。

- **递归 `grep`（`shell.py`）**：白名单校验通过后，命令名（取路径末段、转小写、去 `.exe`）为 `grep` 且参数含 `-r`/`-R`/`--recursive`/`--dereference-recursive`（含 `-rl` 这类合并短选项）时，在参数最前面追加 `--exclude-dir=<目录>`；调用方已传 `--exclude-dir` 或 `--no-exclude-dir` 时不追加，`--` 之后的参数不参与判断。`egrep`、`rg` 与其他命令不改写，与 Java、Electron 一致。改写发生在权限判定之后，静态分析与 AUTO 守卫看到的仍是调用方原始命令。Electron 的 `rawCommand` 分支（前置同名 shell 函数、无条件追加）在 Python 无对应物（Q18=B 不引入 `rawCommand`）。
- **`search_files` 的 `includeExcludedDirs`**（默认 `false`）：为 `true` 时不按默认排除目录剪枝；隐藏条目仍受 `includeHidden` 约束。与 Java 的差异：Python 原有的文件级跳过（`Thumbs.db`、`desktop.ini` 等清单内的文件名）同样受该开关控制，Java 只在目录层剪枝、开关为 `true` 时会搜索这些文件。
- **`includePatterns`/`excludePatterns` 的 ripgrep `-g` 语义**：不含 `/` 的模式按文件名匹配任意层级，含 `/` 的按相对搜索根的完整路径匹配；排除模式命中任意一层上级目录时，该目录下的文件一并排除。`glob` 参数的匹配方式不变。
- **简易 `search`/`grep`**：遍历时按默认排除目录剪枝，没有开关；搜索根位于排除目录内时照常搜索（`os.walk` 从搜索根起步，搜索根不会作为子目录出现）。与 Java 的差异：Java 改为先收集全部文件再匹配，Python 保留边遍历边匹配与命中数满即停。
- **排除清单**：补入 `*.egg-info`，常量改名为 `FILE_SEARCH_SKIP_DIRS` 供 `search.py` 与 `shell.py` 共用（内部模块，不涉及公共 API）。glob 形式的条目只在递归 `grep` 的 `--exclude-dir` 中生效，按目录名精确匹配的两处搜索不受影响。
- **对照测试**：`test_shell_contract.py` 新增 15 例（改写结果、递归标志的四种写法、九种不改写的命令形态、真实 `grep` 的默认排除与调用方自带排除，未安装 `grep` 时跳过）；`test_search_files.py` 新增 2 例（`includeExcludedDirs` 开关、不含 `/` 的模式与上级目录排除）；`test_plugins.py` 新增 2 例（简易搜索跳过排除目录且搜索根在排除目录内时照常搜索、工具 schema 暴露 `includeExcludedDirs`）。
- **门禁**：全量 `pytest` **1508 passed / 49 deselected**，Ruff check 全绿，本次改动的源码与测试文件 format 通过，Mypy 81 源码文件通过。已提交为 `52162be`（同批包含 `docs/` 下 20 个文档的重写与新增的 Mermaid 点击预览主题），并已推送至 `origin` 与 `github` 两个远端。
- **测试缺口**：(1) 真实 `grep` 用例只在 macOS 的 BSD `grep` 上运行过，GNU `grep` 与 Windows 下的行为未验证；(2) Electron 的 `rawCommand` 分支与 Python 无对应物，不做对照。

### Java 跟进批次（2026-12-12，Java `61aa9e6`/`f85c875`/`8ec6e70`，离线完成）

用户指示「根据 javasdk 变动再追平当前 pythonsdk」。基线 `17b8921` 之后 Java 的三个代码提交逐项核对后实施，协议事实以后端 `a203a4222e`、`8006605956` 为准（resume-notification-ack 接口、collaborations feedback 接口、`notification.fetch_recent` 的 `unread_only` 与 `next_cursor`）。Java 同期的其余提交为测试时序修复与文档，无产品代码差异。

- **REST 登录面判定（`61aa9e6`）**：`is_login_redirect` 按 301/302/303/307/308 的 `Location` 路径是否包含登录路径片段判定，内置 `/login`，大小写不敏感；`Location` 缺失或不合法、指向其他路径（后端 307 斜杠规范化）时保持原始状态码，不触发换牌。`RestClient` 新增 `login_path_patterns`，`DigitalWorker` 与 `worker.yml` 顶层 `login-path-patterns` 接线（声明即替换、空白条目丢弃、全空回落默认）；Java 的 starter 属性接线在 Python 无对应物。重定向形态的 `ApiError(401)` detail 为「网关重定向至登录页」，与「网关返回登录页」区分。2xx 非 JSON 判定收紧为「不是 JSON 对象或数组」（标量 JSON 视为登录页），`get_bytes` 补齐登录重定向判定；`request_raw` 系列原始调用不做判定。persistentToken 换牌端点的登录页判定补传换牌基址，用于解析相对 `Location`。
- **通知补投翻页（`f85c875`）**：`fetch_recent_notifications` 请求带 `unread_only: true`，`notification.recent` 回复沿 `next_cursor` 续取，单次请求最多 20 页（与 Java 相同的上限），游标不前进即停，超限记 warning。
- **恢复通知回执 REST 优先（`f85c875`/`8ec6e70`）**：`send_resume_notification_ack` 先 POST `/api/v1/run/checkpoints/{checkpoint_id}/resume-notification-ack`（body 带 `client_id`/`device_id`），REST 非 2xx 或异常时回落 WS 帧；送达后才记入已回执集合。**本地认领改为按回执送达保留**：此前按到达即认领，WS 掉线时回执未送达也会吞掉平台重投。`CollaborationPlugin` 新增 `rest_poster`，`DigitalWorker` 为其创建的插件接入 Worker 的 REST 客户端（可换牌）；独立使用的插件未提供时用自身凭证直接调用。
- **cancelled 终态确认 REST 优先（`f85c875`/`8ec6e70`）**：`PlatformTaskReporter.set_cancelled_feedback_identity()` 登记后先 POST `/api/v1/agents/client/collaborations/{task_id}/feedback`（`event=status`、`status=cancelled`、`client_id`、`device_id`、`status_payload.cancel_request_id`、`expected_version`），受理后重读快照须为 cancelled；接口 409 以外的错误或快照未流转时回落 WS `task.status`。409 重读一次快照后用新版本重试，再次 409 抛出（与 Java 一致，不回落 WS）；401 不回落，由 `execute_with_retry` 换牌后重跑。`DigitalWorker` 启动时登记终端标识，并让默认回报器共用 Worker 的 REST 客户端（此前回报器自建不可换牌的客户端）；未登记标识时只走 WS，schedule 任务口径不变。
- **对照测试**：`test_worker_support_coverage.py` 新增非登录 307 保持原状态码、下载登录重定向换牌一次、登录路径可配置 3 例并改写登录页矩阵；`test_collaboration.py` 新增 REST 回执优先且抑制重投、回执未送达释放认领、翻页上限 3 例并改写补投用例；`test_worker_tasks_coverage.py` 新增 REST feedback 优先、回落 WS（被拒/未流转）、409 重读一次、401 不回落 5 例（含 1 个参数化）；`test_worker_runtime.py`、`test_worker_principal_auth.py` 各新增 1 例接线与配置加载。
- **门禁**：全量 `pytest` **1490 passed / 49 deselected**，Ruff check 全绿、format 232 文件通过、Mypy 81 源码文件通过。已提交为 `25788b5`（未推送）。
- **测试缺口**：(1) 真实网关的 302 形态（`Location` 指向 `/login/index.html` 且带 `token=` 查询参数）只有用例桩能构造，登记 001 的 7.2 #27；(2) resume-notification-ack 与 feedback 两个接口只有离线用例，「仅发起恢复的终端可确认」「缺终端标识 400」「版本冲突 409」等后端行为未对真实服务验证，登记 7.2 #28、#29；(3) 补投超过 20 页时的 warning 与「最新投递未补回」只有把上限调小后的单元测试，真实离线积压场景未验证。

### 通知补投只拉未回执（2026-12-12，后端 `522a57cf6d` / Java `8ab0c75`，离线完成）

起因是用户问「为什么待办是最旧优先读取」。核查结论：最旧优先是后端 `(created_at, id)` 升序的游标分页，属于正确的补投顺序，不需要改；真正的问题是回执（`ack_at`）与已读（`read_at`）在后端是两个独立字段，补投只按 `read_at` 过滤，而数字员工处理通知后只回执、从不调用 `mark_notification_read`（该方法只有定义与单测）。结果是已处理的通知在每次重连时被重复补投，未读积压超过 20 页时最新的通知取不到。

- **后端**：`notification.fetch_recent` 新增可选 `unacked_only`，按 `ack_at` 为空过滤，与 `unread_only` 同时为 true 时取交集；非布尔值返回 `invalid_envelope`。
- **Python**：`fetch_recent_notifications` 请求固定带 `unacked_only: true`，并保留 `unread_only: true` 兼容不支持该字段的后端（行为变更，迁移说明见 CHANGELOG）；`test_collaboration.py` 中 5 处请求内容断言同步。
- **验证**：只运行了 `test_collaboration.py` 与 `test_worker_runtime.py`（57 passed）；全量 `pytest`、Ruff/Mypy 未执行，真实平台验收未执行。已提交为 `1bb3115`（未推送）。
- **Electron**：不需要跟进。桌面端收到通知即回执、用户看到后才标记已读，按已读过虑是正确口径；加上 `unacked_only` 反而会过滤掉回执上报失败、需要靠重新补投补回执的通知。
- **测试缺口**：「已回执的通知不再被补投」只有单测对请求字段的断言，未对真实后端验证；未在 001 的 7.2 登记。

24.1–24.7 代码与对照测试全部完成。门禁：`pytest -m 'not integration and not slow'` **1242 passed / 49 deselected**（1170 + 72），Ruff check 全绿、format 218 文件通过、Mypy strict 77 源码文件通过。真实平台行为登记 001 的 7.2 #17–#21，状态「待执行」。

- **24.1**：schedule 封套补 `task_id=run_record_id`；`PlatformTaskReporter.set_schedule_status_sender()` 接线后 schedule 终态只走 WS，失败进 `REPORT_UNKNOWN` 待 `connection.ready` 补传；未接线回退 REST。`TaskReporter.timeout()` 增 `duration_ms`（破坏性，迁移指引见 CHANGELOG）。
- **24.2**：`tasks.fetch_recent` 与 `schedule_runs.fetch_recent` 改 `{limit, offset}` 分页。**Python 新增上限**：每连接每事件最多 50 页（Java 不设上限）。
- **24.3**：remote_task 执行中断连保持 RUNNING，等待恢复。**Python 新增上限**：等待 300 秒（Java 不设上限），到期按失败收尾。
- **24.4**：新增 `StreamEvent.is_network_freeze_requested`、`is_network_resumable_checkpoint`、`retry_after_seconds`，`RunContext.network_freeze_seen`/`retry_after_hint_seconds`，`CloseCode.SERVICE_RESTART = 1012`。冻结后带 `run_finished:true` 的关闭落 `DISCONNECTED`；`retry_after` 为退避下限并受 `recovery_max_backoff` 封顶。核对项（恢复通知重投撞本地注册表）已先写用例，未复现，无需修复。
- **24.5**：据实修正——换牌路径原本已把解析失败包装为 `AuthenticationError`，实际缺陷是 REST 路径不触发换牌重试且换牌文案不透明。现 JSON 调用识别「2xx 但响应体不是 JSON」（空响应体除外），任意调用（含原始字节、下载与 `stream`）识别 302，均先换牌重试一次，仍为异常抛 `ApiError(401)`；原始路径的 2xx 响应体不做 JSON 判定（非 JSON 可能是合法产物）。口径于 2026-12-11 由用户明确后由「仅 `text/html`」扩宽。
- **24.6**：新增 `schedule_task.cancel` 入站分支、`schedule_runs.recent` 取消补投（`cancel_request_id` 去重）与 `TaskExecutor.schedule_cancel`；`cancel_all` 纳入 schedule。
- **24.7**：`request.default-flow-id` → `DigitalWorker(default_flow_id=...)` → `AgentSessionTaskHandler`；缺 `flow_id` 时未配置抛 `ConfigurationError`，显式 flow 直接回填，`SERVER_DEFAULT` 解析 `/config`。`/config` 缺 `default_flow_id` 时抛 `ProtocolError`，与 SDK 其他解析默认 flow 的入口一致。2026-12-11 按用户定案由「未配置回退 `/config`」更正为与 Java 一致。

### Phase 25（2026-12-11，离线完成）

25.1–25.8 代码与对照测试全部完成。门禁：`pytest -m 'not integration and not slow'` **1337 passed / 49 deselected**（1242 + 82），Ruff check 全绿、format 224 文件通过、Mypy strict 78 源码文件通过。真实平台行为登记 001 的 7.2 #22、#23，状态「待执行」。已随 `0e53f3c` 提交并推送。

- **25.1**：新增顶层 `auth-base-url`；`WorkerAuth.authenticate(base_url, auth_base_url)` 把换牌基址传给 persistentToken 实现，首次换牌与 401 刷新都请求该基址下的 `/xeai/sso/*`；API Key/JWT 忽略该参数。
- **25.2**：`WorkerAuth.with_principal_credential()`（`tyac-` 前缀大小写不敏感，异常文本不回显凭证）；`DigitalWorker` 启动时推导握手类型并在认证前校验；`CollaborationPlugin(client_type=...)` 与 `principal_id` 属性；`ChatRequest.principal_id`/`actor_principal_id`（契约 fixture `chat_request_full.json` 同步）；`TaiyiAgent(principal_id_supplier=...)` 在 chat/retry/repeat 出站前填充；接入凭证头与显式 `credential_headers` 合并（显式值优先），并同时用于对话客户端与 `PlatformTaskReporter`。
- **25.3**：能力串补 `task.todo.v1`、`coordination.v1`；`TaskDispatch` 新增四字段；`_is_agent_session_task` 纳入 `todo`；`AgentSessionTaskHandler._todo_chat_request()` 处理附件、`request_mode`、`child_run_id`；跨 flow 守卫在创建任何会话之前执行。
- **25.4**：`DigitalWorker._same_owner_probe()` 两步只读探针，仅两步都成立才转发 `actor_principal_id`。
- **25.5**：新增 `worker/reconcile.py`（`TaskResultReconciler`、`TodoDispatchRegistry`）；`WorkerHook.on_notification`；就绪后 `fetch_recent_notifications(50)`；kicked 且带接入凭证且原因含「凭证」时回调 `on_error("credential", ...)`。
- **25.6**：`TodoCreate`/`NoticeCreate`/`NotificationPolicy`/`PrincipalClient`；`DigitalWorker.dispatch_todo()`、`dispatched_todo_status()`、`send_notice()`、`notification_policy()`、`update_notification_policy()`；`tyac-` 下本地拒绝。
- **25.7**：`ScheduleTools` 的 `action_kind`/`notice_payload` 归一化与更新时的动作切换校验；`ScheduleRoute.principal_id`。
- **25.8**：`_strip_think` 按 Java `stripThinking` 重写，应用于任务终态文本、adopted 文本与 schedule 输出。后端实际标签核对了 `message_segments.py`：只有 `<think>`/`</think>`；其中的 `<thin>` 是流式截断片段而非独立标签，无需额外处理。

**相对 Java 的实施差异与行为变更**

| 项 | Java | Python 实施 | 说明 |
| --- | --- | --- | --- |
| 握手类型配置键 | `request.client-type` | 顶层 `collaboration-client-type` | `request.client-type` 在 Python 已被对话请求的 `client_type`（web/device/cli/desktop）占用 |
| 接入凭证实现 | `PrincipalCredentialWorkerAuth` 包装类 | `WorkerAuth` 基类直接持有 | Python 无包装类，返回 `self` 便于链式调用 |
| 握手类型缺省 | 按认证形态推导 | 同 Java | **行为变更**：API Key/JWT 形态此前固定为 `text`，现为 `agentbot` |
| 结果文本 | `stripThinking` | 同 Java | **行为变更**：此前保留 think 标签；现多段以空行拼接、未闭合块后丢弃 |
| 对账查询 | 在通知处理内同步查询 | 后台任务 | 不占用协同 WS 读循环；任务由 Worker 持有，`aclose()` 时取消 |
| 已派发待办注册表 | 保存目标主体 | 只保存任务 id 与终态 | Java 保存的目标主体没有被读取 |
| 跨 flow 绑定 flow | `start()` 时确定 | 惰性解析 | 未配置不守卫；显式 `default_flow_id`；`SERVER_DEFAULT` 解析 `/config`，解析失败时跳过守卫，不阻塞自带 `flow_id` 的 todo |
| 调度更新时的参数校验顺序 | 先读已存任务 | 参数错误先于读取 | 显式切回 `agent_prompt` 却带 `notice_payload` 时不发起 GET |

**测试缺口**：`principal_credential_secret` 在 CLI 启动路径上的端到端加载只覆盖到 `WorkerConfig.create_auth()`（`test_worker_cli.py` 的既有用例未扩展）；多 hook 下 `on_notification` 的异常隔离只覆盖两个 hook。
