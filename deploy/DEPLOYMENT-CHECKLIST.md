# TaiyiFlow Python SDK — 真机部署测试 Checklist

> **版本**：2026-12-15 · 对齐 `deploy/worker.yml`、`Dockerfile`、`BUILD.yaml`
> **对照**：Java SDK `deploy/single-instance-container.md` 同层次体系
> **使用方式**：按层次顺序逐项勾选，每层通过后再进入下一层

---

## 层次 1：本地直连后端（无需 Docker，5 分钟快速验证）

> 目标：验证 Worker 能启动、握手、接收任务。等价于 Java SDK 的
> `java -cp ... DigitalWorkerMain --config deploy/worker.yml`。

### 1.1 环境准备

- [ ] 确认 Python ≥ 3.12：`python3 --version`
- [ ] 安装 Worker 依赖（含 `cryptography` 可选依赖）：
  ```bash
  pip install -e '.[worker]'
  ```
- [ ] 确认 CLI 入口可用：`taiyiagent-worker --help`

### 1.2 准备配置文件

- [ ] 复制配置模板到本地：
  ```bash
  cp deploy/worker.yml ./worker-local.yml
  ```
- [ ] 修改 `worker-local.yml` 中的关键项：

  | 字段 | 直连后端 | 经网关 |
  |------|---------|--------|
  | `base-url` | `http://127.0.0.1:7860` | `http://<gateway>:80/taiyi/composer` |
  | `auth.type` | `api_key` | `jwt`（SSO 令牌） |
  | `identity.worker-id` | 改为实际 workerId | 同左 |
  | `identity.display-name` | 改为实际展示名 | 同左 |

### 1.3 注入凭证并启动

- [ ] 按认证形态设置环境变量（**凭证值只经环境变量，不写入配置文件**）：
  ```bash
  # api_key 形态
  export TAIYIFLOW_API_KEY="<your-api-key>"

  # 或 jwt 形态（SSO 令牌）
  # 先获取令牌：python scripts/integration/fetch_sso_token.py root
  # export TAIYIFLOW_API_KEY="$(cat /tmp/it-sso-access-token.txt)"
  ```
- [ ] 启动 Worker：
  ```bash
  taiyiagent-worker --config ./worker-local.yml
  ```

### 1.4 验证启动成功

- [ ] 日志出现 `connection.ready`（协同握手成功）
- [ ] 平台 presence 页面显示 Worker 在线
- [ ] 健康检查端点可达（默认端口 8081）：
  ```bash
  curl -s http://127.0.0.1:8081/health | head -c 200
  ```
- [ ] 向平台派发一条测试任务，Worker 日志显示接收并执行
- [ ] Ctrl+C 停止 Worker，日志显示优雅停机（`drain-timeout` 内完成）

---

## 层次 2：Docker 容器构建与运行

> 目标：验证容器化部署产物完整可用。等价于 Java SDK 的 `docker build` + `docker run`。

### 2.1 构建镜像

- [ ] 确认 Docker ≥ 20.10：`docker --version`
- [ ] 构建镜像（国内网络加速）：
  ```bash
  docker build \
    --build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim \
    -t taiyiflow-py-worker:local .
  ```
- [ ] 确认镜像构建成功：`docker images | grep taiyiflow-py-worker`

### 2.2 运行容器

- [ ] 准备凭证文件（可选，持久令牌场景）：
  ```bash
  # 仅 persistent_token 认证形态需要
  mkdir -p /var/lib/taiyiflow-credentials
  # 按加密凭证存储规范放置 credentials.json + encryption.key
  ```

- [ ] 启动容器（直连后端场景）：
  ```bash
  docker run --rm \
    -e TAIYIFLOW_API_KEY \
    -e TAIYIFLOW_BASE_URL=http://host.docker.internal:7860 \
    -e TAIYIFLOW_WORKER_ID=python-worker-test \
    -v taiyiflow-worker-state:/var/lib/taiyiflow/worker \
    -v taiyiflow-worker-runtime-state:/var/lib/taiyiflow/state \
    -v "$PWD/deploy/worker.yml:/config/worker.yml:ro" \
    -p 8081:8081 \
    taiyiflow-py-worker:local
  ```

- [ ] 启动容器（经网关场景）：
  ```bash
  docker run --rm \
    -e TAIYIFLOW_API_KEY="$(cat /tmp/it-sso-access-token.txt)" \
    -e TAIYIFLOW_BASE_URL=http://<gateway-host>:80/taiyi/composer \
    -e TAIYIFLOW_AUTH_TYPE=jwt \
    -e TAIYIFLOW_WORKER_ID=python-worker-gw \
    -v taiyiflow-worker-state:/var/lib/taiyiflow/worker \
    -v taiyiflow-worker-runtime-state:/var/lib/taiyiflow/state \
    -v "$PWD/deploy/worker.yml:/config/worker.yml:ro" \
    -p 8081:8081 \
    taiyiflow-py-worker:local
  ```

