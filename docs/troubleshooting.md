# 故障排查

按六类问题组织：连接、审批、恢复、工具、Worker、授权。每项包含症状、可能原因、诊断与处置。排查前先确认三件事：

1. 异常类型与结构化字段（`ApiError.status_code` / `detail_code`、`LicenseError.code`、WS 关闭码），不要按本地化错误文本判断。
2. 日志中的 `session_id` / `run_id` / `task_id`，用于与平台侧记录对照。
3. 当前是离线测试环境还是真实平台；离线假服务通过不代表真实链路正常，见[质量验证与验收](verification.md)。

日志与异常默认脱敏 `__TOKEN__`、`Authorization: Bearer/Basic`、`api_key` / `access_token` / `persistent_token` 键值（含 JSON 形式）与 URL userinfo；诊断时不要为「看全 URL」关闭脱敏。

## 一、连接问题

### WS 建连即被关闭（4000–4009）

**症状**：`StreamClosedError`，携带关闭码。

| 关闭码 | 含义 | 处置 |
|--------|------|------|
| 4000 | WS 端点路径非法 | 核对 `base_url` 是否含多余路径段；flow_id 是否正确 URL 编码 |
| 4001 | 鉴权失败 | 核对 API Key / access token；见下文 401 条目 |
| 4002 | 首帧超时或请求非法 | 建连后 10 秒内必须发首帧；检查网络延迟与首帧字段（用契约 fixture 对照出站 JSON） |
| 4003 | 权限、配额、license 或模型 key 拒绝 | 不可自动重试；见[授权问题](#六-授权问题) |
| 4004 | Flow 不存在或不可用 | 核对 flow_id；省略 flow_id 时检查 `/api/v1/config` 的默认 Flow |
| 4009 | 会话执行冲突 | 同一 session 已有活跃 run；见下文会话冲突条目 |

**诊断**：`StreamClosedError.close_code`；平台侧网关/服务日志按时间对照。

### 协同连接就绪超时

**症状**：`Collaboration connection was not ready before timeout`，可能带 `(last connection error: <摘要>; check worker credentials)`。

**可能原因**：平台在 `execution.connect-timeout`（默认 15 秒）内不可达；凭证无效被网关拒绝（摘要中的 HTTP 状态码可区分 401 与 5xx）。

**处置**：摘要只有异常类名与状态码，完整原因看同时间段的工作进程日志；401/403 核对凭证，连接类错误核对网络与 `base_url`。

### REST 401 / 令牌失效

**症状**：`AuthenticationError` 或 `ApiError(status_code=401)`。

**可能原因**：API Key 错误或被吊销；JWT 过期；经 Dashserv 网关时调用身份校验失败（consumer 不存在/禁用、XEAI 开关关闭、关联应用禁用等，均返回 401「服务账号或关联应用无效」）。

**诊断与处置**：
- 直连：核对密钥来源（环境变量名是否正确、值是否带引号/换行）。
- 动态令牌：确认 `access_token` 回调返回最新值；SDK 对 401 只触发一次 `on_unauthorized` 换牌重试，回调必须真正刷新令牌。
- 网关：按 [部署文档的 Dashserv 校验链](deployment.md#dashserv-服务融合网关)逐环检查；注意「网关不可达」表现为服务不可用异常而非 401，两者不要混淆。
- `ApiError(401)` 且 detail 为「凭证已失效（网关返回登录页）」或「凭证已失效（网关重定向至登录页）」：网关对失效凭证返回了 200 的登录页（或其他非 JSON 对象/数组的响应体），或返回了 `Location` 指向登录路径的 301/302/303/307/308，而非 401；SDK 已按 401 处理并触发过一次换牌重试。检查 `persistentToken` 是否已被拒绝、换牌配置是否正确；网关的登录路径不是默认的 `/login` 时（例如 `/sso/auth`），在 `worker.yml` 顶层配置 `login-path-patterns`，否则这类重定向只会表现为原始状态码的 `ApiError`。指向其他路径的 3xx（如后端自身的 307 斜杠规范化）不属于登录面，不触发换牌。协议口径见[传输协议参考](protocol.md#rest-与错误)。

### AUTO 协议下行为与预期不符

**症状**：期望 WS 实际走了 SSE，或反之。

**原因**：`stream_protocol=AUTO` 读取 `/api/v1/config` 的 `stream_protocol`；显式配置优先于服务端。WS 建连失败按配置回退 SSE。

**诊断**：`await agent.get_service_config()` 查看服务端协议；确认构造参数没有显式指定。回退不会在活跃执行中重复启动执行——若观察到重复副作用，保留 `session_id`/`run_id` 报告问题。

### 流长时间无事件后断开

**症状**：流空闲约 20 分钟后报错关闭。

**原因**：`stream_idle_timeout` 看门狗（默认 1200 秒）。长时长工具（媒体理解 29/59 分钟、子任务 1 小时）执行期按注册工具最大时长自动放宽，不会误判。

**处置**：自定义长时长工具在注册时声明 `max_execution_time`；确需放宽时两层配置 `stream_idle_timeout`（0 禁用），不要为掩盖网络问题盲目调大。

## 二、审批问题

### 写工具一直等待，最后 ApprovalTimeoutError

**症状**：工具停在 ASK 等待，超时后失败结果回报平台。

**原因**：默认 `permission_policy=CONFIRM` 下写操作需要裁决，但没有消费者调用 `session.approve(call_id)` / `deny(call_id)`。

**诊断**：注册 `PermissionHook` 或 `SessionHook` 观察待审批调用；`permission_timeout` 默认 300 秒（0 = 永不超时，有效范围 10–6000 秒）。

**处置**：实现审批 UI/回调并调用 `approve`/`deny`；自动化场景显式评估后可用 `permission_policy=AUTO` 或按工具/类别配置规则，不要全局放开写权限来「绕过卡住」。

### approve/deny 返回 False

**症状**：裁决调用返回 `False`。

**原因**：`call_id` 未知（拼写/来源错误）、该调用已被裁决（重复回执）、或等待已超时失效。`False` 不是「拒绝成功」。

**诊断**：从 `client_tool` 事件的 `ToolCall.id` 取 `call_id`，不要自造；检查是否重复裁决或超时后才裁决。

### Worker 写工具直接失败关闭

**症状**：Worker 任务中写工具未等待审批即失败。

**原因**：审批默认平台通道；`approval.channel=local` 时必须同时提供 `approval-handler` 与 `approval-audit` 适配器，缺少必要适配器时写工具失败关闭（fail-closed），这是设计行为。

**处置**：配置平台审批通道，或按[数字员工 SPI](digital-worker.md#身份与扩展-spi) 实现本地审批与平台审计。

## 三、恢复问题

### attach/resume 没有产生新输出

**症状**：`attach()` 后流很快结束；`resume()` 报无检查点。

**原因**：`attach` 只重接活跃 run，run 已结束则无事件；`resume` 只恢复可续跑检查点，两者都**不创建新执行**。这是与 `retry`/`repeat` 的本质区别。

**处置**：确认平台侧 run 状态后选择入口——需要续做用 `retry()`，重放原输入用 `repeat()`；不要用 `chat()` 重发原输入来「修复」，会产生重复副作用。

### AUTO 恢复不生效

**症状**：断连后没有自动恢复。

**可能原因**（按守卫顺序排查）：
- `recovery_policy` 默认 MANUAL，需显式 AUTO。
- 平台不可达或 run 状态未知：禁止自动 start。
- 存在 waiting/pending/uncertain 工具副作用：禁止自动 start。
- 执行丢失后的安全 start 需 `auto_restart_on_execution_loss=True` 且通过上述守卫。
- checkpoint 租约被其他恢复持有：本轮退避重试，不并行重入。
- RESUMING 建流后 `resume_establish_timeout`（默认 60 秒）内无首事件：按可恢复错误退避。

**诊断**：开启 DEBUG 日志观察恢复轮决策；`recovery_max_attempts` 默认 2，超过即停止并报告。

### 会话冲突（SessionConflictError / 4009）

**症状**：同一 `session_id` 二次启动执行被拒。

**原因**：平台限制同会话单活跃 run；常见于多进程共用 session_id、或恢复逻辑与人工重试竞争。

**处置**：为并行任务使用不同会话；恢复前先 `attach` 对账，不要直接 `retry`。

### Outbox 报错或记录被隔离

**症状**：`OutboxError`；日志出现死信/隔离告警。

**原因**：超出条目/单条字节/总字节/重试上限（默认 1000 条 / 1 MiB / 16 MiB / 32 次），或记录损坏被隔离。

**处置**：Outbox 只保存瞬态未确认结果，**补传不重跑工具**。容量持续打满说明平台回报链路长期不可用，先修连接；损坏记录按告警人工核对平台侧结果后处置，不要清空目录了事。

## 四、工具问题

### File/Search 报路径非法

**症状**：读写被拒绝，提示路径越界。

**原因**：路径超出 `workspace`，或符号链接解析后逃逸 workspace。这是安全边界，不是缺陷。

**处置**：把目标文件放进 workspace；确需访问外部目录时显式调整 workspace 根，并评估最小权限。workspace 不是操作系统沙盒，部署仍需低权限用户与进程隔离。

### Shell 命令被拒绝或超时

**症状**：命令未执行即失败，或 30 秒后超时。

**原因**：`allowed_shell_commands` 白名单默认收敛（默认空）；高危命令守卫矩阵拦截；`shell_command_timeout` 默认 30 秒。SDK 不使用 `shell=True`，管道/重定向等 shell 语法不被解释。

**处置**：显式加入白名单；长命令调大超时或改用后台进程工具；需要 shell 语法时由调用方显式传入 `sh -c` 并自担审计责任（仍受白名单与守卫约束）。

### 后台进程句柄失效

**症状**：`task_output`/`task_stop` 找不到句柄。

**原因**：句柄是 SDK 进程内私有句柄，不是平台 taskId 或 OS PID；进程重启后旧句柄不复活。会话取消、会话关闭与 agent/worker 关闭会停止后台进程。

**处置**：重启后重新创建任务；不要用旧 PID 调 `kill` 猜测清理。

### stdio MCP 启动失败

**症状**：MCP server 无法拉起或立即被拒。

**原因**：命令与 env 默认全拒绝，需 `StdioMcpPolicy` 显式放行；cwd 必须在 workspace 内；配置解析不经过 shell，引号/转义不被解释。

**处置**：按 [MCP 接入](mcp.md)配置放行清单；敏感 env 不会持久化或写日志，排查时不要试图从日志找密钥。

### 工具结果平台侧看不到

**症状**：工具已执行，平台无结果。

**原因**：结果只走 `POST /api/v1/agents/client/call/result`；回报失败进入 Outbox 等待补传；终态冲突抛 `ReportConflictError`。

**诊断**：检查 Outbox 状态与 REST 错误；`ReportConflictError` 表示平台已有不同终态，以平台为权威，不要重跑工具。

## 五、Worker 问题

### 启动即退出（退出码 2）

**症状**：`taiyiagent-worker` 启动后很快退出，码 2。

**可能原因**：`LOG_LEVEL` 取值非法；`execution.connect-timeout`（默认 15 秒）内平台不可达；配置/扩展加载失败。

**诊断**：读 stdout JSON 日志的 `exception` 字段；核对 `base-url` 连通性与 `token-secret` 指向的环境变量。启动阶段收到 SIGTERM 正常退出码 0，不要误判为故障。

### 任务下发但不执行

**症状**：平台已派单，Worker 无执行日志。

**可能原因**：
- running 回报失败：任务必须先成功回报 running 才执行。
- 同 flow + session 串行：前序任务未结束。
- `concurrency` 打满：任务在有界队列排队。
- Worker 处于 PAUSED。
- 重连对账：dispatched/acknowledged/running 状态只对账不重放，只有平台明确 pending 且未取消的任务才自动执行。

**诊断**：健康检查端点（`health_check.port` 启用后 `GET /health`）看 `state`/`connected`/`active_tasks`；平台侧核对任务状态与回报记录。

### 任务状态停在 report_unknown

**症状**：任务本地已完成，平台状态不确定。

**原因**：终态回报失败进入 `REPORT_UNKNOWN`。**不要通过重跑任务修复**——重跑会产生重复副作用。

**处置**：等待连接恢复后的 Outbox 补传与死信对账；长期未决时人工核对平台侧记录后处置。

### 停止时在途任务被取消

**症状**：SIGTERM 后部分任务回报 cancelled。

**原因**：drain 超过 `execution.drain-timeout`（默认 30 秒），剩余任务被取消。

**处置**：容器 `stop_grace_period` / systemd `TimeoutStopSec` 必须大于 drain 超时加终态回报时间；长任务场景相应调大两层配置。

### 健康检查 200 但不接任务

**症状**：`/health` 返回 200，平台显示离线。

**原因**：`/health` 只表示进程存活；`status=degraded` 表示协同连接未建立。就绪以 `connected=true` 与平台 presence 为准。

**处置**：K8s 就绪探针不要只看 HTTP 200，应检查响应体 `connected` 字段；连接问题按第一类排查。

### 同一 workerId 起了多个实例

**症状**：任务重复执行或互相踢出。

**原因**：同一 workerId 仅允许单实例；SDK 不提供选主/fencing，平台会踢出旧连接。

**处置**：部署层保证单实例（systemd 模板单元每 workerId 一个、K8s 用 StatefulSet 单副本或 Deployment `replicas=1` 且滚动更新用 `Recreate` 策略）。

## 六、授权问题

### LicenseExpiredError / 对话被 4003 关闭

**症状**：新对话失败，`code="license_expired"`；或 `StreamClosedError(close_code=4003)`。

**原因**：平台授权到期（含宽限期耗尽或授权尚未生效）。这是硬限制：不触发自动重试、换牌或恢复 start。

**诊断**：`/config` 与 `/version` 等自救入口不受阻断：

```python
config = await agent.get_service_config()
summary = config.license()
if summary is not None and summary.expired:
    ...  # 提示运维续购或核对授权开始时间
```

**处置**：联系厂商续购/核对授权时间。在途执行的 attach/resume、执行控制与结果回报不受阻断；到期时平台可能在回答尾部追加警示文本，属正常 message 透传。

### LicenseTerminalLimitError / 协同停止重连

**症状**：Worker 协同连接被拒，`code="license_terminal_limit"`，不再重连。

**原因**：在线终端数超过全局上限（授权用户数上限 × 3）。停止重连是设计行为，避免冲击平台。

**处置**：减少在线终端连接或扩容授权用户数；恢复后重新拉起 Worker。

### REST 403 但无法确定是否授权问题

**症状**：run/SSE 入口 `ApiError(status_code=403)`，detail 为中文文案。

**原因**：后端该入口的 403 无结构化 code，无法与其他 403 区分；SDK 不按文案分支。

**处置**：用 `/config` license 摘要与 `probes.version()` 的 `support`/`end` 字段预检授权状态；排除授权后再查权限/配额。

## 仍无法定位时

收集以下信息后向平台方/SDK 维护方报告（注意脱敏）：

- SDK 版本（`taiyiagent.__version__`）、Python 版本、OS；
- 异常类型完整 traceback（默认已脱敏）、`session_id`/`run_id`/`task_id`；
- `LOG_LEVEL=DEBUG` 下的相关时间段 JSON 日志；
- 平台侧对应时间的服务日志与任务/会话状态。

## 相关文档

- [执行控制与恢复](execution-control.md)（含 license 硬限制与 Outbox 语义）
- [钩子（Hook）体系与权限审批](hooks.md)
- [数字员工](digital-worker.md)
- [构建与部署](deployment.md)
- [传输协议参考](protocol.md)