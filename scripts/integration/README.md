# 真实平台联调验证脚本

本目录提供针对**真实 TaiyiFlow 后端**的联调验证脚本，对应权威计划
`plans/002-python-sdk-upstream-alignment.md` 第 7 节「联调登记」表（#17–#25）
以及 `plans/001-python-sdk-implementation.md` 第 7.2 节登记的待联调项。

这些脚本**不替代** `tests/integration/` 下的 pytest 联调用例；它们补充两类能力：

1. **REST 契约面探针**：在不需要平台侧编排（调度派发、优雅停机、协同 Worker
   派单）的前提下，直接对真实后端验证客户端可见的契约面（schedule CRUD、
   notifications、config、collaborations 等），确认端点存在、鉴权链路正确、
   响应结构符合 SDK 预期。
2. **联调项映射运行器**：把 #17–#25 每一项映射到「可客户端验证的探针」与
   「需平台侧触发的人工/半自动步骤」，输出逐项 PASS / FAIL / NEEDS-PLATFORM
   报告，便于使用方按表推进真实验收。

## 前置条件

与 `tests/integration/` 一致，从环境变量读取配置，不硬编码任何凭证：

| 变量 | 必需 | 说明 |
| --- | --- | --- |
| `TAIYIFLOW_BASE_URL` | 是 | 后端基址，如 `http://127.0.0.1:7860` |
| `TAIYIFLOW_API_KEY` | 是 | 接入凭证（直连场景为占位键，网关场景为 SSO 令牌） |
| `TAIYIFLOW_FLOW_ID` | 是 | 目标 Flow ID |
| `TAIYIFLOW_IT_CREDENTIAL_HEADERS` | 否 | 直连后端身份头，形如 `X-Credential-Username=root;X-Credential-Userid=100000` |
| `TAIYIFLOW_IT_CLIENT_TYPE` | 否 | 覆盖默认 client_type（`desktop`/`web`/`cli` 等） |
| `TAIYIFLOW_IT_HTTP_TIMEOUT` | 否 | HTTP 读超时（秒） |

## 运行方式

```bash
# 1) REST 契约面探针（无需平台侧编排，客户端可独立验证）
TAIYIFLOW_BASE_URL=http://127.0.0.1:7860 \
TAIYIFLOW_API_KEY=direct-it-key \
TAIYIFLOW_FLOW_ID=cc0d4d2f-bb23-49e0-9166-e9c9700ec361 \
TAIYIFLOW_IT_CREDENTIAL_HEADERS='X-Credential-Username=root;X-Credential-Userid=100000' \
.venv/bin/python scripts/integration/probe_rest_contract.py

# 2) 联调项映射运行器（汇总探针 + 既有集成测试 + 人工步骤清单）
.venv/bin/python scripts/integration/run_alignment_checks.py

# 3) 仅跑某一项（按 7.2 编号）
.venv/bin/python scripts/integration/run_alignment_checks.py --only 25
```

## 与 pytest 联调用例的关系

`tests/integration/` 下的用例覆盖对话流、工具审批、挂起、协同、通知、
Worker 生命周期等**需要真实 Flow 与模型**的行为，运行方式：

```bash
TAIYIFLOW_BASE_URL=... TAIYIFLOW_API_KEY=... TAIYIFLOW_FLOW_ID=... \
.venv/bin/python -m pytest tests/integration -m integration -o addopts='' -q
```

本目录脚本聚焦**契约面与映射报告**，两者互补。真实验收以使用方在目标平台
执行结果为准；脚本输出仅作辅助判断，不替代平台侧行为核实。

## 网关联调（SSO 网关 ssoauth 链路）

`fetch_sso_token.py` 通过 **8585 端口**（xeai SSO 服务直连，绕过 Kong）获取
用户登录会话令牌，用于经 **80 端口网关 composer 路由**（`ssoauth` 插件）的联调。

### 令牌获取流程（对应「SSO 令牌去 `/xeai/sso` 拿、JWT 去 91 端口拿」）

91 端口是 Kong Admin API（不签发 JWT）；JWT 与会话令牌均由 xeai SSO 服务签发：

1. `POST /xeai/tool/jwt_access_token` —— 用 RSA 私钥（`~/.snz1dp/config/global.yaml`
   的 `appgateway.jwt.rsakey`）签发 JWT 请求令牌（后台调用凭证，10 分钟）。
2. `POST /xeai/token?type=web&user=root&idtype=uname` —— 用 JWT 请求令牌签发
   Web 请求登录令牌。
3. `POST /xeai/sso?websso_token=<web令牌>` —— 创建用户登录会话，返回会话
   access_token（ssoauth 接受，以 `Authorization: Bearer` 传递）。

### 用法

```bash
# 获取会话令牌（写入 /tmp/it-sso-access-token.txt，idle_duration ≈ 30 分钟）
.venv/bin/python scripts/integration/fetch_sso_token.py root

# 经网关 composer 路由跑 REST 契约探针
TAIYIFLOW_BASE_URL=http://127.0.0.1:80/taiyi/composer \
TAIYIFLOW_API_KEY="$(cat /tmp/it-sso-access-token.txt)" \
TAIYIFLOW_FLOW_ID=<flow-id> \
TAIYIFLOW_IT_TOKEN_FILE=/tmp/it-sso-access-token.txt \
TAIYIFLOW_IT_CLIENT_TYPE=desktop \
.venv/bin/python scripts/integration/probe_rest_contract.py
```

`TAIYIFLOW_IT_TOKEN_FILE` 让 SDK 按请求读取最新令牌（会话令牌过期后重跑脚本即可）。

### 已验证结果（2026-12-13，详见 FINDINGS-localhost-2026-12-13.md 第二部分）

- REST 契约面探针经网关 **7/7 PASS**。
- `test_minimal_chat`（2 passed）、`test_request_defaults`（3 passed）经网关通过。
- 全套集成测试 22 passed / 5 failed / 12 skipped；5 个失败均非网关链路缺陷
  （协同需 tyac- 接入凭证、媒体 Flow 服务端 500、子任务超时、2 项契约观察）。

> 协同 Worker 链路需 **tyac- 接入凭证**（联调项 #22），SSO 会话令牌被后端拒绝
> （「后台数字助理与智能体机器人接入必须携带接入凭证」），不在本脚本覆盖范围。

### tyac- 凭证全链路验证（2026-12-14，详见 FINDINGS 第三、四部分）

- **根因修复**：`build_agent` 不再将 tyac- 凭证头传给 `TaiyiAgent`（避免污染 REST 请求）；
  tyac- 凭证只由 `start_collaboration` 传给 `CollaborationPlugin`。
- `fetch_principal_credential.py`：为 assistant 主体签发 tyac- 接入凭证（409 时 `--reset`）。
- `probe_collab_handshake.py`：tyac- 凭证经 `X-Taiyi-Principal-Credential` 头握手，
  `connection.ready` 返回 `principal_id` 匹配——**协同链路鉴权打通**。
- `test_collaboration`（1 passed）：Worker 握手 → 派单 → running 优先回报 → 执行 →
  最终状态上报 → 重启不重放，**全链路闭环**。
- 全套（排除 execution_control 可选）**24 passed / 6 failed / 12 skipped**；
  6 个失败均为环境/平台/模型问题（execution_control 超时、检查点元数据不匹配、
  模型不响应、`/health` 401、`max_parallelism_subtask=0` 断言、tool_suspend 超时），
  **非 SDK 缺陷**。