### 2.3 容器验证

- [ ] 容器日志出现 `connection.ready`
- [ ] 健康检查端点可达：
  ```bash
  curl -s http://localhost:8081/health
  ```
- [ ] 平台 presence 显示 Worker 在线
- [ ] 派发测试任务，容器日志显示接收并执行
- [ ] `docker stop` 容器，日志显示 `SIGTERM` 优雅停机（`STOPSIGNAL SIGTERM`）

### 2.4 持久化验证

- [ ] 重启容器后，`/var/lib/taiyiflow/worker` 和 `/var/lib/taiyiflow/state` 数据保留
- [ ] Worker 重启后不重复执行已完成任务（outbox 去重生效）

---

## 层次 3：联调测试（pytest 集成测试 + 探针脚本）

> 目标：验证 REST 契约面、协同链路、联调项 #17–#25 全覆盖。
> Python SDK 独有，Java SDK 无独立联调脚本。

### 3.0 前置条件

- [ ] 安装集成测试依赖：
  ```bash
  pip install -e '.[integration]'
  ```
- [ ] 确认三个必需环境变量已设置：
  - `TAIYIFLOW_BASE_URL` — 后端基址
  - `TAIYIFLOW_API_KEY` — 接入凭证
  - `TAIYIFLOW_FLOW_ID` — 目标 Flow ID

### 3.1 REST 契约面探针（客户端可独立验证）

> 无需平台侧编排，直接验证端点存在、鉴权正确、响应结构符合预期。

- [ ] **直连后端场景**：
  ```bash
  TAIYIFLOW_BASE_URL=http://127.0.0.1:7860 \
  TAIYIFLOW_API_KEY=direct-it-key \
  TAIYIFLOW_FLOW_ID=<flow-id> \
  TAIYIFLOW_IT_CREDENTIAL_HEADERS='X-Credential-Username=root;X-Credential-Userid=100000' \
  python scripts/integration/probe_rest_contract.py
  ```
  - [ ] 输出全部 PASS

- [ ] **经网关 SSO 场景**：
  ```bash
  # 步骤 1：获取 SSO 会话令牌
  python scripts/integration/fetch_sso_token.py root

  # 步骤 2：经网关跑探针
  TAIYIFLOW_BASE_URL=http://127.0.0.1:80/taiyi/composer \
  TAIYIFLOW_API_KEY="$(cat /tmp/it-sso-access-token.txt)" \
  TAIYIFLOW_FLOW_ID=<flow-id> \
  TAIYIFLOW_IT_TOKEN_FILE=/tmp/it-sso-access-token.txt \
  TAIYIFLOW_IT_CLIENT_TYPE=desktop \
  python scripts/integration/probe_rest_contract.py
  ```
  - [ ] 输出 7/7 PASS

### 3.2 协同 Worker 链路（需 tyac- 凭证）

- [ ] 签发 tyac- 接入凭证：
  ```bash
  python scripts/integration/fetch_principal_credential.py
  # 409 冲突时加 --reset
  ```

- [ ] 协同握手探针：
  ```bash
  TAIYIFLOW_BASE_URL=<base-url> \
  TAIYIFLOW_API_KEY="$(cat /tmp/it-sso-access-token.txt)" \
  TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL=tyac-xxx \
  python scripts/integration/probe_collab_handshake.py
  ```
  - [ ] `connection.ready` 返回 `principal_id` 匹配

- [ ] 协同全链路测试：
  ```bash
  TAIYIFLOW_BASE_URL=<base-url> \
  TAIYIFLOW_API_KEY=<api-key> \
  TAIYIFLOW_FLOW_ID=<flow-id> \
  TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL=tyac-xxx \
  python -m pytest tests/integration/test_collaboration.py \
    -m integration -o addopts='' -q
  ```
  - [ ] Worker 握手 → 派单 → running 回报 → 执行 → 最终状态上报 → 重启不重放

### 3.3 pytest 集成测试（全量）

- [ ] 运行全部集成测试：
  ```bash
  TAIYIFLOW_BASE_URL=<base-url> \
  TAIYIFLOW_API_KEY=<api-key> \
  TAIYIFLOW_FLOW_ID=<flow-id> \
  python -m pytest tests/integration -m integration -o addopts='' -q
  ```
  - [ ] 记录 passed / failed / skipped 数量
  - [ ] 对每个 failed 项标注原因（SDK 缺陷 / 环境问题 / 平台问题 / 模型问题）

### 3.4 联调项映射报告（#17–#25）

- [ ] 运行全部联调项：
  ```bash
  python scripts/integration/run_alignment_checks.py
  ```
  - [ ] 输出逐项 PASS / FAIL / NEEDS-PLATFORM 报告

- [ ] 仅跑某一项（按需）：
  ```bash
  python scripts/integration/run_alignment_checks.py --only 25
  ```

### 3.5 联调项清单速查

