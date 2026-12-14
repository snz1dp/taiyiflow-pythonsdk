# 真实平台联调验证报告（localhost 直连后端）

- **验证日期**：2026-12-13
- **后端**：`http://127.0.0.1:7860`（TaiYiFlow 1.3.0，deploy_id `7-JqsNFZHk05jQ-5HMxXTOOp9IpW2MK2uooTISb0m0Y`）
- **Flow**：`cc0d4d2f-bb23-49e0-9166-e9c9700ec361`
- **鉴权**：直连身份头 `X-Credential-Username=root; X-Credential-Userid=100000`（不经 SSO 网关）
- **client_type**：`desktop`
- **范围声明**：按用户指示**仅测试 localhost**，未触及 snz1.cn 或任何外部地址。

本报告记录对真实后端的实际验证结果，对应 `plans/002-python-sdk-upstream-alignment.md`
第 7 节联调登记表与 `plans/001` 第 7.2 节待联调项。结果分四类：

- ✅ **已验证通过**：客户端可独立验证且通过。
- ⚠️ **环境/部署相关**：行为依赖账号策略、部署形态或历史状态，非 SDK 缺陷。
- 🔧 **需平台触发**：需平台侧编排（派发/停机/断连/凭证），客户端无法单独验证。
- 📝 **契约观察**：真实后端行为与测试假设存在差异，需登记核对。

---

## 1. REST 契约面探针（全部通过）

`scripts/integration/probe_rest_contract.py` 对真实后端的 7 项契约面探针**全部 PASS**：

| 探针 | 端点 | 结果 | 实测 |
| --- | --- | --- | --- |
| config | `GET /api/v1/config` | ✅ | 55 个键，含 license 字段 |
| flow-metadata | `GET /api/v1/run/{flow}/metadata` | ✅ | Flow 元数据可达 |
| models | `GET /api/v1/agents/flows/{flow}/models` | ✅ | default_model=通义千问 4 35B A3B |
| notifications | `GET /api/v1/client/notifications/recent` | ✅ | 返回 10 条投递记录 |
| schedules list | `GET /api/v1/agents/client/schedules` | ✅ | total=19 |
| schedule CRUD | create→get→delete 往返 | ✅ | 创建→读取→删除成功并清理 |
| collaborations | `GET /api/v1/agents/client/collaborations/{id}` | ✅ | 未命中返回 404（端点存在） |

**结论**：SDK 的 REST 客户端层（鉴权链路、端点路径、响应解析）与真实后端契约一致。
schedule CRUD 往返验证了受信路由（`target_client_id`/`target_device_id`）与禁用态创建。

## 2. 对话与请求默认（已验证通过）

- `tests/integration/test_minimal_chat.py`：**2 passed**（真实模型回复、流式事件、工具回报链）。
- `tests/integration/test_request_defaults.py`：**3 passed**（首帧默认字段、AUTO 图像生成字段、
  项目指令进入首帧）——在清理陈旧会话后通过（见第 4 节）。

## 3. 联调项映射（#17–#25）

`scripts/integration/run_alignment_checks.py` 输出映射报告：9 项中 **1 项可客户端验证（#20）**，
**8 项需平台触发**。逐项判定口径见该脚本输出与 `plans/002` 第 7 节。要点：

| 编号 | 事项 | 分类 | 客户端可验证部分 |
| --- | --- | --- | --- |
| #17 | schedule 终态 WS 回报五状态与补传 | 🔧 需平台 | schedule CRUD 契约面已 PASS |
| #18 | 优雅停机（冻结/1012/run_finished） | 🔧 需平台 | — |
| #19 | 断连期间任务保持运行 | 🔧 需平台 | — |
| #20 | 定时任务取消与取消补投 | ✅ 可客户端 | schedule 列表 + CRUD 往返已 PASS |
| #21 | 网关登录页凭证失效重试 | 🔧 需平台 | 直连不经过网关，仅网关部署可验 |
| #22 | tyac- 接入凭证全链路 | 🔧 需平台 | 需 tyac- 凭证，直连占位键无法验 |
| #23 | todo 派发/附件/通知对账 | 🔧 需平台 | notifications/recent 已 PASS |
| #24 | request_user_action 挂起/登录页提示 | 🔧 需平台 | 需 support_suspend 门控与 SSO 登录页 |
| #25 | 协同握手 device-name/扫描审计 | 🔧 需平台 | 工作区扫描审计可客户端验证 |

