# 构建与部署

当前版本为 `0.1.0`，处于发布候选验收阶段，不表示已经发布。未经明确授权，仓库工具不会创建提交、推送、发布包或部署 Worker。

## Python 包构建

```bash
python -m pip install -e '.[dev]'
python -m build
```

构建产物位于 `dist/`。发布前应在干净虚拟环境分别安装并检查 wheel 与 sdist，不要把当前开发环境测试通过等同于目标部署平台验收。

## 持续集成

`.github/workflows/` 提供三条流水线：

| 工作流 | 触发 | 内容 |
|--------|------|------|
| `ci.yml` | 推送 main、拉取请求 | Python 3.12/3.13 × Ubuntu/macOS 矩阵：Ruff、Mypy、离线测试与 82% 覆盖率门禁；另有提交历史密钥扫描（gitleaks）与依赖漏洞审计（critical 阻断，其余列出） |
| `build.yml` | 推送 `v*` 标签、手动 | 校验标签与包版本一致，构建 wheel 与 sdist，在干净虚拟环境安装校验，生成 CycloneDX SBOM 并上传产物；发布 PyPI 为可选步骤 |
| `docs.yml` | 推送 main 的 `docs/**`、涉及 `docs/**` 的拉取请求、手动 | 构建文档；只有非拉取请求触发时部署到 GitHub Pages |

发布到 PyPI 需要仓库变量 `PUBLISH_TO_PYPI` 为 `true`、secret `PYPI_API_TOKEN` 与 `pypi` 环境，默认关闭。密钥扫描直接安装开源 gitleaks CLI（固定版本）执行，不使用 `gitleaks-action@v2`（该 action 对组织所属仓库要求 `GITLEAKS_LICENSE` secret），因此无需额外配置许可。仓库镜像到其他托管平台时，GitHub 工作流不会随之运行，流水线状态以实际运行结果为准。

本地依赖审计与 SBOM：

```bash
python -m pip install -e '.[audit]'
make audit
make sbom
```

## 发布流程

1. 在 main 分支、工作区干净时执行 `PYTHON=.venv/bin/python scripts/release.sh <版本号>`。脚本依次完成：更新 `pyproject.toml` 与 `__version__` → 在 `CHANGELOG.md` 的 `[Unreleased]` 下建立版本小节并填写日期 → Ruff、Mypy 与覆盖率门禁测试 → 构建 wheel 与 sdist → 两个干净虚拟环境分别安装并校验版本 → 生成 `dist/sbom.cdx.json`。演练模式下版本文件会还原，只保留 `dist/`。
2. 确认后执行 `scripts/release.sh <版本号> --tag`：重复上述步骤，提交版本文件并创建注解标签 `v<版本号>`。脚本不推送。
3. 手动推送提交与标签，触发 `build.yml`。本地直接上传使用 `--tag --upload`（需安装 twine）。

发布前应完成[质量验证与验收](verification.md)中的真实环境联调；0.x 版本的破坏性变更须在 `CHANGELOG.md` 中标注。

## 文档站点

文档使用 VitePress、本地搜索与 Mermaid，界面文案和导航为中文。

```bash
npm --prefix docs install
npm --prefix docs run docs:dev
npm --prefix docs run docs:build
npm --prefix docs run docs:preview
```

默认发布目录为 `/taiyi/pythonsdk/docs/`，与 Java SDK 的 `/taiyi/javasdk/docs/` 采用相同的 `/taiyi/<sdk>/docs/` 路径规则。本地开发服务器和构建预览也使用该目录。

需要发布到其他子路径时，通过环境变量覆盖：

```bash
VITEPRESS_BASE_PATH=/your-docs-path/ npm --prefix docs run docs:build
```

GitHub Pages 形式可使用：

```bash
npm --prefix docs run docs:build:gh
```

构建输出为 `docs/.vitepress/dist`。无 `.git` 的构建环境自动禁用 lastUpdated，避免调用 git 失败。

## Worker 部署约束

1. 同一 workerId 只运行一个实例，不依赖 SDK 做选主或 fencing。
2. 使用独立低权限系统用户；Shell 与 MCP cwd 不是操作系统沙盒。
3. workspace、state 与加密凭证分目录管理，凭证和密钥位于 workspace 外。
4. API Key、JWT、persistentToken 和 CDP Authorization 通过受控密钥系统或环境变量注入。
5. 配置有界并发、队列、Outbox、超时和 drain，不改成无界值。
6. 平台不可达或任务状态不明时等待对账，不以重跑任务修复回报失败。
7. 对日志、异常、诊断和监控系统统一脱敏。
8. 真实 Chromium/CDP、MCP server、第三方身份与 SSO 分别验收。

