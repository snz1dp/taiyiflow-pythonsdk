# 数字员工

`DigitalWorker` 让 Python 进程成为常驻数字员工：通过显式启用的协同连接接收任务，完成身份校验、执行、审批、平台回报、恢复对账和受控子任务。

## 运行模型

```mermaid
sequenceDiagram
    participant P as TaiyiFlow 平台
    participant W as DigitalWorker
    participant H as Task Handler
    participant A as Approval Adapter
    P->>W: task.dispatch
    W->>P: WS task.ack（平台置 acknowledged）
    W->>P: running 回报
    alt running 回报成功
        W->>H: execute(task, progress)
        opt 写工具审批
            H->>A: on_permission
            A-->>H: ALLOW / DENY / ASK
        end
        H-->>W: result
        W->>P: success / failure / cancelled
    else running 回报失败
        W->>W: 不启动 handler
    end
```

- 自定义 task handler 优先；默认任务路由到 Flow 会话，同 flow + session 串行。
- 派单 payload 缺 `flow_id` 时的回填（Phase 24.7，对齐 Java `AgentSessionTaskHandler.defaultFlowId`）由 `request.default-flow-id` 决定，三种取值：留空时缺 `flow_id` 的派单快速失败，不发起任何执行；显式 flow 时以它回填；配置哨兵 `SERVER_DEFAULT` 时解析平台 `/config` 的 `default_flow_id`。回填的 flow 同时作为 todo 的跨 flow 绑定 flow。payload 自带 `flow_id` 时永远以 payload 为准，不会被改写。`SERVER_DEFAULT` 按需解析（与 Java 在启动时解析不同）；解析失败时缺 `flow_id` 的派单失败、不猜测，自带 `flow_id` 的 todo 照常执行。
- 执行中断连（Phase 24.3，对齐 Java `fd540d3`）：默认任务路由的会话在执行中进入断连后，任务保持 RUNNING 等待重连恢复续跑，不再立即回报 failed。等待上限 300 秒（每 0.2 秒轮询一次会话状态；Java 不设上限），超时、任务被取消或本地脱离时才按失败/取消收尾。
- todo 派发（Phase 25.3，对齐 Java `AgentSessionTaskHandler` PN-C）：`task_kind=todo` 与 remote_task 走同一条 Flow 会话链路。有 `child_session_id` 时以它作为会话、`child_run_id` 作为运行标识；`files` 原样进入 `input_files`（不下载、不做本地校验）；`request_mode` 为空沿用 Agent 默认值，非空必须是 `ask`/`plan`/`agent`。payload 的 `flow_id` 与 Worker 绑定 flow（`request.default-flow-id`）不一致时拒绝执行；未配置或为哨兵 `SERVER_DEFAULT` 且尚未解析出平台默认 flow 时不做该检查。
- 结果文本剥离 think（Phase 25.8，对齐 Java `stripThinking`）：任务终态的 `text` 去除全部 `<think>…</think>` 块，各可见段去除首尾空白后以空行拼接；未闭合的 `<think>`（执行被中断）之后的内容视为推理全部丢弃。
- `concurrency` 限制同时执行的操作数，超出并发的已接任务进入有界队列。
- `execution.stream-idle-timeout`（默认 1200 秒，0 关闭空闲检查）与 `execution.tool-execution-timeout`（可选，仅大于推导值时生效）透传给每个 Flow 会话的流空闲看门狗；工具执行期按 `max(31 分钟, 注册工具最大时长 + 60 秒)` 推导，见 [Agent 与 Session](agent-and-session.md)。
- 任务必须先成功回报 running 才执行。平台任务状态机为 `dispatched → acknowledged → running → success`（带 `expected_version` 时严格校验流转）：派单受理后协同连接自动发送 WS `task.ack`，平台据此置 `acknowledged`；执行器随后只回报 `running`（`acknowledged → running`），不再 REST 回报 `acknowledged`，也不从 `dispatched` 直跳 `running`（两者均 409）。运行中进度回报只更新 `status_payload`、不带 `status` 字段（平台不允许 `running → running` 流转）；`CollaborationTaskClient` 提供 `acknowledged()`/`progress()` 薄封装，`TaskReporter.acknowledged()` 默认回退 `running` 以兼容自定义 reporter。定时任务无 acknowledged 生命周期，沿用 running 语义。
- 取消契约：取消先于派单到达时进入有界 pending-cancel 登记（超容量驱逐最旧并告警），派单登记时应用；启动入口、running 回报成功后开流前、success 回报前三处复查取消标记；控制注册时同步重放已登记的取消/暂停，注册失效或终态时使控制失效。重复 cancel_request_id 幂等，版本回退拒绝，终态不再取消。
- 平台驱动恢复：`agent_loop.resume_requested` 经 per-session 闸门串行处理；执行中回 `already_running`，无匹配检查点或 run 不符回 `ignored_stale`，Worker PAUSED/OFFLINE 回 `ignored_stopped`；`accepted` 仅在首个流事件后回执。恢复流由会话执行持有的后台任务消费，关闭时统一取消。SUSPENDED（工具挂起冻结）会话不视为执行中：平台 `tool_results_ready` 的 resume 通知即唤醒源，走 checkpoint 恢复而非 `already_running`。恢复通知可能早于被冻结的源流关闭到达：此时本地会话仍显示 CONNECTING/STREAMING/TOOL_CALLING，Worker 不立即回 `already_running`，而是等会话落定（最长 120 秒，每 0.2 秒检查一次）后再重新校验并恢复；运行已直接结束时回 `ignored_stale`；120 秒内未落定则不回执并告警，由平台重投通知。
- 挂起任务冻结与收养（对齐 Java `bc2baa8` TS-D）：默认任务路由的会话进入 SUSPENDED/PAUSED 时任务保持 RUNNING 等待唤醒，冻结期不回报终态、零平台进度；`WorkerHook.on_task_waiting(task_id, waiting_call_ids)` 本地单次通知（防重，观察者异常隔离）。重启对账对 running 的 agent-session 任务只读探查 `tool-calls/waiting`，命中则被动收养（`AgentSession.attach_waiting`，零重放零回报），探查失败 fail-closed 留待下轮；收养会话被平台 resume 驱动到终态后单次回报（`complete_adopted`，绝不重执行）。冻结任务的 cancel 仍发起远端取消；`interrupt()` 对冻结态为 no-op，保持服务端冻结。
- stop() 本地脱离（对齐 Java `568225e` TS-7）：`DigitalWorker.aclose()` 先 `detach_all()` 本地脱离在途任务（不回报终态，平台任务保持 RUNNING，由平台恢复机制接管），再有界 drain；冻结任务不自行结束，用户取消仍走 task.cancel 通道。`TaskControl.detach()` 默认回退 cancel，自定义 handler 可覆写。
- 连接 ready 后先补传 Outbox 与死信对账，再执行单飞并行恢复轮（每会话独立任务，单会话失败计入 pending 不中断整轮，MANUAL 策略下同样生效），最后上线接任务。恢复受 checkpoint 租约保护，见 [执行控制与恢复](execution-control.md)。
- 显式暂停跨重连保持：`pause()` 后协同连接就绪（首连晚到或断线重连）不会恢复接单，状态保持 `paused`，仅显式 `resume()` 解除；暂停期间在途任务完成也不翻转状态，Outbox 补传与断连恢复轮照常执行（对账不是接新任务）。
- 重连只自动执行平台明确 pending 且未取消的任务；其他状态只对账，不重放。
- 终态回报失败进入不确定状态，不通过重跑任务修复。
- 授权拒绝（对话 `license_expired`、协同 `license_terminal_limit`、REST 403）不触发重连、重试或恢复 start，见 [执行控制与恢复](execution-control.md#license-授权硬限制)。
- 启动拉取 `/config` 时若 `license.expired=true`，经 `WorkerHook.on_error("license", LicenseExpiredError(...))` 发出非阻塞到期预警（不阻断启动，对话与任务执行仍会被入口 403 硬拒绝）。
- 任务、结果、产物、checkpoint 和记忆以平台为权威。

## 安装与启动

```bash
python -m pip install -e '.[worker]'
export TAIYIFLOW_API_KEY=your-api-key
taiyiagent-worker --config worker.yml
```

命令行日志为每行一个 JSON 对象（字段 `timestamp`/`level`/`logger`/`message`，异常附 `exception`），级别由 `LOG_LEVEL` 控制；配置路径也可用 `TAIYIFLOW_WORKER_CONFIG` 指定。嵌入应用可用 `taiyiagent.setup_json_logging(level, stream)` 获得同一格式化能力，它只配置 `taiyiagent` 命名 logger，不影响 root。容器、systemd、健康检查与停止顺序见[构建与部署](deployment.md#worker-健康检查)。

告警集成可实现 `WorkerHook.on_event(WorkerEvent)` 统一订阅连接（`connected`/`disconnected`/`kicked`/`refused`）、任务（`started`/`finished`）、Outbox（`flushed`/`flush_failed`）与错误事件；事件为只读快照且已脱敏，回调异常不影响执行。事件表与示例见[构建与部署](deployment.md#日志收集与监控告警)。

嵌入已有 asyncio 应用：

```python
from taiyiagent.worker.cli import run_worker

await run_worker("worker.yml")
```

SIGINT/SIGTERM 触发先本地脱离在途任务（不回报终态，平台保持 RUNNING）、再有界 drain 与资源关闭。进程重启不等于任务已恢复，状态不明时必须等待对账或人工处理。

## 最小 worker.yml

```yaml
base-url: https://your-platform.example.com
# service-base-url: https://gateway.example.com/taiyi/backend
workspace: ./worker-workspace
state-dir: ./worker-state
client-id: worker-client-1
device-id: worker-device-1
auth:
  type: api_key
  token-secret: TAIYIFLOW_API_KEY
identity:
  worker-id: worker-1
  display-name: Python Worker
  # 可省略：协同握手 device-name，留空取主机名（截断到 64 字符）
  # device-name: backend-worker-1
  role: collaboration_worker
  abilities: [files, search]
execution:
  concurrency: 3
  connect-timeout: PT15S
  drain-timeout: PT30S
  request-timeout: PT30S
  stream-idle-timeout: 1200
  # tool-execution-timeout: PT40M
recovery-policy: auto
permission-policy: confirm
# permission:
#   rules:
#     - action: deny
#       tool-name: shell
#       command-prefix: "rm "
#   write-confirmation: confirm
#   categories:
#     shell: confirm
approval:
  channel: platform
request:
  input-type: chat
  output-type: chat
  auto-loop-enabled: false
  image-generation: auto
  # model: my-model
  # reasoning: true
  # relation-sessions: [session-a]
  # instruction-directories: [./project]
  # client-type: device
  # default-flow-id: my-default-flow  # 或 SERVER_DEFAULT，取平台 /config 的默认 flow；留空则拒绝缺 flow_id 的派单
tools:
  builtin-tools: false
  allowed-shell-commands: []
  media: false
  shell:
    command-timeout: PT30S
  subtask:
    max-tasks: 16
    max-parallelism: 4
    timeout: PT1H
  skills:
    enabled: false
    platform-enabled: false
    default-names: []
    sync-mode: DISABLED
  browser:
    mode: DISABLED
    action-timeout: PT15S
    max-pages-per-session: 10
    execute-js-enabled: false
extensions:
  identity-validator: your_package.worker_identity:Validator
  # worker-registrar: your_package.worker_identity:Registrar
  # task-handler: your_package.tasks:Handler
  # approval-handler: your_package.approvals:PlatformApprovalHandler
  # approval-audit: your_package.approvals:PlatformApprovalAudit
  # subtask-mcp-resolver: your_package.mcp:Resolver
  hooks: []
health_check:
  # 0 为禁用；启用后 GET /health 返回连接状态、在途任务数、Outbox 深度与最近心跳时间。
  port: 0
  host: 127.0.0.1
outbox:
  max-entries: 1000
  max-entry-bytes: 1048576
  max-total-bytes: 16777216
  max-retries: 32
```

`token-secret` 是环境变量名称，不是密钥本身。时长支持数值秒或 ISO-8601 `PT` 格式。

`service-base-url` 是外部工具结果回填的服务通道基址（网关 `jwt:` 路由，如 `/taiyi/backend`）。可选：未配置时从 `base-url` 推导——尾段 `/taiyi/composer` 替换为 `/taiyi/backend`，非网关地址原样复用（`taiyiagent.transport.resolve_service_base_url`，对齐 Java `c396989` ServiceEndpoints）。`TaiyiAgent(service_base_url=...)` 与 `DigitalWorker(service_base_url=...)` 同样支持；外部回填客户端基址优先级为 `external_base_url` > `service_base_url`（含推导）> `base_url`。

## 身份与扩展 SPI

扩展路径使用 `module:attribute` 或 `module.attribute`，对象可无参构造。

| 配置 | 接口 | 说明 |
|------|------|------|
| `identity-validator` | `validate(identity, role, abilities)` | 使用方身份治理，必须提供 |
| `worker-registrar` | `register(request)` | 未固定 worker-id 时登记身份 |
| `task-handler` | `execute(task, progress)` | 自定义任务处理，优先于默认 Flow 路由 |
| `task-reporter` | running/success/failure/cancelled/timeout | 自定义平台回报适配；`timeout(task, error, duration_ms=0)` |
| `approval-handler` | `on_permission(session_id, tool_call)` | 平台或本地审批裁决 |
| `approval-audit` | `record(session_id, tool_call, decision)` | 本地审批的平台审计 |
| `subtask-mcp-resolver` | `resolve(flow_id, server_names)` | 受控子任务 MCP 解析 |

SDK 不提供绕过身份治理的默认 validator。workerId、角色、能力和认证主体的绑定由使用方 SPI 负责。

## 审批通道

默认 `approval.channel: platform`。平台通道的写工具需要平台-backed approval handler；本地通道还需要 approval audit。缺少必要适配器时失败关闭。

Worker 将审批接入 Agent 的策略级 `permission_hook`，因此不会在平台裁决前先进入本地 ApprovalBroker 等待。`permission:` 段与构造层 `PermissionSettings` 是同一能力的两层入口（见 [Hook 与权限审批](hooks.md)）：`rules`（`action`/`tool-name`/`command-prefix`）、`write-confirmation`、`categories`（类别→档位），浏览器模式在 `tools.browser.permission-mode`。非法 action 归一为 `ask`，未知类别键值丢弃，空选择器规则丢弃。Worker 的 `PermissionGate` 经审批 Hook 包装：策略评估 30 秒超时按失败关闭，ASK 进入平台或本地审批裁决，本地裁决强制平台审计。

## 请求默认值与项目指令

`request:` 段与构造层 `RequestDefaults` 是同一能力的两层入口（见 [智能体与会话](agent-and-session.md)），Worker 派单的每次 Flow 对话都会应用这些默认值。键使用 kebab-case：`request-type`、`input-type`、`output-type`、`model`、`reasoning`、`internet-search`、`knowledge-scopes`、`knowledge-docs`、`auto-loop-enabled`、`auto-loop-max-rounds`、`image-generation`、`group-id`、`relation-sessions`、`agent-app-id`、`agent-app-owner-id`、`client-context-dir`、`long-term-memory-enabled`、`cross-session-memory-enabled`、`instruction-directories`、`client-type`。

- 默认值只填充请求中为空的字段；`input-type`/`output-type` 默认 `chat`，`auto-loop-enabled` 默认 `false`。
- `image-generation` 取 `auto`/`on`/`off`；`on`、`off` 必须加引号（`"on"`），否则 YAML 会解析为布尔值导致配置报错。
- `relation-sessions` 空白条目或去重后超过 5 个在加载配置时直接报错。
- `instruction-directories` 默认关闭；启用后从显式目录加载项目指令文件，规则与构造层一致。
- `client-type` 留空时使用 Agent 默认值 `device`；它只影响对话请求，协同 WS 握手的 `client-type` 见[协同主体与待办](#协同主体与待办)。
- `default-flow-id` 只在派单 payload 缺 `flow_id` 时使用，不进入对话请求默认值：留空时这类派单直接失败；填 flow 时用它回填；填 `SERVER_DEFAULT` 时解析平台 `/config` 的 `default_flow_id`。

## 工具、技能与浏览器

Worker 的内置工具、媒体、SKILL 和浏览器默认全部关闭：

- `tools.builtin-tools=true` 显式启用 File/Search/Shell；Shell 仍需命令白名单。
- `tools.shell.command-timeout` 设置前台 Shell 命令超时（默认 `PT30S`，数值秒或 ISO-8601 `PT`），必须为正；与构造层 `shell_command_timeout` 是同一能力的两层入口。
- `tools.subtask.max-tasks`/`max-parallelism`/`timeout` 暴露受控子任务装配上限（默认 16/4/`PT1H`），必须为正；`max-parallelism` 装配时收敛到 `min(max-parallelism, max-tasks)`。
- 启动时拉取 `/api/v1/config` 合并子任务配额：服务端 `max_parallelism_subtask=0` 禁用 `run_subtask` 供应（不注册工具）；正值取 `min(本地, 服务端)`（服务端访问器已上限 32）；缺失或拉取失败保留本地上限并打印 WARN（`Failed to load /config quotas; keeping local subtask limits`）。
- `tools.media=true` 可独立启用媒体理解，不隐式开启其他工具。
- 技能默认目录为 `<workspace>/.snz1dp/skills`，可配置 workspace/user/compat/bundled/platform 来源。
- 浏览器使用 `tools.browser.mode: HEADLESS` 或 `REMOTE_CDP`。
- 远程浏览器通过 `remote-endpoint-secret` 和可选 `remote-authorization-secret` 指定环境变量名称。
- 浏览器网络策略使用 `allowed-hosts` 与 `allowed-cidrs`。
- 浏览器登录页探测默认开启，`tools.browser.login-gate-detection`、`login-path-patterns`、`sso-login-url` 可调，规则见[登录页探测](browser.md#登录页探测)。
- `tools.request-user-action.enabled=true` 注册 `request_user_action`（默认关闭，任何角色均可启用）。执行时仍以平台 `feature_flags.support_suspend` 为准，平台不支持时返回降级提示。参数与行为见[插件](plugins.md#request_user_action)。
- 浏览器权限模式使用 `tools.browser.permission-mode`（`ask`/`follow_a_plan`/`skip_all_permission_checks`），缺省 `ask`。

## API Key、JWT 与 persistentToken

```yaml
auth:
  type: persistent_token
  token-secret: TAIYIFLOW_INITIAL_PERSISTENT_TOKEN
  device-id: worker-device-1
  credential-file: /secure/worker/credentials.enc
  key-file: /secure/worker/credentials.key
```

- API Key/JWT 从 `token-secret` 指向的环境变量读取。
- persistentToken 需要独立 `credential-file`、`key-file` 和 device ID。
- 密钥文件为 32 字节，凭证与密钥必须位于 workspace 外。
- access token 轮换后写入 AES-256-GCM 加密存储，不写入普通 state 或 workspace。
- 初始令牌仍由环境变量提供；已有有效加密凭证时可为空。
- URL query 的 `__TOKEN__`、Authorization、credential headers 与敏感 env 必须脱敏。

persistentToken 使用 `auth-base-url`（未配置时沿用 `base-url`）作为换牌基址：首次换牌与之后的 401 刷新都请求该基址下的 `/xeai/sso/salt` 与 `/xeai/sso`。网关的 SSO 路由与业务通道不在同一根路径时必须配置。

网关登录重定向判定（对齐 Java `61aa9e6`）：失效凭证下网关可能返回 301/302/303/307/308 并把 `Location` 指向登录页，SDK 只在 `Location` 的路径包含登录路径片段时按凭证失效处理（先换牌一次再重试，仍失败抛 `ApiError(401)`）。内置片段是 `/login`；网关登录页在其他路径时在 `worker.yml` 顶层声明：

```yaml
# 可省略。声明后替换内置的 /login（不是追加）；空白条目丢弃，全部为空时回落 /login。
# 与 tools.browser.login-path-patterns（浏览器登录页探测）是两个独立配置。
login-path-patterns:
  - /sso/auth
```

取 `Location` 的路径部分（去掉 `?` 之后）选一段稳定前缀作为片段，不要带查询参数。指向其他路径的 3xx（例如后端自身的 307 斜杠规范化）保持原始状态码，不触发换牌。

persistentToken 使用 `/xeai/sso` 外部身份服务，该服务不在 `taiyiflow-dev` 后端仓库内，必须单独验收。

## 协同主体与待办

### 握手类型与接入凭证

协同 WS 握手的 `client-type` 按 Worker 的认证形态推导（对齐 Java `DigitalWorkerMain`）：

| 认证形态 | 缺省 `client-type` |
| --- | --- |
| API Key 或 JWT | `agentbot` |
| persistentToken（人账号） | `text` |
| 叠加 `tyac-` 接入凭证 | `assistant` |

顶层 `collaboration-client-type` 可显式指定 `text`/`agentbot`/`assistant`。persistentToken 是人账号，自报 `assistant` 或 `agentbot` 会在认证和连接之前报 `ConfigurationError`。

```yaml
auth-base-url: https://gateway.example.com        # 换牌基址，可省略
collaboration-client-type: agentbot               # 可省略，按认证形态推导
auth:
  type: api_key
  token-secret: TAIYIFLOW_API_KEY
  # 只存环境变量名；值必须以 tyac- 开头（大小写不敏感）
  principal-credential-secret: TAIYIFLOW_PRINCIPAL_CREDENTIAL
identity:
  worker-id: worker-1
  # 可省略：会话归属主体
  principal-id: assistant-principal-1
```

- **行为变更（2026-12-11）**：API Key/JWT 形态的 Worker 此前握手固定自报 `text`，现在缺省为 `agentbot`。需要保持 `text` 时显式配置 `collaboration-client-type: text`。
- 接入凭证只经 `X-Taiyi-Principal-Credential` 头发送，叠加在账号凭证之上；值不进入 URL、日志与异常文本。配置的 secret 环境变量缺失或为空时加载配置报错。
- `tyac-` 凭证不在后端 REST 白名单内：带接入凭证的 Worker 调用待办、知会、通知策略接口会在本地被拒绝（`ConfigurationError`），不发起 HTTP。这些调用请使用账号凭证的 Worker。
- 被踢出且原因包含「凭证」、同时带有接入凭证时，错误以 `on_error("credential", ...)` 通知；接入凭证是静态配置，需要更换 secret 后重启，SDK 不会自动重连重试。

### 会话归属主体

`ChatRequest` 新增可空的 `principal_id` 与 `actor_principal_id`，未设置时不序列化。Worker 在每次发起对话时填充 `principal_id`：显式 `identity.principal-id` 优先；否则带接入凭证或使用 API Key/JWT 的 Worker 取协同连接 `connection.ready` 回包的 `principal_id`；persistentToken 人账号不注入。因为就绪回包可能晚于 Agent 创建，该值在每次请求时读取。

`actor_principal_id` 只在 todo 的来源主体为 `agent` 类型、且不是本 Worker 时可能设置，并且需要两步只读确认：任务记录的 `owner_user_id` 非空且 `source_principal_*` 与派单一致；同账号任务列表中存在 `principal_id` 等于来源主体的任务。任一步不满足或平台不可达都不转发，todo 照常执行。

### 设备名

`identity.device-name` 进入协同握手 query 的 `device-name`。留空时取主机名并截断到 64 字符，取不到主机名或主机名为空白时为 `python-worker`；YAML 中的空白值按留空处理。通过 `DigitalWorker(device_name=...)` 传入空白值会在构造时报 `ConfigurationError`。

### 通知回调与结果对账

- `WorkerHook.on_notification(delivery)` 接收每一条入站通知投递；回调异常被隔离，并作为 `on_error("notification", ...)` 通知其他 hook。
- 协同连接就绪后请求最近 50 条通知（`fetch_recent_notifications(50)`），离线期间错过的投递由此补回；失败只记日志。
- 收到 `intent=task_result` 的通知后做只读对账：本地有该任务的执行记录时查询平台任务记录，平台终态与本地终态不一致只告警并回调 `on_error("task-result-reconcile", ...)`，不取消、不重放、不改写本地状态。同一 `任务:状态` 只对账一次（有界 1000 条）；查询失败的任务冷却 60 秒；本 Worker 没有执行记录的任务不查询平台。对账查询在后台任务中执行，不占用协同连接的读循环。

### 派发待办与发送知会

```python
task = await worker.dispatch_todo(TodoCreate("principal-b", "整理日报", flow_id="flow-1"))
await worker.send_notice(NoticeCreate("principal-b", "日报已生成", intent="task_result"))
policy = await worker.notification_policy("principal-b")
await worker.update_notification_policy("principal-b", NotificationPolicy(("desktop_ws",)))
```

- 端点为 `POST /api/v1/agents/client/principals/todos`、`POST .../notices`、`GET|PUT .../{principal_id}/notification-policy`。未设置的可选参数不发送，由后端取默认值。
- `dispatch_todo` 返回的待办 id 进入有界内存注册表（1000 条，重启后丢失）；之后该待办的 `task_result` 通知只更新 `worker.dispatched_todo_status(task_id)`，不触发对账查询。
- 知会没有任务生命周期，不登记任何本地状态。

## 受控子任务

`run_subtask` 支持等待完成与远程 detach 两种模式。子任务 request mode 只能持平或降级，能力快照冻结，MCP 敏感配置不进入快照。取消或超时不会伪报成功。每个子任务取消只发起一次（CAS 认领），平台取消响应中的版本号回写后再触发本地取消；取消失败只记录日志，平台保持权威。

### 等待与 detach

- `wait_for_completion` 默认 `true`；单个子任务条目上的键**存在即覆盖**根级值（按键存在判断，非布尔值按 `true` 处理），并随 `command_payload` 下发平台。
- 路由判定：显式 `target_client_id` 必须等于本端 client ID（本端未知视为不匹配）；`target_device_id` 只在本端 device ID 已知且不同时判为不匹配；`delivery_policy` 不参与路由。
- 本端子任务始终等待完成，即使请求 detach；远程子任务平台状态已进入 `dispatched`/`acknowledged`/`running`/`success`/`failed` 时也走平台轮询，不本地派发。
- 远程且 `wait=false` 且未派发时立即返回 detach 结果：`{index, status（平台原值）, task_id, detached: true, task_kind, child_session_id, child_run_id, source_session_id, source_run_id, source_message_id（如有）}`。detach 子任务不进入父任务取消链，父任务取消只取消仍在等待的子任务；detach 计入成功数。

### 创建对账与模型继承

- 创建请求异常或响应不是含 `id` 的有效记录时，按 idempotency key 或 child IDs 查询平台对账，不直接重建。对账失败与查无匹配是两种不同的不确定状态消息，均不伪报成功。
- 父请求的 `model` 经能力快照继承到子任务首帧（空白视为未设置）；子任务请求体不携带 `execution_mode`，由会话启动机制设置。retry/repeat 复制请求选项时保留 model。

## 生态能力面

Worker 复用底层 REST 客户端暴露三个生态入口（与 `TaiyiAgent` 同名属性一致）：`client_directory`（在线桌面/协同主体目录）、`quota_credits`（配额/积分预检）、`probes`（免鉴权健康探针与鉴权版本）。完整六客户端语义见 [智能体与会话](agent-and-session.md#rest-能力面)。

## 口径项与不适用能力

- **release.push 收而不报**：协同 WS 的 `release.push` 事件被接收但不主动回报；可选 `on_release` 消费者处理版本推送，未注册时静默忽略，其余未知事件打印 `Unhandled collaboration event` debug 日志。容器镜像升级由发布链路负责，SDK 不实现自我升级。
- **knowledge retry/parse-record 不封装**：`POST /knowledge/documents/{id}/import` 与 `GET /knowledge/documents/{id}/parse-record` 要求非空角色，服务账号角色恒为空、预期恒 403 fail-closed，SDK 不封装这两个端点；如确有需要直接使用底层 `rest` 客户端。
- **扫描 edit 补报归属过滤不适用**：Java SDK 的 `WorkspaceAudit`（markSnapshot/hasSnapshot，前台与后台 shell 跳过无快照的 edit 变更）服务于桌面端扫描补报链路；Python SDK 无扫描补报链路，此项不适用，File 写入与 shell 声明操作不做快照归属过滤。
- **不预留假配置开关**：`computer`、`chrome_session`、`whiteboard`、桌面 prefs 等桌面端专属配置在后台 Worker 不适用，SDK 不预留对应开关；浏览器能力以 `tools.browser` 为准。
- **同工作区占用 WARN**：Agent 并发守卫在同一工作区被多个执行态会话占用时打印非阻断 WARN（纯本地状态，无协议变更），见 [智能体与会话](agent-and-session.md)。