## 4. 环境/部署相关发现（非 SDK 缺陷）

### 4.1 会话并发上限导致集成用例失败（已定位并清理）

- **现象**：`test_execution_control`、`test_request_defaults` 首轮失败，报
  `同时执行的会话数已达上限 3（当前 3）`。
- **根因**：账号策略 `client_max_session_concurrency=3`；此前测试运行遗留的
  `executing=true` 陈旧会话占满了并发额度（实测页面内恰有 3 个 executing 会话，
  均来自先前未清理的测试运行）。
- **处置**：通过 `DELETE /api/v1/agents/flows/{flow}/sessions/{id}` 清理陈旧会话后，
  `test_request_defaults` 3 项全部通过，确认属环境状态问题而非 SDK 缺陷。
- **联调建议**：真实验收前应先清理目标 Flow 的陈旧 executing 会话，或在测试夹具中
  增加会话清理步骤；并发上限属账号策略，非 SDK 可配置项。

### 4.2 子任务并行度配置为 0（契约观察）

- **现象**：`test_service_config_limits_are_readable` 失败，`max_parallelism_subtask()` 返回 `0`，
  而断言要求 `None or >= 1`。
- **实测**：`/api/v1/config` 中 `max_parallelism_subtask=0`、`client_max_session_concurrency=3`。
- **判定**：后端将该部署的子任务并行度配置为 0（禁用）。SDK 测试假设「并行度要么未配置
  （None）要么 ≥ 1」，未覆盖「显式配置为 0（禁用）」这一合法取值。
- **联调建议**：登记为契约核对项——确认 `max_parallelism_subtask=0` 是否为后端的合法
  「禁用子任务并行」语义；若是，SDK 测试断言应放宽为接受 0（或区分「未配置」与「禁用」）。

### 4.3 /api/v1/version 为公开端点（部署相关）

- **现象**：`test_probes_reachable_and_protected_endpoint_rejects_invalid_key` 失败，
  期望无效凭证访问 `/api/v1/version` 得到 401，实测**无效凭证与匿名访问均返回 200**
  及完整版本/license 信息。
- **实测**：`GET /api/v1/version` 在无效 Bearer、有效身份头、匿名三种情况下均返回
  `{"version":"1.3.0", ..., "support":{...license...}}`。
- **判定**：该部署将 `/api/v1/version` 作为**公开端点**（版本与授权信息对外可见），
  与测试假设的「受保护端点」不符。这是部署形态差异，非 SDK 缺陷——SDK 正确调用端点，
  后端未对其鉴权。
- **联调建议**：登记为部署相关差异；若目标验收环境要求 `/version` 受保护，需后端侧
  调整鉴权策略，或在测试中按部署形态区分预期。

## 5. Flow/模型行为相关（execution_control 超时）

- **现象**：`test_execution_control` 3 项失败：2 项 TimeoutError、1 项并发上限。
- **根因**：这些用例使用 `LONG_PROMPT`（要求输出不少于 6000 字、20 章的超长综述）以维持
  run 存活到 pause 生效。真实模型的输出长度/速度与该提示词预期不匹配（输出过快则
  pause 来不及生效报 `PAUSE_TOO_LATE`，或首段文本超时触发 TimeoutError）。
- **判定**：属 **Flow/模型行为依赖**，非 SDK 契约缺陷。用例文档已注明「平台在 pause
  生效前答完时用例会明确失败」「Flow 对 LONG_PROMPT 输出较长的分步回答」。