## Dashserv 服务融合网关

经 Dashserv 网关接入平台时，SDK 的鉴权方式不变：REST 使用 Bearer 令牌，对话 WS 使用 `__TOKEN__` query；协同 WS 同时携带 `__TOKEN__` query 和 `Authorization: Bearer` 头（生产网关对协同 WS 握手只认 Bearer 头，不识别 `__TOKEN__` query；query 保留以兼容直连后端场景，对齐 Java SDK R5 修复）。网关负责注入 `X-Credential-Username`、`X-Credential-Userid`、`X-User-Scope`、`X-App-Id` 身份头，SDK 与 Worker 不伪造这些头；直连部署需要附加凭证头时使用构造层 `credential_headers`。注意：直连后端（不经网关）时，协同 WS 的身份解析只读取凭证头，`__TOKEN__` query 不会转换为身份；此场景必须通过 `credential_headers` 提供 `X-Credential-Username` 等凭证头，否则连接会停留在已握手但未就绪状态。

`X-App-Id` 是网关注册的**调用身份 code**（Dashserv consumer 的 `username`），不是应用代码。后端按 `GET {gateway_dashserv_api_url}/consumers/{code}` 解析调用身份，服务账号名取解析出的 `app_code`。校验链任一环节失败均返回 401「服务账号或关联应用无效」：

1. consumer 存在、`enabled=true` 且 `app_code` 非空；
2. 同名内置用户（如存在）必须有 userid、处于激活状态且非超级用户；
3. XEAI 功能开关存在且启用（XEAI 关闭时即使 consumer 健康也 401）；
4. 关联应用存在且启用；外部账号（如存在）必须启用。

网关不可达、响应非 JSON 或信封非法属于「服务不可用」，后端抛出异常向上传播，与「身份不存在」严格区分，不表现为 401。调用身份解析结果缓存 60 秒（含不存在等负结果），管理接口请求超时 5 秒。

后端相关配置（`services/settings`，部署侧维护，SDK 不读取）：

| 配置键 | 默认值 | 说明 |
|--------|--------|------|
| `gateway_dashserv_api_url` | `http://localhost:9088/gateway/dashboard/api/admin` | 管理接口地址；置空时调用身份直接判无效 |
| `gateway_dashserv_token` | 空 | 调用方标识；为空时管理请求不带 Authorization |
| `gateway_dashserv_private_key` | 空 | 签名私钥（PEM/单行 PEM/裸 base64）；非 RS 算法按对称密钥原文使用 |
| `gateway_dashserv_access_algorithm` | `RS256` | 管理令牌签名算法；配置私钥后以 `iss`/`exp` claims 签发 JWT |
| `gateway_dashserv_token_expires` | `600` | 管理令牌有效期（秒） |

## Worker 健康检查

健康检查端点默认关闭，由 `worker.yml` 的 `health_check` 段启用：

```yaml
health_check:
  port: 8081          # 0 为禁用（默认）
  host: 127.0.0.1     # 默认仅监听本机回环地址
```

- 只响应 `GET /health`（含 `/health/`），其他路径或方法返回 404；请求头超过 8 KiB 或 10 秒内未发完的连接直接断开。
- 进程存活期间始终返回 200，平台不可达时为 `degraded`。它只表示进程存活，不表示可以接任务；就绪状态以 `connected` 为 `true` 和平台 presence 为准。
- 响应为 JSON，不含令牌与凭证：

| 字段 | 说明 |
|------|------|
| `status` | `ok`（协同连接在线）、`degraded`（未连接）、`stopping`（正在关闭） |
| `state` | Worker 状态机状态，例如 `online`、`offline` |
| `connected` | 协同连接是否在线 |
| `active_tasks` | 在途任务数 |
| `outbox_pending` | 待补传的 Outbox 记录数 |
| `last_heartbeat_at` | 最近一次建连成功或收到协同数据的 UTC 时间；从未连上时为 `null` |

容器内默认的 `127.0.0.1` 无法经端口映射访问，需改为 `host: 0.0.0.0` 并只在编排层限制暴露范围（示例见 `deploy/worker.yml`）。

## Worker 日志

`taiyiagent-worker` 命令把 `taiyiagent` 下的日志以每行一个 JSON 对象输出到 stdout；作为库嵌入时 SDK 不配置全局 logging，由调用方自行决定输出。

