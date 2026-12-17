# 故障排查

本页面向已经接入 SDK、在运行中遇到问题的使用者。每一条按「现象 → 可能原因 → 排查步骤 → 处理方式」组织，给出的异常类型、配置键、环境变量和日志字段都与源码一致。涉及平台行为而 SDK 侧只有离线测试覆盖的地方，会在文中单独说明。

## 现象速查表

| 现象 | 章节 |
|------|------|
| REST 调用抛 `ApiError(status_code=401)`，detail 提示「网关返回登录页」或「网关重定向至登录页」 | [REST 401](#rest-401-凭证错误、登录页与登录重定向) |
| 对话 WS 建连失败（`StreamConnectionError`）或建连后被关闭（`StreamClosedError`，关闭码 4000–4009） | [对话 WS](#对话-websocket-建连失败或被关闭) |
| 期望走 WS 实际走了 SSE，或相反 | [协议选择](#协议选择与预期不符) |
| Worker 启动报 `Collaboration connection was not ready before timeout` | [协同连接就绪超时](#协同连接就绪超时) |
| 流在一段时间没有事件后以 `TimeoutError` 结束 | [流空闲超时](#流空闲超时) |
| 断线后会话落到 `ERROR` 或 `DISCONNECTED`，没有自动续跑 | [断线与恢复](#断线后没有自动恢复) |
| `attach()` / `resume()` 之后没有新输出，或抛 `RecoveryError` | [attach 与 resume](#attach-或-resume-没有产生新输出) |
| `SessionConflictError`，或对话 WS 关闭码 4009 | [会话冲突](#会话冲突) |
| 工具已执行，平台侧看不到结果；日志出现 outbox 告警 | [工具结果回报](#工具结果回报失败与-outbox) |
| 写工具等了很久，最后以「执行确认已超时」失败 | [审批等待与超时](#工具等待审批后超时失败) |
| `session.approve()` / `deny()` 返回 `False` | [裁决返回 False](#approve-deny-返回-false) |
| Worker 任务里的写工具没有等待审批就直接失败 | [Worker 审批通道](#worker-中写工具直接失败) |
| `read_file` / `write_file` / `search` 报 `Path escapes sandbox` | [路径越界](#文件与搜索工具报路径越界) |
| `shell_exec` 报 `Command not in whitelist` 或 `Command timed out after 30s` | [Shell 命令](#shell-命令被拒绝或超时) |
| `task_output` / `task_stop` 找不到进程句柄 | [后台进程](#后台进程句柄失效) |
| stdio MCP server 拉不起来 | [stdio MCP](#stdio-mcp-启动失败) |
| `taiyiagent-worker` 启动后立刻退出，退出码 2 | [Worker 启动即退出](#worker-启动即退出) |
| Worker 报 `AuthenticationError: Persistent credentials were rejected` | [persistentToken 凭证](#persistenttoken-凭证失效) |
| 平台已派单，Worker 没有执行日志 | [任务未执行](#任务已派发但未执行) |
| 任务本地已结束，状态停在 `report_unknown` | [状态未回报](#任务状态停在-report-unknown) |
| 停止 Worker 时在途任务被回报为 cancelled | [停止时任务被取消](#停止时在途任务被取消) |
| `/health` 返回 200，但平台显示 Worker 离线 | [健康检查](#健康检查返回-200-但不接任务) |
| 同一 workerId 的任务重复执行或互相踢下线 | [多实例](#同一-workerid-多个实例) |
| `LicenseExpiredError`，或对话流以关闭码 4003 结束 | [授权到期](#licenseexpirederror-或对话被-4003-关闭) |
| `LicenseTerminalLimitError`，Worker 不再重连 | [终端数超限](#licenseterminallimiterror-协同连接停止重连) |
| REST 403，但不确定是不是授权问题 | [REST 403](#rest-403-但无法确定是否授权问题) |

## 排查前的准备

先做三件事，后面的每一条排查都会用到。

**1. 打开 SDK 的日志。** SDK 不配置全局 logging，所有日志走 `taiyiagent` 命名空间，需要使用方显式开启。最省事的方式是输出 JSON 行：

```python
from taiyiagent import setup_json_logging

setup_json_logging("DEBUG")  # 输出到 stdout，每行一个 JSON 对象
```

每条日志固定包含 `timestamp`（UTC）、`level`、`logger`、`message`，记录带异常时多一个 `exception` 字段；会话相关的记录会附带 `session_id`、`run_id`，工具相关记录附带 `tool_name`。`taiyiagent-worker` 命令行已经内置了这一步，通过环境变量控制级别：

```bash
LOG_LEVEL=DEBUG taiyiagent-worker --config worker.yml
```

`LOG_LEVEL` 取值必须是 `DEBUG`、`INFO`、`WARNING`、`ERROR`、`CRITICAL` 之一（不区分大小写），否则进程以退出码 2 结束，并在 stderr 打印 `Worker failed: Unsupported LOG_LEVEL: ...`。想保留自己熟悉的文本日志格式，可以在 `taiyiagent` logger 上挂 `RedactingFormatter`，细节见[可观测性](/observability#日志)。

**2. 按异常类型和结构化字段判断，不要按错误文本判断。**

```python
from taiyiagent import ApiError, LicenseError
from taiyiagent.transport import StreamClosedError

try:
    ...
except LicenseError as exc:  # 授权硬限制，不要重试
    print(exc.code, exc.detail)
except StreamClosedError as exc:  # 对话 WS 被服务端关闭
    print(exc.close_code)
except ApiError as exc:
    print(exc.status_code, exc.detail_code, exc.method, exc.path)
```

- `ApiError.status_code` 是 HTTP 状态码；`detail` 是响应体的 `detail`（可能是字符串或对象）；`detail_code` 在 `detail` 是对象时取其中的 `code`；`error_code` 是响应头 `x-taiyiflow-error-code`。
- `StreamClosedError.close_code` 是对话 WS 的关闭码，含义见[传输协议参考](/protocol#关闭码)。
- `LicenseError.code` 为 `license_expired` 或 `license_terminal_limit`。

**3. 记下 `session_id` / `run_id` / `task_id`。** 这三个标识是 SDK 日志与平台侧记录对账的唯一线索。平台是任务、检查点与结果的权威，很多问题的最终判定都要回到平台侧状态。

日志与异常消息默认脱敏 `__TOKEN__=`、`Authorization: Bearer/Basic`、`api_key` / `access_token` / `persistent_token` / `result_token` 的键值（含 JSON 写法）以及 URL 中的 `user:password@`。排查凭证问题时不要为了「看到完整值」绕过脱敏，脱敏后的文本足以判断是哪一个凭证出了问题。

## 一、连接与鉴权

### REST 401：凭证错误、登录页与登录重定向

**现象**：`ApiError(status_code=401)`。`detail` 可能是网关或后端返回的原文，也可能是 SDK 自己生成的两种文案之一：

- `凭证已失效（网关返回登录页），请更新凭证或检查 persistentToken 换牌配置`
- `凭证已失效（网关重定向至登录页），请更新凭证或检查 persistentToken 换牌配置`

**可能原因**：

1. API Key 或 JWT 本身错误、过期或被吊销。
2. 经网关访问时，凭证已失效，但网关不返回 401，而是返回 200 的登录页 HTML，或返回指向登录页的 301/302/303/307/308。
3. 配置了换牌回调，但回调没有真正刷新令牌。

**SDK 的判定规则**（`RestClient` 对每个请求最多重试一次）：

```mermaid
flowchart TD
    A["收到 REST 响应"] --> B{"3xx 且 Location 路径命中登录路径片段?"}
    B -->|是| D["视同 401"]
    B -->|否| C{"JSON 调用的 2xx 响应体不是 JSON 对象或数组?"}
    C -->|是| D
    C -->|否| E{"状态码是 401?"}
    E -->|是| F
    D --> F{"配置了换牌回调且尚未重试?"}
    F -->|是| G["调用换牌回调，用新令牌重试一次"]
    G --> A
    F -->|否| H["抛出 ApiError，status_code 为 401"]
    E -->|否| I["按原状态码返回或抛出 ApiError"]
```

几个容易误判的边界：

- 登录路径片段默认只有 `/login`，按「`Location` 的路径转小写后是否包含该片段」匹配，因此 `/sso/login`、`/login.html` 都算命中，`/sso/auth` 不算。
- 只有 JSON 调用（`get` / `post` / `patch` / `delete` 等）会把非 JSON 的 2xx 响应体当作登录页；`get_bytes` 这类下载调用只判定登录重定向。空响应体不算登录页。
- 指向其他路径的 3xx（例如后端对缺少尾斜杠的路径返回 307 规范化）不触发换牌，按原始状态码抛 `ApiError`。
- 匿名调用（如读取 `/api/v1/config`）不换牌。

**排查步骤**：

```python
from taiyiagent import ApiError

try:
    await agent.session_api.create_session_id()
except ApiError as exc:
    print(exc.status_code, exc.detail)  # 401 与上面两种文案说明是登录面
```

1. `detail` 是 SDK 的两种文案之一：说明命中了登录页或登录重定向，且换牌后仍然如此，或者根本没有配置换牌回调。走第 2 步。
2. 直接使用 `TaiyiAgent` 时，换牌回调是构造参数 `on_unauthorized`（异步、无参数）；未配置则 SDK 遇到 401 直接抛错。确认回调确实更新了 `access_token` 回调所读取的令牌来源。
3. 使用 `DigitalWorker` 时，只有 `persistent_token` 认证形态支持自动换牌；`api_key` 与 `jwt` 形态遇到 401 直接失败。
4. 网关的登录页路径不含 `/login` 时，Worker 在 `worker.yml` 顶层配置 `login-path-patterns`（列表，声明即替换默认值）：

```yaml
login-path-patterns: [/sso/auth]
```

   代码方式对应 `DigitalWorker(login_path_patterns=[...])`。`TaiyiAgent` 构造时不传递该参数，因此直接使用 `TaiyiAgent` 时只能识别内置的 `/login`；这类网关下指向非 `/login` 登录页的重定向会表现为原始状态码的 `ApiError(301/302/...)`。

**处理方式**：静态凭证失效只能更换凭证并重启；动态令牌确认刷新链路；网关登录路径特殊时配置 `login-path-patterns`。

### 对话 WebSocket 建连失败或被关闭

**现象**：两类异常。

- `StreamConnectionError`：握手阶段失败（网络不通、TLS 失败、HTTP 升级被拒）。
- `StreamClosedError`：握手成功，首帧已发送，之后服务端以某个关闭码关闭连接。

**可能原因与处理**：握手失败先核对 `base_url`（SDK 把 `http(s)://` 映射为 `ws(s)://`，并在其后拼接 `/api/v1/run/{flow_id}/websocket`）与网络连通性。握手成功后被关闭时看 `close_code`：

| 关闭码 | 含义 | 处理 |
|--------|------|------|
| 4000 | WS 端点路径非法 | 核对 `base_url` 是否带多余路径段；`flow_id` 会被原样 URL 编码后进入路径 |
| 4001 | 鉴权失败 | 对话 WS 的鉴权只通过 `Authorization: Bearer` 头携带，令牌在每次连接时从 `access_token` 回调动态读取；若配置了 `credential_headers` 且其中含 `Authorization`，以它为准。核对这两个来源 |
| 4002 | 首帧超时或请求非法 | 首帧在建连后立即发送，超时在 SDK 侧不会发生；多半是首帧字段不合法，检查是否通过 `flow_adapter` 或直接构造 `ChatRequest` 改动了协议字段 |
| 4003 | 权限、配额、授权或模型 key 被拒 | 不会自动重试；若关闭原因包含授权文案，SDK 抛 `LicenseExpiredError`，否则抛 `StreamClosedError`。见[授权问题](#五、授权问题) |
| 4004 | Flow 不存在或不可用 | 核对 `flow_id`；未指定 `flow_id` 时 SDK 读取 `/api/v1/config` 的 `default_flow_id` |
| 4009 | 会话执行冲突 | 见[会话冲突](#会话冲突) |
| 1012 | 服务端重启或排空 | 可恢复的断线，不是错误。见[断线与恢复](#断线后没有自动恢复) |

以上 4000–4009 在任何恢复策略下都不会自动重试：它们表示同样的请求再发一次也不会成功。

### 协议选择与预期不符

**现象**：配置了 `stream_protocol="auto"`（默认值），实际使用的协议与服务端配置不一致；或者显式配置了 `websocket`，建连失败后直接报错而不是回退。

**原因**：`auto` 读取 `/api/v1/config` 的 `stream_protocol` 并缓存；读取失败或取值未知时回退到 WebSocket；只有在 `auto` 模式下，WebSocket **握手失败**（`StreamConnectionError`）才会改用 SSE，握手成功后被关闭不会回退。显式指定 `websocket` 或 `sse` 时不做任何回退。

**排查与处理**：

```python
config = await agent.get_service_config(refresh=True)
print(config.stream_protocol)  # 服务端声明的协议
print(await agent.protocol.resolve())  # SDK 实际将使用的协议
```

`stream_protocol` 需要从构造参数确认。回退只发生在建连阶段，同一次执行不会因为回退而被启动两次。

### 协同连接就绪超时

**现象**：`DigitalWorker.start()` 抛 `TimeoutError`，消息为 `Collaboration connection was not ready before timeout`，可能附带 `(last connection error: <异常类名> (HTTP <状态码>); check worker credentials)`。

**可能原因**：

- `execution.connect-timeout`（默认 15 秒）内没有收到平台的 `connection.ready`：网络不通、`base-url` 错误，或凭证被拒绝。
- 摘要中出现 `HTTP 401`/`403`：凭证问题，见上一节和[授权问题](#五、授权问题)。出现 `HTTP 5xx` 或没有状态码：平台或网关侧问题。

**排查步骤**：摘要为了不泄露凭证，只包含最外层异常类名和 HTTP 状态码。完整原因看同一时间段的日志，关键字是 `Collaboration connection failed` 与 `Collaboration connection error`（后者是平台通过 `connection.error` 事件主动拒绝，消息会脱敏后输出）。平台返回 `error_code="license_terminal_limit"` 时见[终端数超限](#licenseterminallimiterror-协同连接停止重连)。

**处理方式**：连接类错误核对网络与 `base-url`；凭证类错误核对 `auth.token-secret` 指向的环境变量是否存在且非空（缺失时启动会更早地以 `Secret is missing or blank: <变量名>` 失败）。

## 二、流中断与恢复

### 流空闲超时

**现象**：流在较长时间没有收到任何事件后以 `TimeoutError` 结束，会话落到 `ERROR`（MANUAL）或进入自动恢复（AUTO）。

**原因**：`stream_idle_timeout`（默认 1200 秒）是流级看门狗。每收到一个事件就重置计时；有工具正在执行时，看门狗改用工具周期，取「所有已注册工具的 `max_execution_time` 最大值 + 60 秒」与 31 分钟中的较大者；如果显式配置了 `tool_execution_timeout` 且更大，则以它为准。因此媒体理解、子任务这类长工具以及等待审批的工具不会触发空闲超时。

**排查步骤**：确认超时发生在「等待平台输出」阶段还是「工具执行」阶段。前者通常是服务端长时间没有推送任何事件（包括心跳）；后者检查自定义工具是否通过 `agent.register_tool(name, handler, max_execution_time=...)` 声明了足够的时长。

**处理方式**：自定义长时长工具声明 `max_execution_time`；确需放宽时调整 `stream_idle_timeout`（0 表示禁用空闲检查，但工具周期仍然生效）。Worker 对应 `execution.stream-idle-timeout` 与 `execution.tool-execution-timeout`。不要用调大超时来掩盖网络中断，网络中断应表现为连接错误而不是空闲超时。

### 断线后没有自动恢复

**现象**：连接中断后，`async for` 抛出异常，或者正常结束但 `session.state` 是 `DISCONNECTED`/`ERROR`/`PAUSED`/`SUSPENDED` 而不是 `DONE`。

**原因**：恢复策略默认是 `recovery_policy="manual"`。MANUAL 下，可恢复的断线（服务端排空 1012、attach 到冻结快照、网络冻结后的关闭）落 `DISCONNECTED` 并正常结束流；其他连接异常落 `ERROR` 并抛出。两者都等待调用方选择 `attach()` / `resume()` / `retry()`。

**排查步骤**：先看 `session.state`，再看日志中的恢复决策。若已配置 `auto` 仍未续跑，按下面的顺序核对：

1. 会话落 `PAUSED`：平台检查点带有 `requires_user_resume`，或本次暂停由用户发起，必须由用户显式 `resume()`。
2. 会话落 `SUSPENDED`：运行在等待外部工具结果（`waiting` 检查点），平台收到回填结果后会驱动恢复，SDK 不会也不应主动启动。
3. 抛 `RecoveryError("Automatic recovery is unsafe after report failure")`：本次执行中有工具结果回报失败且未能写入 Outbox，自动恢复被标记为不安全，避免重复副作用。先解决回报问题（见[工具结果回报](#工具结果回报失败与-outbox)）。
4. 抛 `RecoveryError("Recovery attempts exhausted")`：每轮对账都没有得到可执行的结论（平台不可达、状态未知、检查点租约被其他恢复持有）。默认只尝试 2 轮（`recovery_max_attempts`），退避 0.5 秒起、上限 5 秒（`recovery_min_backoff` / `recovery_max_backoff`）。平台短时抖动时可以适当调大尝试次数与上限。
5. 抛 `RecoveryError("Server execution is no longer safely recoverable")`：执行已丢失，但本次执行期间观察到过工具调用，或检查点带有不确定副作用的调用，SDK 不会自动重跑。
6. 抛 `RecoveryError("Resume stream establishment timed out after 60s")`：resume/attach 建流后 `resume_establish_timeout`（默认 60 秒，0 禁用）内没有收到首个事件。

**处理方式**：恢复的决策顺序与守卫条件见[执行控制与恢复](/execution-control#manual-与-auto)。需要人工接管时，先用 `agent.execution.list_resumable(flow_id, session_id)` 和 `agent.session_api.get(flow_id, session_id)` 查看平台侧事实，再选择入口。

### attach 或 resume 没有产生新输出

**现象**：`await session.attach()` 返回的流很快结束；`await session.resume()` 抛 `RecoveryError("No resumable checkpoint found")`、`RecoveryError("No run or checkpoint is available to resume")` 或 `RecoveryError("No run is available to attach")`。

**原因**：`attach` 与 `resume` 都不创建新执行。`attach` 只是重新订阅原 run 的事件，run 已经结束就没有事件可收；`resume` 需要平台存在状态为 `ready` 或 `paused` 的检查点，`waiting` 状态的检查点不能由客户端续跑。两者都要求会话处于 `paused` / `suspended` / `disconnected` / `error` 之一（`resume(checkpoint)` 额外允许 `idle`）。

**排查与处理**：

```python
flow_id = await agent.resolve_flow_id()
checkpoints = await agent.execution.list_resumable(flow_id, session.session_id)
print([(item.id, item.status) for item in checkpoints])
status = await agent.session_api.get(flow_id, session.session_id)
print(status.get("run_status"), status.get("executing"))
```

- 有可用检查点：`await session.resume(checkpoint)`。
- 没有 run 可续：需要续做用 `await session.retry()`，重放原输入用 `await session.repeat()`；两者都创建新 run。
- 不要用 `session.chat()` 重发原输入来「修复」，这会创建新 run 并可能重复工具副作用。

### 会话冲突

**现象**：`SessionConflictError`，或 `StreamClosedError(close_code=4009)`。常见消息：

- `Session ID is already registered: ...`：同一个 `session_id` 被两个 `AgentSession` 对象使用。
- `Maximum number of sessions reached: 100`：超过 `max_sessions`（默认 100）。
- `Maximum concurrent executing sessions reached: N`：并发执行数达到 `max_session_concurrency`；未配置时取服务端 `/api/v1/config` 的 `client_max_session_concurrency`（缺省 3，`0` 表示禁止新对话）。
- `Resume lease is already held for checkpoint ...`：同一检查点正在被另一个恢复流程使用。
- `Session cannot start a new run: ...` / `Session cannot be recovered: ...` / `Session cannot be paused: ...`：当前状态不允许该操作，消息中给出了实际状态。

**原因**：SDK 在进程内保证一个 `session_id` 只有一个 `AgentSession`、一个检查点同一时刻只有一个恢复者；平台保证一个会话同一时刻只有一个活跃 run（4009）。

**处理方式**：并行任务使用不同的会话；同一个会话的恢复与人工重试不要并发进行；并发上限不足时调整 `max_session_concurrency` 或服务端配置。4009 表示平台上该会话已有活跃执行，先用 `attach()` 对账，不要直接 `retry()`。

### 工具结果回报失败与 Outbox

**现象**：

- 事件流抛出 `ToolExecutionError("Failed to report tool result for call ...")`，或流 Hook 的 `on_error` 收到它。
- Worker 日志出现 outbox 相关告警，`WorkerHook.on_event` 收到 `outbox` 类的 `flush_failed` 事件。
- `agent.outbox.list_all()` 中持续有待补传记录，或出现 `dead_letter` 状态的记录。

**原因**：工具结果只通过 `POST /api/v1/agents/client/call/result` 回报，不经对话 WS。回报失败时 SDK 的处理按错误类型区分：

| 回报错误 | 处理 |
|----------|------|
| 网络错误、HTTP 401/403/408/429、5xx | 写入 Outbox，按指数退避（上限 300 秒）补传 |
| HTTP 400 且 `detail_code` 为 `tool_call_paused` 或 `tool_call_cancelled` | 平台已作废该调用（用户暂停或已取消），丢弃记录，不再补传 |
| 其他 4xx（请求本身有缺陷） | 转为死信，不重试 |
| 同一调用已有内容不同的终态记录 | 抛 `ReportConflictError`，以平台记录为准 |

Outbox 的容量限制默认为 1000 条、单条 1 MiB、总容量 16 MiB、单条最多重试 32 次，超出时抛 `OutboxError`（`Outbox bounds exceeded`、`Outbox entry exceeds max-entry-bytes`）。未配置 `state_dir` 时 Outbox 只在内存中，进程重启后未补传的记录会丢失；需要跨重启补传时配置 `state_dir`（Worker 为 `state-dir`）。

**处理方式**：

- 回报失败后不要重跑工具。记录仍在 Outbox 中，连接恢复后 `attach()`、Worker 重连就绪时都会自动补传。
- 死信由 `agent.reconcile_dead_letters()` 对照平台的工具调用记录处理：平台已收到、已冻结或已取消的记录被删除，状态未知的记录保留且永不重发。Worker 在每次连接就绪时自动执行这一步。
- Outbox 持续打满说明回报链路长期不可用，先修连接与凭证，再处理积压。
- `ReportConflictError` 表示平台已有不同的终态，不要删除本地记录后重发。

## 三、工具与审批

### 工具等待审批后超时失败

**现象**：默认权限策略 `CONFIRM` 下，写类工具（如 `write_file`）的事件已经收到，但工具迟迟不执行；约 5 分钟后模型的回复中提到「执行确认已超时」，工具以失败结束。调用方不会收到异常。

**原因**：`CONFIRM` 策略对写操作返回 `ASK`，工具调用在会话级登记等待裁决，直到 `session.approve(call_id)` / `session.deny(call_id)` 或等待超过 `permission_timeout`（默认 300 秒，`0` 表示永不超时）。超时按**拒绝**处理：工具得到一个失败结果，错误文本是固定的超时说明，随后照常回报平台，模型据此改用其他方案。

```text
工具 write_file 的执行确认已超时（等待用户确认超过 300 秒），用户未及时响应。请尝试其他不需要用户确认的方案，或在用户在线时重新尝试。
```

`ApprovalTimeoutError` 虽然在包根导出，但当前没有任何代码路径抛出它，不要用 `except ApprovalTimeoutError` 来捕捉超时。

**排查步骤**：确认事件流是否有消费者在处理工具事件。SDK 在把工具事件交给消费者之前就登记了审批请求，因此读到 `client_tool` / `mcp_tool` / `built_in` 事件后立即裁决一定有效：

```python
from taiyiagent import EventType

async for event in session.chat("把结果写入 notes.md"):
    if event.message_text is not None:
        print(event.message_text, end="")
    elif event.event in {EventType.CLIENT_TOOL, EventType.MCP_TOOL, EventType.BUILT_IN}:
        call_id = event.data["function"]["id"]
        session.approve(call_id)  # 或 session.deny(call_id, "原因")
```

等待审批期间流保持打开，看门狗使用工具周期，不会因等待而触发空闲超时。

**处理方式**：需要人工确认的场景实现审批交互；无人值守场景显式选择 `permission_policy="auto"` 或通过 `permission_settings` 配置规则，而不是全局放开。权限策略的细节见[钩子与权限审批](/hooks#权限判定)。

### approve / deny 返回 False

**现象**：`session.approve(call_id)` 或 `session.deny(call_id)` 返回 `False`。

**原因**：`call_id` 不在待审批集合中——拼写错误、该调用已被裁决过（重复回执）、等待已超时，或者会话已经被暂停、取消、中断（此时所有待审批项一并拒绝）。`False` 表示回执无效，不表示「拒绝成功」。

**处理方式**：`call_id` 从工具事件的 `data["function"]["id"]` 读取，不要自行拼接；每个调用只裁决一次。需要知道当前有哪些待审批项时，注册 `PermissionHook` 观察每次判定。

### Worker 中写工具直接失败

**现象**：Worker 任务中的写工具没有等待审批，直接以失败结束。模型看到的错误文本通常是以下之一：

- `Permission check failed: Platform approval is unavailable; configure a platform-backed approval handler`
- `Permission check failed: Local approval callback is not configured`
- `Permission check failed: Local approval decisions require a platform approval audit`
- `Permission check failed: Approval handler must return ALLOW or DENY`
- `Permission check failed: Permission policy evaluation timed out after 30s`

**原因**：Worker 的审批通道默认是平台通道，但无论哪种通道，策略返回 `ASK` 后都必须有人给出最终裁决。平台通道下没有配置审批处理器时，只要平台支持挂起（`feature_flags.support_suspend` 为 true），Worker 会把这次调用挂起并出现在桌面端审批面板，而不是报错；只有在平台不支持挂起、本地通道缺少审计适配器、或处理器又返回 `ASK` 时，才会让写工具失败关闭。

**处理方式**：想让后台助理的操作交给人在桌面端审批时，不需要额外配置，确认平台 `/api/v1/config` 返回 `feature_flags.support_suspend: true` 即可；需要自建审批流程时，按[数字员工](/digital-worker#审批通道)配置 `extensions.approval-handler`（实现 `PermissionHook`，内部对接平台审批）；`approval.channel=local` 时还必须同时配置 `extensions.approval-audit`。自定义的策略实现必须在 30 秒内返回，否则同样失败关闭。

### 文件与搜索工具报路径越界

**现象**：`read_file` / `write_file` / `list_files` / 搜索工具返回失败，错误文本包含 `Path escapes sandbox: <路径>`；`shell_exec` 的 `cwd` 报 `Working directory escapes the shell sandbox`。

**原因**：文件与搜索工具只能访问**会话工作区**——`workspace` 根目录下按 `flow_id` 与 `session_id` 派生的一个子目录，不是配置的 `workspace` 根目录本身。路径经过符号链接解析后必须仍在该子目录内。这是安全边界，不是缺陷。

**排查与处理**：用 `agent.workspace_for(flow_id, session_id)` 查询当前会话的实际目录，把需要读写的文件放到那里。工作区不是操作系统沙盒，部署时仍应使用低权限用户与进程隔离。更多规则见[插件与工具](/plugins#文件工具)。

### Shell 命令被拒绝或超时

**现象**：`shell_exec` 返回 `Command not in whitelist: <命令>`，或 `Command timed out after 30s`；AUTO 策略下高危命令被守卫拒绝。

**原因**：

- `allowed_shell_commands` 默认为空，任何命令都不放行。
- 单条命令的执行时间超过 `shell_command_timeout`（默认 30 秒；Worker 为 `tools.shell.command-timeout`）。
- SDK 不使用 `shell=True`，命令按参数数组执行，管道、重定向、变量展开等 shell 语法不会被解释。确需 shell 语法时显式把 `sh` / `-c` 放进命令与白名单，并自行承担审计责任。

**处理方式**：把需要的命令名加入白名单；长命令改为后台进程工具（`shell_exec` 的后台模式配合 `task_output`），或调大超时。AUTO 策略的守卫规则见[钩子与权限审批](/hooks#shell-命令的静态分析与-auto-守卫)。

### 后台进程句柄失效

**现象**：`task_output` / `task_stop` 返回找不到句柄。

**原因**：后台进程句柄是 SDK 进程内的私有标识，不是平台 taskId，也不是操作系统 PID。进程重启后旧句柄不再有效。会话被取消、`session.aclose()` 以及 Agent / Worker 关闭都会停止对应的后台进程；一次运行到达终态（如 `DONE`）不会停止。

**处理方式**：重启后重新创建任务。不要根据旧 PID 手动 `kill`，停止操作只针对当前进程内注册表里的进程树。

### stdio MCP 启动失败

**现象**：工具调用返回 `ConfigurationError: Stdio MCP command is not allowed`、`Stdio MCP environment variable is not allowed`，或 `McpError: Unable to start MCP stdio process`。

**原因**：stdio MCP 的命令与环境变量默认全部拒绝，必须在 `StdioMcpPolicy` 中显式放行；进程的工作目录限定在会话工作区内；配置按参数数组解析，不经过 shell。

**处理方式**：按 [MCP 接入](/mcp)配置放行清单。敏感环境变量不会写入日志或持久化，排查时不要试图从日志里找密钥。

## 四、Worker

### Worker 启动即退出

**现象**：`taiyiagent-worker` 启动后很快退出，退出码 2。

**可能原因**（按日志区分）：

| 日志或输出 | 原因 |
|------------|------|
| stderr 打印 `Worker failed: Unsupported LOG_LEVEL: ...` | `LOG_LEVEL` 取值非法 |
| `Worker failed: Secret is missing or blank: <变量名>` | `auth.token-secret` 或 `principal-credential-secret` 指向的环境变量不存在或为空 |
| `Worker failed: auth.secrets-file ...: <路径>` | 凭证文件不存在、不是合法 JSON、缺少 `token`，或与 `token-secret` / `principal-credential-secret` 同时配置；报错只含路径，不含文件内容 |
| `Worker failed: extensions.identity-validator is required` | `worker.yml` 没有配置身份校验扩展 |
| `Worker failed: Invalid worker configuration` 及后续细节 | YAML 结构或取值不合法 |
| `Worker failed: timed out connecting to the platform` | 连接就绪超时，见[协同连接就绪超时](#协同连接就绪超时) |
| `AuthenticationError: Persistent credentials were rejected (HTTP 401)` | 凭证被拒绝，见下一节 |

启动阶段收到 SIGTERM 时进程以退出码 0 正常结束，属于正常行为。

**处理方式**：Worker 的日志是 stdout 上的 JSON 行，先看 `message` 与 `exception` 字段。`extensions.*` 的取值是 `模块路径:对象或类`（也支持 `模块路径.类名`），SDK 会实例化类并检查所需方法存在，不存在时报 `Extension ... does not provide ...()`。

### persistentToken 凭证失效

**现象**：`AuthenticationError`，消息为下列之一：

- `Persistent credentials were rejected (HTTP 400|401|403|410)`：平台明确拒绝了持久令牌。`sso_ticket` 形态的实例没有可回退的票据，此时消息为「助理登录凭证已失效，请在桌面端重新导出部署配置 (HTTP <状态码>)」，重新导出部署配置即可。
- `Persistent credential exchange failed (HTTP <状态码>)` 或 `Persistent credential exchange failed (<异常类名>)`：换牌接口返回了其他错误，或网络、TLS 层失败。
- `凭证已失效（网关返回登录页）…`：换牌接口被网关的登录页拦截。

**原因与处理**：

- **先核对 `device_id`**：换牌签名由 `device_id` 与盐值计算，平台只接受签发持久令牌时绑定的设备 ID。确认 `auth.device-id`（未配置时取顶层 `device-id`）与签发时绑定的值完全一致；持久令牌签发后不能改用其他设备 ID，换设备需重新签发。
- 第一种情况下 SDK 会清空本地加密凭证存储（`auth.credential-file`），需要重新获取 `persistentToken` 并更新环境变量后重启。注意 `persistentToken` 是一次性轮换的：如果新令牌已经写入凭证文件而旧的环境变量被再次使用，同样会被拒绝。
- 后两种情况本地凭证保留，恢复网络或网关后重启即可；网关登录页路径不是 `/login` 时配置 `login-path-patterns`。
- 换牌接口位于身份服务的 `/xeai` 下（`/xeai/sso/salt`、`/xeai/sso`）。`auth-base-url` 须写到 `/xeai`（如 `https://gateway.example.com/xeai`），SDK 只在其后拼接 `/sso/salt` 等路径，`/xeai` 挂在任意上级目录均可；未配置时使用 `base-url` 源站下的 `/xeai`。

Worker 运行期间 REST 调用遇到 401 时，`persistent_token` 形态会自动换牌一次并重试；`api_key` / `jwt` 形态不支持换牌，401 直接失败。

### 任务已派发但未执行

**现象**：平台侧任务处于已派发状态，Worker 没有对应的执行日志，`WorkerHook.on_task_start` 未被调用。

**可能原因**（按概率排序）：

1. **running 回报失败**。任务必须先成功回报 `running` 才会执行；回报失败时任务不执行，本地状态为 `report_unknown`。看日志中是否有回报异常。
2. **Worker 处于暂停或离线**。显式 `await worker.pause()` 后，重连不会自动恢复接单，必须 `await worker.resume()`。健康检查的 `state` 字段为 `paused` 或 `offline` 时即属此类。
3. **并发已满**。`concurrency`（默认 3）个任务正在执行时，新任务在有界队列中等待（队列容量 128），超过后任务被拒绝受理。
4. **同一 Flow 与会话串行**。默认路由下，同一 `flow_id` + `session_id` 的任务按顺序执行，前一个未结束后一个不会开始。
5. **重连对账不重放**。重连后平台补发的任务快照若状态为 `dispatched` / `acknowledged` / `running` / `pending`，SDK 只登记状态，不重新执行——因为无法判断原执行是否已经产生副作用。只有平台明确以 `pending` 状态重新派发且未被取消的任务才会执行。
6. **任务类型没有处理器**。非默认路由的任务类型需要配置 `extensions.task-handler`，否则执行时报 `No worker task handler is configured for <task_kind>`。

**排查步骤**：

```bash
curl -s http://127.0.0.1:8080/health
# {"status":"ok","state":"busy","connected":true,"active_tasks":3,"outbox_pending":0,"last_heartbeat_at":"..."}
```

结合 `WorkerHook.on_event` 的 `task` 类事件（`started` / `finished`）与平台侧任务状态对照。

### 任务状态停在 report_unknown

**现象**：`worker.task_state(task)` 返回 `report_unknown`，任务的终态没有出现在平台上。

**原因**：终态（success / failed / timeout / cancelled）回报失败时，本地状态置为 `report_unknown`，待回报的内容保留在内存中。不要通过重跑任务来修复，重跑会产生重复副作用。

**处理方式**：Worker 每次连接就绪时自动重试所有 `report_unknown` 的终态回报；长期未决时人工核对平台侧任务记录后处置。`cancelled` 的终态确认走协同 WS 的 `task.status`（REST 对 cancelled 返回 422），协同连接不可用时同样进入 `report_unknown`，连接恢复后补报。

### 停止时在途任务被取消

**现象**：发送 SIGTERM 后，部分在途任务在平台上被标记为 `cancelled`，日志出现 `Worker drain timed out`。

**原因**：停止时 Worker 先把任务从本地分离（平台侧保持 `running`，重启后可重新接管），再等待在途任务最多 `drain-timeout`（默认 30 秒）；超过时限仍未结束的任务被取消本地执行，并按取消回报。

**处理方式**：容器的 `stop_grace_period` 与 systemd 的 `TimeoutStopSec` 必须大于 drain 超时加上终态回报所需的时间；长任务场景相应调大两层配置。被分离的任务在 Worker 重启后通过 attach/resume 继续，不需要人工重派。

### 健康检查返回 200 但不接任务

**现象**：`/health` 返回 200，平台显示 Worker 离线或不派单。

**原因**：`/health` 对任何 `GET /health` 请求都返回 200，它表示进程存活；是否可接任务要看响应体：

| 字段 | 含义 |
|------|------|
| `status` | `ok` 表示协同连接已建立；`degraded` 表示未建立；`stopping` 表示正在停止 |
| `state` | `online` / `busy` / `paused` / `offline` |
| `connected` | 协同 WS 当前是否连通 |
| `active_tasks` | 正在执行的任务数 |
| `outbox_pending` | 待补传的工具结果数（未配置 `state-dir` 时恒为 0） |
| `last_heartbeat_at` | 最近一次收到平台入站消息的时间 |

**处理方式**：就绪探针应检查 `status` 是否为 `ok`，而不是只看 HTTP 状态码。`status=degraded` 按[协同连接就绪超时](#协同连接就绪超时)排查；`state=paused` 时调用 `worker.resume()`。健康检查端口由 `health_check.port` 启用，默认关闭，默认只监听 `127.0.0.1`。

### 同一 workerId 多个实例

**现象**：任务重复执行，或日志中反复出现 `connection.kicked`、`WorkerHook.on_event` 收到 `connection` 类的 `kicked` 事件。

**原因**：同一个 workerId 只允许一个实例在线。SDK 不提供选主或 fencing 机制，平台会让新连接踢掉旧连接。

**处理方式**：部署层保证单实例：systemd 每个 workerId 一个模板单元；Kubernetes 使用单副本的 StatefulSet，或 Deployment `replicas=1` 配合 `Recreate` 更新策略。收到 `kicked` 后 Worker 进入离线状态，由 `connection.kicked` 的 `reason` 区分原因；若使用 `tyac-` 接入凭证且原因是凭证失效，会额外通过 `WorkerHook.on_error("credential", ...)` 通知，此时需要更换凭证并重启。

## 五、授权问题

### LicenseExpiredError 或对话被 4003 关闭

**现象**：新对话失败，异常为 `LicenseExpiredError`（`code="license_expired"`）；或 `StreamClosedError(close_code=4003)`。Worker 启动时 `WorkerHook.on_error("license", LicenseExpiredError(...))` 收到到期预警。

**原因**：平台授权到期（含宽限期耗尽）或尚未生效。SDK 通过三种信号识别：REST run/SSE 入口返回 403 且 `detail` 精确等于后端的授权守卫文案；对话流 `error` 事件的 `data.type` 为 `license_expired`；关闭码 4003 的关闭原因中包含授权文案。授权拒绝属于硬限制：不重试、不换牌、不自动恢复。

**排查步骤**：`/config` 与 `/version` 不受授权阻断，可以直接读取：

```python
config = await agent.get_service_config(refresh=True)
summary = config.license()
if summary is not None:
    print(summary.start_time, summary.end_time, summary.expired, summary.licensed)
version = await agent.probes.version()
print(version.get("support"), version.get("end"))
```

**处理方式**：联系平台方续购或核对授权开始时间。授权到期只拦截新执行的入口，在途执行的 attach/resume、执行控制与结果回报不受影响。到期时平台可能在回答末尾追加警示文本，SDK 按普通文本透传。

### LicenseTerminalLimitError：协同连接停止重连

**现象**：Worker 的协同连接被平台以 `connection.error` 拒绝，`error_code="license_terminal_limit"`，`WorkerHook.on_error` 收到 `LicenseTerminalLimitError`，之后 Worker 不再重连并进入离线。

**原因**：在线终端数超过全局上限（授权用户数上限 × 3）。SDK 主动停止重连，避免持续冲击平台。

**处理方式**：减少在线终端连接或扩容授权，然后重新启动 Worker。终端上限可以在 `/config` 的 license 摘要 `terminal_limit` 字段中查看。

### REST 403 但无法确定是否授权问题

**现象**：run/SSE 入口抛 `ApiError(status_code=403)`，`detail` 是一段中文文案。

**原因**：后端该入口的 403 没有结构化 `code`。SDK 只把 `detail` 精确等于「产品服务授权已到期，请联系厂商购买授权」或「产品服务授权尚未生效，请核对授权开始时间」的 403 归一为 `LicenseExpiredError`，其余 403 保持 `ApiError`。所有 403 都不会被自动重试。

**处理方式**：先按上一节用 `/config` 的 license 摘要预检授权状态；排除授权问题后再核对账号权限、配额与模型 key。

## 仍无法定位时

收集以下信息后向平台方或 SDK 维护方反馈（注意脱敏）：

- SDK 版本（`taiyiagent.__version__`）、Python 版本、操作系统。
- 异常类型与完整 traceback（默认已脱敏），以及 `session_id` / `run_id` / `task_id`。
- `LOG_LEVEL=DEBUG` 下对应时间段的 JSON 日志。
- 平台侧对应时间的 run 状态、检查点列表与工具调用记录。

## 相关文档

- [传输协议参考](/protocol)：关闭码、REST 错误结构、登录重定向判定
- [执行控制与恢复](/execution-control)：恢复决策顺序、Outbox 语义、授权硬限制
- [钩子与权限审批](/hooks)：权限策略、ASK 审批、Shell 守卫
- [数字员工](/digital-worker)：任务生命周期、重连对账、`worker.yml` 配置参考
- [可观测性](/observability)：日志、Worker 事件回调、OpenTelemetry
- [构建与部署](/deployment)：健康检查、信号处理、单实例约束、网关校验链