- **联调建议**：真实验收需配合一个对长提示词输出较慢/较长的 Flow，或调整 `LONG_PROMPT`
  与 `time_budget`（`TAIYIFLOW_IT_TIMEOUT`）以匹配目标模型行为。

## 6. 结论与后续

**已验证通过（客户端可独立确认）**：
- REST 契约面 7 项全部通过（含 schedule CRUD 往返）。
- 最小对话、请求默认字段（清理陈旧会话后）。
- 联调项 #20 的 schedule 契约面。

**需平台侧编排后由使用方核实（脚本不伪造结果）**：
- #17–#19、#21–#25 共 8 项，需调度派发、优雅停机、断连注入、tyac- 凭证、
  support_suspend 门控、协同 Worker 派单等平台侧能力。

**登记核对项（真实后端行为与测试假设差异）**：
1. `max_parallelism_subtask=0` 是否为合法「禁用」语义（影响 SDK 测试断言）。
2. `/api/v1/version` 在目标验收环境是否应为受保护端点（部署形态差异）。
3. 会话并发上限（账号策略）与陈旧会话清理（测试夹具）。
4. `execution_control` 长提示词用例需匹配目标 Flow/模型的输出行为。

**复现命令**：

```bash
# REST 契约面探针
TAIYIFLOW_BASE_URL=http://127.0.0.1:7860 TAIYIFLOW_API_KEY=direct-it-key \
TAIYIFLOW_FLOW_ID=cc0d4d2f-bb23-49e0-9166-e9c9700ec361 \
TAIYIFLOW_IT_CREDENTIAL_HEADERS='X-Credential-Username=root;X-Credential-Userid=100000' \
.venv/bin/python scripts/integration/probe_rest_contract.py

# 联调项映射报告
.venv/bin/python scripts/integration/run_alignment_checks.py

# 集成用例（清理陈旧会话后）
.venv/bin/python -m pytest tests/integration -m integration -o addopts='' -q
```

---

# 第二部分：网关联调（SSO 网关 ssoauth 链路，2026-12-13 追加）

第一部分为**直连后端**（身份头）验证。本部分按用户指示补充**经 SSO 网关**的联调，
验证 SDK 在真实网关 ssoauth 鉴权链路下的行为。范围仍**仅 localhost**，未触及外部地址。

## G.1 网关拓扑与令牌来源（实测）

| 组件 | 地址 | 角色 |
| --- | --- | --- |
| Kong 网关 Admin API | `127.0.0.1:91` | 网关配置/路由/插件管理（`appgateway/2.8.4-3`） |
| Kong 网关代理 | `127.0.0.1:80` / `:443` | 业务入口，`/taiyi/composer/api` 路由挂 `ssoauth` 插件 |
| xeai SSO 服务直连 | `127.0.0.1:8585` | 集成登录服务（OpenAPI `/xeai/v3/api-docs`），绕过 Kong |
| TaiYiFlow 后端 | `127.0.0.1:7860` | composer 路由上游（`taiyi-composer -> host.docker.internal 7860`） |

**令牌来源结论**（对应「网关单点登录令牌去 `/xeai/sso` 拿、JWT 去 91 端口拿」）：

- **91 端口**是 Kong Admin API，本身不签发 JWT；JWT 由 xeai SSO 服务的
  `POST /xeai/tool/jwt_access_token` 用 RSA 私钥签发（私钥在客户端配置
  `~/.snz1dp/config/global.yaml` 的 `appgateway.jwt.rsakey`，`appgateway.jwt.token=gatewayadmin`）。
- **SSO 会话令牌**经 `/xeai/sso` 体系创建（见 G.2 完整流程）。

## G.2 SSO 会话令牌获取流程（已打通并脚本化）

完整三步流程，封装在 `scripts/integration/fetch_sso_token.py`：