| 字段 | 说明 |
|------|------|
| `timestamp` | UTC ISO 8601 时间（毫秒） |
| `level` | `DEBUG`、`INFO`、`WARNING`、`ERROR`、`CRITICAL` |
| `logger` | logger 名称，Worker 主流程为 `taiyiagent.worker` |
| `message` | 已脱敏的日志文本 |
| `exception` | 仅异常记录出现，已脱敏的堆栈 |
| `session_id` / `run_id` / `tool_name` / `duration_ms` | 仅当日志调用通过 `extra=` 显式提供时出现 |

嵌入应用可用同一格式化能力自行接管输出：

```python
from taiyiagent import setup_json_logging

setup_json_logging("INFO")  # 默认 stdout，可传 stream= 指定目标
```

该函数只配置 `taiyiagent` 命名 logger（级别、`propagate=False`、替换 handler），不触碰 root logger；SDK 库代码任何路径都不会自动调用它。

日志级别由环境变量 `LOG_LEVEL` 控制，默认 `INFO`，取值非法时进程以退出码 2 结束。脱敏覆盖 `__TOKEN__=` 查询参数值、`Authorization: Bearer/Basic` 凭证、`api_key` / `access_token` / `persistent_token` 的键值与 JSON 形式（含 `-` 连字符变体），以及 URL userinfo；其他自由文本中出现的密钥不会被识别，业务扩展与 Hook 不得把令牌写入日志。

## Worker 停止顺序

SIGTERM/SIGINT 之后的顺序固定为：停止接收新任务 → 等待在途任务（上限 `execution.drain-timeout`，默认 30 秒）并回报终态 → 关闭协同连接 → 释放资源。drain 超时会触发 `on_error("drain", TimeoutError)` 诊断事件，其余任务被取消并回报 cancelled。启动阶段收到停止信号会取消连接等待并正常退出（退出码 0）；平台在 `execution.connect-timeout` 内不可达时以退出码 2 结束。

容器停止宽限期（`stop_grace_period`）与 systemd `TimeoutStopSec` 必须大于 `execution.drain-timeout` 加上回报终态所需的时间，否则进程会被强杀，在途任务只能等待重启后的对账。

## Worker 容器与进程管理

仓库提供 `Dockerfile`、`docker-compose.yml`、`deploy/worker.yml`、`deploy/worker.env.example` 与 `deploy/taiyiflow-worker@.service`。镜像为两阶段构建：`python:3.12-slim` 中构建 wheel，运行阶段只安装 `taiyiflow-sdk[worker]`，以非 root 用户 `taiyiflow`（uid 10001）运行，`SIGTERM` 为停止信号。`docker.io` 不可达时通过 `--build-arg BASE_IMAGE=<镜像仓库>/python:3.12-slim` 指定基础镜像。

