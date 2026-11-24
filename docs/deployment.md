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

发布到 PyPI 需要仓库变量 `PUBLISH_TO_PYPI` 为 `true`、secret `PYPI_API_TOKEN` 与 `pypi` 环境，默认关闭。组织仓库使用 gitleaks 需要配置 `GITLEAKS_LICENSE` secret。仓库镜像到其他托管平台时，GitHub 工作流不会随之运行，流水线状态以实际运行结果为准。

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

经 Dashserv 网关接入平台时，SDK 的鉴权方式不变：REST 使用 Bearer 令牌，对话 WS 使用 `__TOKEN__` query。网关负责注入 `X-Credential-Username`、`X-Credential-Userid`、`X-User-Scope`、`X-App-Id` 身份头，SDK 与 Worker 不伪造这些头；直连部署需要附加凭证头时使用构造层 `credential_headers`。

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
| `time` | UTC ISO 8601 时间（毫秒） |
| `level` | `DEBUG`、`INFO`、`WARNING`、`ERROR`、`CRITICAL` |
| `logger` | logger 名称，Worker 主流程为 `taiyiagent.worker` |
| `message` | 已脱敏的日志文本 |
| `exception` | 仅异常记录出现，已脱敏的堆栈 |

日志级别由环境变量 `LOG_LEVEL` 控制，默认 `INFO`，取值非法时进程以退出码 2 结束。脱敏覆盖 `__TOKEN__=` 查询参数值、`Authorization: Bearer` 凭证和 `api_key=` / `api-key:` 形式的键值；其他自由文本中出现的密钥不会被识别，业务扩展与 Hook 不得把令牌写入日志。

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

## 文档部署边界

本仓库提供文档构建脚本与 Worker 容器、进程管理样例，不包含 Java SDK 的 Spring Boot、Nginx 或文档站点容器配置。目标部署拓扑与运维策略应由使用方根据实际平台确定。