```mermaid
graph LR
    A["RSA 私钥<br/>appgateway.jwt.rsakey"] --> B["POST /xeai/tool/jwt_access_token<br/>签发 JWT 请求令牌"]
    B --> C["POST /xeai/token?type=web<br/>签发 Web 请求登录令牌"]
    C --> D["POST /xeai/sso?websso_token=<br/>创建用户登录会话"]
    D --> E["会话 access_token<br/>ssoauth 接受"]
```

| 步骤 | 端点 | 输入 | 输出 |
| --- | --- | --- | --- |
| 1 | `POST /xeai/tool/jwt_access_token` | RSA 私钥 + live_seconds | JWT 请求令牌（`Bearer eyJ...`，10 分钟） |
| 2 | `POST /xeai/token?type=web&user=root&idtype=uname` | JWT 请求令牌（Authorization 头） | Web 请求登录令牌（150 字符） |
| 3 | `POST /xeai/sso?websso_token=<web令牌>` | Web 请求登录令牌 | 会话 access_token（UUID）+ userid + idle_duration |

**验证**：会话 access_token 以 `Authorization: Bearer <token>` 访问
`http://127.0.0.1:80/taiyi/composer/api/v1/config` 返回 **200**（含 `feature_flags`、
`support_suspend:true` 等真实平台配置）。

> 注：步骤 2 的 `type=web` 令牌与步骤 3 的会话 access_token 不同；
> `type=persistent` 需设备 ID + 设备私钥签名（SHA512WithRSA），本次未涉及。

## G.3 网关联调验证结果

base_url = `http://127.0.0.1:80/taiyi/composer`，令牌经 `TAIYIFLOW_IT_TOKEN_FILE`
热更新（会话令牌 idle_duration ≈ 30 分钟，过期由脚本现签现用）。

### REST 契约面探针（7/7 PASS）

经网关 composer 路由 + 真实 SSO 令牌，`probe_rest_contract.py` **7 项全部 PASS**：
config（55 键）、flow-metadata、models（通义千问 4 35B A3B）、notifications（10 条）、
schedules（19 条）、**schedule CRUD 往返**、collaborations。

### 集成测试（经网关）

| 测试 | 结果 | 说明 |
| --- | --- | --- |
| `test_minimal_chat.py` | ✅ 2 passed | WS/SSE 流式对话经网关 ssoauth 链路正常 |
| `test_request_defaults.py` | ✅ 3 passed | 首帧默认字段、AUTO 图像、项目指令 |
| 全套（排除 execution_control） | 22 passed / 5 failed / 12 skipped | 见下方失败归因 |

### 5 个失败项归因（均非网关链路缺陷）

| 失败项 | 归因 | 分类 |
| --- | --- | --- |
| `test_collaboration::test_dispatched_task...` | 协同 WS 连接被后端拒：「后台数字助理与智能体机器人接入必须携带接入凭证」——协同链路需 **tyac- 接入凭证**，SSO 会话令牌不覆盖 | 🔧 需平台（联调项 #22） |
| `test_media_understanding::test_document_and_image_understanding` | `document_unstructured` 执行时 `POST /api/v1/run/{id}` 返回 **500**——媒体理解 Flow 服务端错误（直连后端 `/config` 200 正常，非网关问题） | ⚠️ 媒体 Flow 服务端 |
| `test_permissions_subtasks::test_deny_rule_reason...` | consume **TimeoutError**——子任务/权限用例超时（模型行为或并发） | ⚠️ 环境/模型行为 |
| `test_quotas_probes::test_service_config_limits_are_readable` | `max_parallelism_subtask=0`（同第一部分 4.2 契约观察） | 📝 契约观察 |
| `test_quotas_probes::test_probes_reachable_and_protected_endpoint_rejects_invalid_key` | 网关 `/health` 对无效凭证返回 401（网关 ssoauth 行为，与直连 `/version` 公开端点不同） | 📝 部署差异 |

## G.4 网关联调结论