身份校验适配器必须由使用方实现（见[数字员工](digital-worker.md#身份与扩展-spi)）。镜像把 `/extensions` 加入 `PYTHONPATH`，把业务适配器只读挂载到该目录，并在 `worker.yml` 的 `extensions` 中按 `module:attribute` 引用。

```bash
cp deploy/worker.env.example deploy/worker.env   # 填入密钥，该文件已被 Git 忽略
docker build -t taiyiflow-worker:local .
docker compose up -d
docker compose stop                              # 等待 drain 后停止
```

systemd 使用模板单元，每个 workerId 一个实例，例如 `taiyiflow-worker@python-worker-1`：

```bash
sudo useradd --system --home-dir /var/lib/taiyiflow-worker --shell /usr/sbin/nologin taiyiflow
sudo mkdir -p /opt/taiyiflow-worker /var/lib/taiyiflow-worker /var/lib/taiyiflow-worker-state /etc/taiyiflow-worker
sudo python3 -m venv /opt/taiyiflow-worker
sudo /opt/taiyiflow-worker/bin/pip install 'taiyiflow-sdk[worker]'
sudo cp deploy/taiyiflow-worker@.service /etc/systemd/system/
# /etc/taiyiflow-worker/<实例>.yml 与 <实例>.env 的属主为 taiyiflow，权限 0600
sudo systemctl daemon-reload
sudo systemctl enable --now taiyiflow-worker@python-worker-1
```

单元启用了 `ProtectSystem=strict`：使用 Shell、MCP 工作目录或技能目录时，需要把相应目录加入 `ReadWritePaths`；使用本机 Chromium 时还需要放宽 `PrivateDevices` 等隔离项。

容器与 systemd 样例已在本地完成构建与停机冒烟（平台不可达场景）；接入真实平台后的 drain、回报与恢复仍待联调，见[质量验证与验收](verification.md)。

## Kubernetes 部署

Worker 是常驻单实例进程，K8s 部署要点：

1. **单实例**：同一 workerId 只运行一个 Pod。使用 `replicas: 1` 且 `strategy.type: Recreate`（滚动更新会短暂双实例，触发平台踢出与任务竞争），或每 workerId 一个 StatefulSet 单副本。
2. **探针语义**：`/health` 返回 200 只表示进程存活。存活探针看 HTTP 200 即可；就绪探针必须检查响应体 `connected` 字段，否则平台断连期间流量调度会误判就绪。
3. **停止宽限**：`terminationGracePeriodSeconds` 必须大于 `execution.drain-timeout` 加终态回报时间（例如 drain 30 秒时设 60 秒以上）。
4. **目录分离**：workspace、state、加密凭证分别挂载；凭证 Secret 只读挂载到 workspace 外路径。

示例（探针与停止宽限部分）：

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: taiyiflow-worker-1
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels: { app: taiyiflow-worker-1 }
  template:
    metadata:
      labels: { app: taiyiflow-worker-1 }
    spec:
      terminationGracePeriodSeconds: 60
      containers:
        - name: worker
          image: your-registry/taiyiflow-worker:0.1.0
          ports:
            - containerPort: 8081
          livenessProbe:
            httpGet: { path: /health, port: 8081 }
            periodSeconds: 30
            failureThreshold: 3
          readinessProbe:
            exec:
              command:
                - python
                - -c
                - |
                  import json, urllib.request, sys
                  body = json.load(urllib.request.urlopen("http://127.0.0.1:8081/health", timeout=5))
                  sys.exit(0 if body.get("connected") else 1)
            periodSeconds: 15
            failureThreshold: 4
          envFrom:
            - secretRef: { name: taiyiflow-worker-secrets }
          volumeMounts:
            - { name: config, mountPath: /etc/taiyiflow-worker, readOnly: true }
            - { name: workspace, mountPath: /var/lib/taiyiflow/worker }
            - { name: state, mountPath: /var/lib/taiyiflow/state }
      volumes:
        - { name: config, configMap: { name: taiyiflow-worker-config } }
        - { name: workspace, emptyDir: {} }
        - { name: state, emptyDir: {} }
```

`worker.yml` 中 `health_check.host` 需为 `0.0.0.0`（容器内回环地址无法被 kubelet 探测），暴露范围由 NetworkPolicy/Service 限制。state 用 `emptyDir` 时 Pod 重建即丢失 Outbox——这是可接受的：平台是任务与结果的权威，重启后靠对账恢复；若希望减少重启后的补传窗口，可为 state 使用持久卷，但同一 workerId 的卷不可被两个 Pod 同时挂载。

## 日志收集与监控告警

### 日志收集

Worker CLI 输出每行一个 JSON 对象到 stdout（字段见 [Worker 日志](#worker-日志)），容器与 systemd 环境无需额外配置：

- **K8s**：由节点日志代理（Fluent Bit / Vector 等）按 JSON 解析 `time`/`level`/`logger`/`message`；`exception` 字段保留为独立字段便于检索。
- **systemd**：journald 直接收录，`journalctl -u taiyiflow-worker@<实例> -o cat` 输出原始 JSON 行。
- 作为库嵌入时 SDK 不配置全局 logging，由调用方把 `taiyiagent` logger 接入自己的日志管线。

脱敏在 SDK 侧完成（`__TOKEN__`、`Authorization: Bearer/Basic`、`api_key` / `access_token` / `persistent_token` 键值与 JSON 形式、URL userinfo），但只覆盖已知模式；业务扩展与 Hook 不得把令牌写入日志，收集侧无需也不应尝试「还原」脱敏字段。

### 监控指标与告警建议

SDK 提供可选的 OpenTelemetry 集成（`otel` extra），导出 `chat_duration`、`tool_duration`、`ws_reconnect_count`、`outbox_depth` 四个指标与五类 span，需显式 `taiyiagent.otel.setup(agent)` 启用，详见[可观测性](observability.md#opentelemetry)。未启用时可先基于健康检查与日志建立基线监控：

| 信号 | 来源 | 告警建议 |
|------|------|----------|
| 协同连接断开 | `/health` 的 `connected=false` 持续 | 超过重连窗口（如 5 分钟）告警 |
| 在途任务堆积 | `/health` 的 `active_tasks` 逼近 `execution.concurrency` | 持续打满且平台派单积压时扩容 workerId（不是加副本） |
| Outbox 积压 | `/health` 的 `outbox_pending` 持续增长 | 说明回报链路长期不可用，优先修连接 |
| 心跳陈旧 | `/health` 的 `last_heartbeat_at` | 与当前时间差超过静默检测窗口时告警 |
| 终态回报不确定 | 日志中 `report_unknown` | 出现即告警，人工对账，禁止自动重跑 |
| 授权拒绝 | 日志/异常 `license_expired`、`license_terminal_limit` | 出现即通知运维，SDK 不会自动重试 |
| drain 超时 | `on_error("drain", TimeoutError)` 诊断事件 | 出现即检查停止宽限配置 |

嵌入应用可注册 `WorkerHook` 把事件接入自己的告警系统。除既有 `on_ready`/`on_task_start`/`on_task_finish`/`on_task_waiting`/`on_error`/`on_stop` 外，统一观察点 `on_event(WorkerEvent)` 覆盖四类事件（`WorkerEventKind`）。`on_task_waiting(task_id, waiting_call_ids)` 在默认任务路由的会话进入工具挂起冻结时本地单次通知（防重，任务保持 RUNNING，见[数字员工](digital-worker.md)）：

| kind | action | detail 关键字段 |
|------|--------|-----------------|
| `connection` | `connected` / `disconnected` / `kicked` / `refused` | `reason`（kicked）、`error` + 脱敏 `message`（refused） |
| `task` | `started` / `finished` | `task_id`、`task_kind`、`state`（finished） |
| `outbox` | `flushed` / `flush_failed` | `reported`/`pending`/`dead_letter`/`reconciled` 计数；失败时 `error` + 脱敏 `message` |
| `error` | 阶段名（`start`/`task`/`drain`/`report-outbox`/`hook`） | `error` 类名 + 脱敏 `message` |

```python
from taiyiagent.worker import WorkerEvent, WorkerEventKind, WorkerHook


class AlertHook(WorkerHook):
    async def on_event(self, event: WorkerEvent) -> None:
        if event.kind is WorkerEventKind.OUTBOX and event.action == "flushed":
            if event.detail.get("dead_letter"):
                notify_ops("outbox dead letters", event.detail)
```

事件是只读快照，不含令牌、凭证或工具结果正文；回调异常只记 warning，不影响执行、重连与回报。上表信号既可从 `on_event` 订阅，也可继续用 `/health` 轮询。

## 升级与回滚

1. **升级前**：阅读 `CHANGELOG.md`；0.x 阶段 minor 版本可能含破坏性变更。确认新版本与后端协议兼容（见[传输协议参考](protocol.md)）。
2. **排空再切换**：先停止旧实例接新任务并等待 drain 完成（SIGTERM → 有界 drain → 终态回报），再启动新版本。不要在任务执行中直接强杀。
3. **状态兼容**：workspace 不保存权威业务结果；state 中的 Outbox 记录是瞬态的，跨版本不保证格式兼容——升级窗口内让 Outbox 尽量清空（`outbox_pending=0`），残留记录由平台对账兜底。加密凭证存储独立于版本升级，不要删除或迁移进 workspace。
4. **回滚**：保留旧版本镜像/虚拟环境。回滚同样走「排空 → 切换」；任务与结果以平台为权威，回滚后 Worker 重连对账即可，不需要本地数据迁移。
5. **验证**：升级后确认 `/health` 的 `connected=true`、平台 presence 在线、一次真实任务的派单-执行-回报闭环，再宣布完成。

## 平台支持矩阵

**Linux / macOS 优先，Windows 实验性支持。** Windows 下已知差异（未做专门验证，不进 CI 必过矩阵）：

- 后台进程清理只结束主进程（`process.kill()`），不杀进程树；
- CLI 无法使用 `add_signal_handler`，依赖 `KeyboardInterrupt` 退出，drain 行为与 POSIX 信号路径不完全一致；
- systemd 部署样例不适用，需使用方自行选择 Windows 服务包装。

生产部署建议 Linux（容器或 systemd）；Windows 仅建议开发调试使用。

## 文档部署边界

本仓库提供文档构建脚本与 Worker 容器、进程管理样例，不包含 Java SDK 的 Spring Boot、Nginx 或文档站点容器配置。目标部署拓扑与运维策略应由使用方根据实际平台确定。