| # | 联调项 | 验证方式 | 状态 |
|---|--------|---------|------|
| 17 | schedule WS 封套补 `task_id` | pytest + 平台触发 | ☐ |
| 18 | WS 优先终态回报 | pytest + 平台触发 | ☐ |
| 19 | 补投偏移量分页 | probe_rest_contract | ☐ |
| 20 | remote_task 断连保持 RUNNING | pytest + 平台触发 | ☐ |
| 21 | 服务端优雅停机网络冻结 | pytest + 平台触发 | ☐ |
| 22 | tyac- 接入凭证协同握手 | probe_collab_handshake | ☐ |
| 23 | 通知补投 + 回执 | pytest + 平台触发 | ☐ |
| 24 | request_user_action 挂起 | pytest + 平台触发 | ☐ |
| 25 | 工作区扫描审计 | pytest（离线可验） | ☐ |

---

## 附录 A：环境变量速查

### 必需变量

| 变量 | 说明 | 示例 |
|------|------|------|
| `TAIYIFLOW_BASE_URL` | 平台基址 | `http://127.0.0.1:7860` |
| `TAIYIFLOW_API_KEY` | 接入凭证（值经环境变量注入） | — |
| `TAIYIFLOW_FLOW_ID` | 目标 Flow ID | `cc0d4d2f-...` |

### 可选变量（联调测试）

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `TAIYIFLOW_IT_CREDENTIAL_HEADERS` | 直连后端身份头 | — |
| `TAIYIFLOW_IT_CLIENT_TYPE` | 覆盖 client_type | — |
| `TAIYIFLOW_IT_HTTP_TIMEOUT` | HTTP 读超时（秒） | — |
| `TAIYIFLOW_IT_TOKEN_FILE` | SSO 令牌文件路径 | — |
| `TAIYIFLOW_IT_PRINCIPAL_CREDENTIAL` | tyac- 接入凭证 | — |
| `TAIYIFLOW_IT_TIMEOUT` | 单步超时（秒） | 120 |

### 可选变量（Worker 部署）

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `TAIYIFLOW_WORKER_ID` | Worker 标识 | `python-worker-1` |
| `TAIYIFLOW_DISPLAY_NAME` | 展示名称 | `Python Digital Worker` |
| `TAIYIFLOW_AUTH_TYPE` | 认证形态 | `api_key` |
| `TAIYIFLOW_RECOVERY_POLICY` | 恢复策略 | `auto` |
| `TAIYIFLOW_PERMISSION_POLICY` | 权限策略 | `confirm` |
| `TAIYIFLOW_EXECUTION_CONCURRENCY` | 并发任务数 | `3` |
| `TAIYIFLOW_HEALTH_CHECK_PORT` | 健康检查端口 | `8081` |
| `TAIYIFLOW_BUILTIN_TOOLS` | 内置工具开关 | `false` |
| `TAIYIFLOW_BROWSER_MODE` | 浏览器模式 | `disabled` |

---

## 附录 B：与 Java SDK 对照

| 维度 | Java SDK | Python SDK |
|------|----------|------------|
| CLI 入口 | `DigitalWorkerMain` | `taiyiagent-worker` |
| 配置文件 | `deploy/worker.yml` | `deploy/worker.yml`（格式对齐） |
| 容器构建 | `Dockerfile` + `BUILD.yaml` | `Dockerfile` + `BUILD.yaml` |
| 镜像名 | `snz1.cn/taiyiflow/javasdk-worker` | `snz1.cn/taiyiflow/pythonsdk-worker` |
| 健康检查 | 无 | 端口 8081（`/health`） |
| 联调脚本 | 无 | `scripts/integration/`（6 个脚本） |
| 集成测试 | 无独立标记 | `pytest -m integration` |
| 凭证管理 | Secret 注入环境变量 | Secret 注入环境变量（对齐） |
| systemd 单元 | — | `deploy/taiyiflow-worker@.service` |
| 持久卷 | `worker` + `runtime-state` | `worker` + `state`（对齐） |

---

## 附录 C：故障排查

| 现象 | 排查方向 |
|------|---------|
| Worker 启动即退出 | 检查 `TAIYIFLOW_API_KEY` 是否设置；检查 `worker.yml` 占位符是否全部有值 |
| 握手超时 | 检查 `base-url` 是否可达；检查防火墙/端口 |
| 401 未授权 | SSO 令牌过期，重跑 `fetch_sso_token.py`；检查 `auth.type` 是否匹配 |
| 403 接入凭证 | tyac- 凭证只能用于协同 WS，不能用于 REST `/api/v1/client/*` |
| 健康检查不通 | 容器内 `health_check.host` 须为 `0.0.0.0`（非 `127.0.0.1`） |
| 任务不执行 | 检查平台 presence 是否在线；检查 `recovery-policy` 配置 |
| 容器 OOM | 调整 `execution.concurrency` 或增加容器内存限制 |