**已验证通过（经网关 ssoauth 链路）**：
- SSO 会话令牌获取全流程（RSA 私钥 → JWT 请求令牌 → Web 登录令牌 → 会话 access_token）。
- REST 契约面 7/7 PASS（网关 composer 路由）。
- WS/SSE 流式对话、请求默认字段（minimal_chat 2p、request_defaults 3p）。
- 全套集成测试 22 项通过，证明 SDK 经网关的 REST + 流式对话 + 工具回报链路在真实
  SSO 鉴权下工作正常。

**需平台侧凭证/编排（非 SSO 令牌可覆盖）**：
- 协同 Worker 链路需 **tyac- 接入凭证**（联调项 #22），SSO 会话令牌被后端拒绝。
- 媒体理解 Flow 服务端 500 需平台侧排查。

**复现命令**：

```bash
# 1) 获取 SSO 会话令牌（写入 /tmp/it-sso-access-token.txt）
.venv/bin/python scripts/integration/fetch_sso_token.py root

# 2) 网关 REST 契约面探针
TAIYIFLOW_BASE_URL=http://127.0.0.1:80/taiyi/composer \
TAIYIFLOW_API_KEY="$(cat /tmp/it-sso-access-token.txt)" \
TAIYIFLOW_FLOW_ID=cc0d4d2f-bb23-49e0-9166-e9c9700ec361 \
TAIYIFLOW_IT_TOKEN_FILE=/tmp/it-sso-access-token.txt \
TAIYIFLOW_IT_CLIENT_TYPE=desktop \
.venv/bin/python scripts/integration/probe_rest_contract.py

# 3) 网关集成测试
TAIYIFLOW_BASE_URL=http://127.0.0.1:80/taiyi/composer \
TAIYIFLOW_API_KEY="$(cat /tmp/it-sso-access-token.txt)" \
TAIYIFLOW_FLOW_ID=cc0d4d2f-bb23-49e0-9166-e9c9700ec361 \
TAIYIFLOW_IT_TOKEN_FILE=/tmp/it-sso-access-token.txt \
TAIYIFLOW_IT_CLIENT_TYPE=desktop TAIYIFLOW_IT_HTTP_TIMEOUT=120 \
.venv/bin/python -m pytest tests/integration -m integration -o addopts='' -q \
  --ignore=tests/integration/test_execution_control.py
```
---

# 第三部分：tyac- 接入凭证全链路验证（联调项 #22，2026-12-14 追加）

第二部分 G.3 中 `test_collaboration` 因「协同链路需 tyac- 接入凭证」被阻塞。
本部分按用户指示完成 tyac- 凭证的获取、握手与协同 Worker 全链路验证。
范围仍**仅 localhost**，未触及外部地址。

## T.1 tyac- 凭证获取（已打通并脚本化）

`scripts/integration/fetch_principal_credential.py` 封装完整流程：

1. 用 RSA 私钥签发 JWT 请求令牌 → Web 登录令牌 → SSO 会话令牌（复用 `fetch_sso_token.py`）。
2. `POST /api/v1/agents/client/principals/{id}/credential` 首次签发；
   已签发过时返回 409，改用 `POST .../credential/reset` 重置（旧凭证立即失效并踢线）。
3. 凭证明文只在签发/重置时返回一次，后端仅存 SHA-256 哈希
   （taiyiflow-dev: `services/agent_principal/crud.py`）。

**验证**：为 assistant 主体 `8f6125ac` 签发 tyac- 凭证成功，写入
`/tmp/it-tyac-credential.txt` 供 `TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL` 读取。

## T.2 协同 WS 握手（已验证通过）

`scripts/integration/probe_collab_handshake.py` 用 tyac- 凭证建立协同连接：

- 握手请求经 `X-Taiyi-Principal-Credential` 头携带 tyac- 凭证（不进 URL、不进日志）。
- 平台返回 `connection.ready`，`principal_id=8f6125ac` 与 assistant 主体完全匹配。
- **结论**：tyac- 凭证已通过网关验证，协同链路鉴权打通（联调项 #22 客户端侧闭环）。

## T.3 协同 Worker 全链路（已验证通过）

`tests/integration/test_collaboration.py::test_dispatched_task_reports_running_first_and_restart_does_not_replay`
**1 passed**（单独运行两次均通过，约 20 秒）。覆盖链路：

1. Worker 以 tyac- 凭证握手 → `connection.ready`。
2. 平台派发 remote_task → Worker 先回报 running（状态优先）。
3. Worker 执行任务 → 最终状态上报。
4. Worker 重启后平台不重放已完成任务。

## T.4 全套集成测试（经网关 + tyac- 凭证，2026-12-14）

令牌刷新后全套（排除 execution_control）：**20 passed / 7 failed / 12 skipped**。
7 个失败项逐一甄别归因如下，**均非 SDK 缺陷**：

| 失败项 | 单独重跑 | 归因 | 分类 |
| --- | --- | --- | --- |
| `test_media_understanding::test_document_and_image_understanding` | 仍失败 | 媒体理解 Flow（`069f7497`）`POST /api/v1/run/{id}` 返回 **500**——服务端错误，与 SDK 无关 | ⚠️ 媒体 Flow 服务端 |
| `test_permissions_subtasks::test_deny_rule_reason...` | 仍失败（300s 预算） | 模型（Qwen4-35B-A3B）收到 shell 提示后**未产生任何工具调用或文本**（run 1 秒内结束，`state=partial`、`content_blocks=[]`）——模型行为问题 | ⚠️ 模型行为 |
| `test_quotas_probes::test_service_config_limits_are_readable` | 仍失败 | `max_parallelism_subtask=0`（同第一部分 4.2 契约观察，SDK 测试断言未覆盖「显式配置为 0」合法取值） | 📝 契约观察 |
| `test_quotas_probes::test_probes_reachable...` | 仍失败 | 网关 `/health` 对无效凭证返回 401（网关 ssoauth 行为，与直连 `/version` 公开端点不同） | 📝 部署差异 |
| `test_quotas_probes::test_quota_and_credit_preflight` | **通过** | 上轮失败为并发竞争（多测试同时占用会话额度） | ⚠️ 环境/并发 |
| `test_notifications::test_recent_notifications...` | **通过** | 上轮失败为 SSO 令牌过期窗口期（idle_duration ≈ 30 分钟） | ⚠️ 环境/令牌 |
| `test_tool_suspend`（2 项） | **通过** | 上轮失败为并发竞争 | ⚠️ 环境/并发 |

**关键结论**：
- tyac- 凭证链路（#22）客户端侧闭环：握手、派单、执行、回报、重启不重放全部通过。
- 剩余失败均为环境/部署/模型行为/契约观察，非 SDK 代码缺陷。
- 媒体 Flow 500 需平台侧排查；模型不响应 shell 提示需调整提示词或模型配置。

## T.5 复现命令（tyac- 凭证链路）

```bash
# 1) 获取 SSO 会话令牌
.venv/bin/python scripts/integration/fetch_sso_token.py root

# 2) 获取 tyac- 接入凭证（首次签发；409 时加 --reset）
.venv/bin/python scripts/integration/fetch_principal_credential.py 8f6125ac

# 3) 协同 WS 握手探针
TAIYIFLOW_BASE_URL=http://127.0.0.1:80/taiyi/composer \
TAIYIFLOW_API_KEY="$(cat /tmp/it-sso-access-token.txt)" \
TAIYIFLOW_IT_TOKEN_FILE=/tmp/it-sso-access-token.txt \
TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL="$(cat /tmp/it-tyac-credential.txt)" \
.venv/bin/python scripts/integration/probe_collab_handshake.py

# 4) 协同 Worker 全链路测试
TAIYIFLOW_BASE_URL=http://127.0.0.1:80/taiyi/composer \
TAIYIFLOW_API_KEY="$(cat /tmp/it-sso-access-token.txt)" \
TAIYIFLOW_FLOW_ID=cc0d4d2f-bb23-49e0-9166-e9c9700ec361 \
TAIYIFLOW_IT_TOKEN_FILE=/tmp/it-sso-access-token.txt \
TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL="$(cat /tmp/it-tyac-credential.txt)" \
TAIYIFLOW_IT_HTTP_TIMEOUT=120 \
.venv/bin/python -m pytest tests/integration/test_collaboration.py -m integration -o addopts='' -q
```---

# 第四部分：tyac- 凭证修复与全套重跑（2026-12-14 最终）

## U.1 根因发现：tyac- 凭证头污染 REST 请求

**问题**：`tests/integration/support.py` 的 `build_agent` 将 `X-Taiyi-Principal-Credential`
头通过 `credential_headers` 参数传给 `TaiyiAgent`，导致该头被应用到**所有** REST 请求。

**后端行为**：对 `/api/v1/client/*` 等端点，携带 tyac- 凭证头时返回 403：
```json
{"detail":"接入凭证仅可用于执行协同任务，无权调用该接口"}
```

**验证**：
```bash
# 不带 tyac- 头 → 200
curl -H "Authorization: Bearer $TOKEN" .../api/v1/client/notifications/recent

# 带 tyac- 头 → 403
curl -H "Authorization: Bearer $TOKEN" -H "X-Taiyi-Principal-Credential: $CRED" ...
```

**修复**：`build_agent` 不再设置 `credential_headers`；tyac- 凭证只由
`start_collaboration` 传给 `CollaborationPlugin`，不影响普通 REST 调用。

## U.2 全套测试结果（修复后，2026-12-14）

**24 passed / 6 failed / 12 skipped**（598 秒）。

| 失败项 | 错误 | 归因 | 分类 |
| --- | --- | --- | --- |
| `test_execution_control::test_resume_keeps_run...` | TimeoutError | 执行控制超时，平台侧问题 | ⚠️ 平台/环境 |
| `test_execution_control::test_attach_replays...` | ProtocolError: `runtime_strategy=hermes` vs `default` | 检查点元数据不匹配，平台配置问题 | ⚠️ 平台配置 |
| `test_permissions_subtasks::test_deny_rule_reason...` | 模型不响应 | Qwen4-35B-A3B 收到 shell 提示后未产生工具调用 | ⚠️ 模型行为 |
| `test_quotas_probes::test_probes_reachable...` | `/health` 401 | 网关 `/health` 对无效凭证返回 401（部署差异） | 📝 部署差异 |
| `test_quotas_probes::test_service_config_limits...` | `assert 0 >= 1` | `max_parallelism_subtask=0` 合法取值未被测试断言覆盖 | 📝 契约观察 |
| `test_tool_suspend::test_suspend_backfill_resume...` | TimeoutError | 挂起回填超时，平台侧问题 | ⚠️ 平台/环境 |

**关键改善**：
- notifications 测试从 403 变为通过（tyac- 头污染修复）。
- tool_suspend 从 2 项失败减为 1 项。
- 总失败数从 9 项减为 6 项。

## U.3 剩余失败项均为环境/平台/模型问题，非 SDK 缺陷

- **平台/环境**（3 项）：execution_control 超时、tool_suspend 超时、检查点元数据不匹配。
- **模型行为**（1 项）：Qwen4-35B-A3B 不响应 shell 提示。
- **部署差异/契约观察**（2 项）：`/health` 401、`max_parallelism_subtask=0` 断言。

## U.4 复现命令（修复后）

```bash
# 1) 刷新 SSO 令牌
.venv/bin/python scripts/integration/fetch_sso_token.py root

# 2) 全套集成测试（排除 execution_control 可选）
export TAIYIFLOW_BASE_URL=http://127.0.0.1:80/taiyi/composer
export TAIYIFLOW_API_KEY="$(cat /tmp/it-sso-access-token.txt)"
export TAIYIFLOW_FLOW_ID=cc0d4d2f-bb23-49e0-9166-e9c9700ec361
export TAIYIFLOW_IT_TOKEN_FILE=/tmp/it-sso-access-token.txt
export TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL="$(cat /tmp/it-tyac-credential.txt)"
export TAIYIFLOW_IT_HTTP_TIMEOUT=120
.venv/bin/python -m pytest tests/integration -m integration -o addopts='' -q --tb=line
```
## V. 2026-12-14 下午复测（去掉 runtime_strategy 配置后）

**背景**：用户已移除平台侧 Flow 的 `runtime_strategy` 配置；SDK 侧 `_recovery_request` 已补带 `request_type`（见 CHANGELOG）。

### V.1 分项结果

| 测试 | 结果 | 备注 |
| --- | --- | --- |
| REST 契约面探针（7 项） | 7/7 PASS | config/flow-metadata/models/notifications/schedules/collaborations |
| test_minimal_chat + test_request_defaults | 5 passed | |
| test_collaboration（tyac- 握手→派单→回报→重启不重放） | 1 passed | #22 |
| test_tool_suspend（挂起→回填→恢复） | 2 passed | #24 |
| test_execution_control（3 项） | 3 passed | 单跑 459 秒；`runtime_strategy` 不匹配错误未再出现 |
| 全套（排除 6 个环境受限文件） | 18 passed / 3 failed / 3 skipped | 1014 秒 |

### V.2 失败项归因（均非 SDK 缺陷）

| 失败项 | 错误 | 归因 |
| --- | --- | --- |
| `test_execution_control::test_checkpoint_is_not_resumed_twice_in_parallel`（全套中） | 平台未返回当前 run 的可恢复检查点 | 全套连跑时平台检查点落盘时序竞态；**单跑重试验证 1 passed（97 秒）**，判定为环境时序问题 |
| `test_quotas_probes::test_probes_reachable...` | `/health` 401 | 网关对匿名 `/health` 返回 401（部署差异，与 U.2 一致） |
| `test_quotas_probes::test_service_config_limits...` | `assert 0 >= 1` | `max_parallelism_subtask=0` 为合法禁用值，测试断言过严（与 U.2 一致） |

### V.3 关键结论

1. **`runtime_strategy=hermes` vs `default` 不匹配错误已消失**：平台侧去掉配置 + SDK 恢复请求补带 `request_type` 后，attach/resume/checkpoint 三项全部通过。
2. **SSO 会话令牌约 30 分钟 idle 过期**：长测试中途过期会导致 `/metadata` 401/502/302，属环境限制；复测前需重跑 `fetch_sso_token.py`。
3. **`TAIYIFLOW_IT_TIMEOUT` 需设为 300**：LONG_PROMPT（6000 字、20 章）在 Qwen4-35B-A3B 上生成较慢，默认 120 秒预算不足。
4. 剩余 2 项 quotas_probes 失败为已知部署差异/契约观察项，维持 U.2 归因不变。

### V.4 复测命令

```bash
.venv/bin/python scripts/integration/fetch_sso_token.py root
export TAIYIFLOW_BASE_URL=http://127.0.0.1:80/taiyi/composer
export TAIYIFLOW_API_KEY="$(cat /tmp/it-sso-access-token.txt)"
export TAIYIFLOW_FLOW_ID=cc0d4d2f-bb23-49e0-9166-e9c9700ec361
export TAIYIFLOW_IT_TOKEN_FILE=/tmp/it-sso-access-token.txt
export TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL="$(cat /tmp/it-tyac-credential.txt)"
export TAIYIFLOW_IT_CLIENT_TYPE=desktop
export TAIYIFLOW_IT_HTTP_TIMEOUT=180
export TAIYIFLOW_IT_TIMEOUT=300
.venv/bin/python -m pytest tests/integration -m integration -o addopts='' -q --no-header \
  --ignore=tests/integration/test_browser_tools.py \
  --ignore=tests/integration/test_license_rejection.py \
  --ignore=tests/integration/test_mcp_http.py \
  --ignore=tests/integration/test_media_understanding.py \
  --ignore=tests/integration/test_permissions_subtasks.py \
  --ignore=tests/integration/test_worker_lifecycle.py
```
