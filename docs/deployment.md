# 部署

本页面向要把 TaiyiFlow Python SDK 投入运行环境的后台开发者：把 SDK 作为库嵌入已有服务，或把 `DigitalWorker` 作为常驻进程运行。仓库提供容器镜像定义、Compose 与 systemd 样例，以及健康检查、日志与停止顺序所需的全部开关；目标拓扑、网络策略与密钥管理由使用方在自己的基础设施上确定。

## 部署形态

SDK 有三种运行形态，它们共用同一套协议实现，区别只在于由谁负责进程生命周期：

| 形态 | 入口 | 适用场景 | 进程由谁管理 |
|------|------|----------|--------------|
| 作为库嵌入 | `TaiyiAgent`、`AgentSession` | 已有 asyncio 服务需要调用平台智能体（对话、工具、媒体理解），不需要接收平台派单 | 宿主应用 |
| 独立 Worker 进程 | `taiyiagent-worker` 命令或 `DigitalWorker` 上下文管理器 | 数字员工：常驻在线，接收平台派单、定时任务、通知与子任务 | systemd、容器编排或应用自身 |
| 文档站点 | VitePress 构建 | 发布本站文档，与 SDK 运行时无关 | 静态站点托管 |

Worker 进程可以裸跑在虚拟环境里（systemd 模板单元），也可以运行在容器中（仓库的 `Dockerfile`、`docker-compose.yml`）或 Kubernetes 上。三种方式运行的是同一个 `taiyiagent-worker` 命令，读取同一份 `worker.yml`，差别只在挂载、权限和停止宽限的配置方式。

下图是一个典型的 Worker 部署拓扑：Worker 主动向平台发起出站连接，平台不主动连入 Worker。

```mermaid
flowchart LR
    subgraph client["使用方内网"]
        envfile["worker.env：密钥所在环境变量"]
        yml["worker.yml：非敏感配置"]
        ext["/extensions：身份与任务适配器（只读）"]
        ws["workspace / state 目录"]
        worker["taiyiagent-worker 进程（单实例）"]
        probe["探针 / 监控：GET /health"]
    end
    envfile -.-> worker
    yml -.-> worker
    ext -.-> worker
    worker --- ws
    probe -->|"127.0.0.1:8081"| worker
    worker -->|"HTTPS REST /api/v1/*"| platform["TaiyiFlow 平台或 Dashserv 网关"]
    worker -->|"WSS 协同通道"| platform
    platform -->|"任务派发、通知、恢复指令"| worker
```

## 进程生命周期

Worker 进程从启动到退出的顺序是固定的，理解它有助于配置探针、停止宽限与告警：

1. 读取 `--config` 指定的 YAML（默认取环境变量 `TAIYIFLOW_WORKER_CONFIG`，再默认为当前目录的 `worker.yml`），把**进程环境变量**作为密钥来源解析配置；配置非法即退出。
2. 按 `LOG_LEVEL` 初始化 JSON 日志（默认 `INFO`）。
3. 若 `health_check.port` 非 0，先监听健康检查端口。
4. 执行启动序列：认证 → 身份登记与校验 → 建立协同连接 → 等待平台 `connection.ready`。该序列整体受 `execution.connect-timeout`（默认 15 秒）约束。
5. 进入在线状态：接收派单、执行任务、回报状态；平台断连时按内置策略重连并对账。
6. 收到 `SIGTERM` / `SIGINT`，或被平台踢出下线时，进入关闭序列（见[信号处理与优雅停机](#信号处理与优雅停机)）。

退出码约定：

| 退出码 | 含义 |
|--------|------|
| `0` | 正常退出：收到停止信号（含启动阶段收到信号），或被平台踢出后本地关闭 |
| `2` | 启动失败：配置非法、`LOG_LEVEL` 非法、扩展加载失败、密钥缺失、平台在连接超时内未就绪、网络或系统错误 |
| `130` | 终端中断（`KeyboardInterrupt`） |

systemd 样例使用 `Restart=on-failure`，因此退出码 `2` 会在 `RestartSec` 后重启，而退出码 `0` 不会。

## 运行环境与网络要求

- Python 3.12 或更高版本。核心依赖只有 `httpx`、`pydantic`、`PyYAML`、`websockets`。
- `worker` extra（`cryptography`）用于 YAML 配置与加密凭证存储；`browser` extra（`playwright`）用于浏览器工具；`otel` extra 用于 OpenTelemetry。按需安装，核心包不依赖它们。
- Worker 只需要**出站**访问，不需要任何入站端口（健康检查端口只建议对编排层开放）。需要可达的目标：

| 目标 | 用途 |
|------|------|
| `base-url` 下的 `/api/v1/*` | REST：认证、`/api/v1/config`、任务与检查点查询、工具结果回填、文件上传 |
| `base-url` 下的协同 WebSocket（`/api/v1/agents/client/websocket`） | 任务派发、状态回报、通知、恢复指令；连接需保持长连接 |
| `auth-base-url`（可选） | persistentToken 的 SSO 盐值、交换与 401 换牌；须写到 `/xeai`（如 `https://gateway.example.com/xeai`），未配置时使用 `base-url` 源站下的 `/xeai` |
| `service-base-url`（可选） | 外部工具结果回填的服务通道；未配置时由 `base-url` 推导 |
| 允许访问的公网地址 | 仅当启用浏览器工具时，Chromium 的导航与页面子资源请求 |

经 Dashserv 网关接入时，REST、对话 WS 与协同 WS 均使用 `Authorization: Bearer` 头鉴权，详见[Dashserv 服务融合网关](#dashserv-服务融合网关)。

## 配置参考

`worker.yml` 的键使用 kebab-case（加载时也接受把 `-` 写成 `_`）。时长类字段接受数字秒或 ISO-8601 `PT` 格式（如 `PT30S`、`PT20M`、`PT1H`）。下面的默认值来自 `WorkerConfig`：

| 键 | 默认值 | 说明 |
|----|--------|------|
| `base-url` | 必填 | 平台地址 |
| `workspace` | 必填 | 会话工作区根目录；文件、Shell、截图与技能都在其下 |
| `state-dir` | 无 | Outbox 落盘目录，同时保存会话工作区归属（`session-owners.json`，重启后恢复的会话仍落在来源用户共用的工作区）；不配置时两者都只在内存中，进程重启即丢失 |
| `service-base-url` / `auth-base-url` | 空 | 见上节 |
| `login-path-patterns` | 空 | REST 登录重定向判定使用的登录路径片段；声明后替换内置的 `/login` |
| `collaboration-client-type` | 按认证形态推导 | 协同握手类型：`text` / `agentbot` / `assistant` |
| `client-id` / `device-id` | 自动生成 | 终端标识；留空时 `client-id` 取随机 UUID，`device-id` 取认证的设备标识 |
| `recovery-policy` | `auto` | 任务会话断连后的恢复策略 |
| `permission-policy` | `confirm` | 工具权限总策略 |
| `auth.type` | 必填 | `api_key` / `jwt` / `persistent_token` / `sso_ticket` / `rs256_private_key` |
| `auth.token-secret` | 空 | **环境变量名**，其值才是令牌（`rs256_private_key` 时为应用 token，作为令牌的 `iss`）；YAML 不保存令牌本身 |
| `auth.private-key-secret` | 空 | `rs256_private_key` 必填：RSA 私钥的环境变量名（PKCS#1/PKCS#8 PEM，或裸 base64 内容）；Worker 用它自签 5 分钟有效的 RS256 令牌，剩余不足 60 秒时自动重签 |
| `auth.credential-file` / `auth.key-file` | 无 | `persistent_token`、`sso_ticket` 必填：加密凭证文件与密钥文件，应位于 workspace 与 state 之外，且放在持久卷上 |
| `auth.principal-credential-secret` | 空 | 可选的接入凭证环境变量名（`tyac-` 开头的主体凭证） |
| `identity.worker-id` | 空 | 为空时需要 `extensions.worker-registrar` 向平台登记并取得身份 |
| `identity.display-name` / `role` / `abilities` | 空 / `collaboration_worker` / 空 | 平台展示名、角色与能力声明；只声明已实现的能力 |
| `identity.device-name` | 主机名截断到 64 字符 | 协同握手显示的设备名 |
| `identity.principal-id` | 按认证形态 | 会话归属主体；留空时 api_key/jwt 或带接入凭证的 Worker 使用平台在 `connection.ready` 宣告的主体 |
| `approval.channel` | `platform` | 审批通道：平台审批为默认，`local` 需要自行提供本地审批适配器 |
| `execution.concurrency` | `3` | 同时执行的任务数；之外还有固定容量的有界排队，排满后新派单被拒收 |
| `execution.connect-timeout` | `15` 秒 | 启动阶段等待协同连接就绪的上限 |
| `execution.drain-timeout` | `30` 秒 | 停止时等待在途任务本地收尾的上限 |
| `execution.request-timeout` | `30` 秒 | REST 请求超时 |
| `execution.stream-idle-timeout` | `1200` 秒 | 对话流允许的最长空闲时间；`0` 表示不限制 |
| `execution.tool-execution-timeout` | 无 | 单个工具调用的统一超时；不配置则由各工具自身决定 |
| `outbox.max-entries` / `max-entry-bytes` / `max-total-bytes` / `max-retries` | `1000` / `1048576` / `16777216` / `32` | Outbox 容量与重试上限 |
| `request.*` | 见 `deploy/worker.yml` | 任务会话首帧的默认请求字段（模型、推理、知识库、指令目录、`default-flow-id` 等） |
| `tools.*` | 全部关闭 | 内置工具、媒体、技能、浏览器、子任务与 `request_user_action` 的开关与限额 |
| `health_check.port` / `host` | `0` / `127.0.0.1` | 端口为 `0` 时不启动健康检查端点 |
| `extensions.*` | 空 | 适配器的 Python 导入路径，格式 `module:attribute` 或 `module.attribute`；`identity-validator` 为必填 |

要点：

- 密钥通过**环境变量名**间接引用。`token-secret: TAIYIFLOW_API_KEY` 表示启动时读取名为 `TAIYIFLOW_API_KEY` 的环境变量，缺失或为空会以退出码 `2` 结束。
- 数值有下界校验：并发、超时、Outbox 上限必须为正；非法值不会回落到默认值，而是直接拒绝启动。
- 保持各项有界。把并发、队列、Outbox 或超时改成无界或极大的值，会把平台限流与本地资源问题推迟成进程级故障。

## 容器镜像

`Dockerfile` 是两阶段构建：

1. **构建阶段**：在 `python:3.12-slim` 中执行 `python -m build --wheel`，从 `pyproject.toml` 与 `src/` 生成 wheel。
2. **运行阶段**：新的 `python:3.12-slim`，创建系统用户 `taiyiflow`（uid/gid 10001，无登录 shell），安装 `taiyiflow-sdk[worker,browser]`、`uv`、`git`、`ripgrep` 与 node 22，把 `deploy/worker.yml` 放到 `/config/worker.yml`，`STOPSIGNAL` 为 `SIGTERM`，入口为 `taiyiagent-worker`。

`.dockerignore` 是白名单：只有 `pyproject.toml`、`README.md`、`LICENSE`、`src/` 与 `deploy/worker.yml` 进入构建上下文。`.dockerignore`、`.git`、`deploy/worker.env`、`dist/` 等都不会被发送到守护进程，因此不会意外打进镜像。

运行时约定：

| 项 | 值 | 说明 |
|----|----|------|
| 用户 | `taiyiflow`（10001） | 非 root；只有 `/var/lib/taiyiflow` 归它所有 |
| `TAIYIFLOW_WORKER_CONFIG` | `/config/worker.yml` | 把配置以只读方式挂载到该路径 |
| `PYTHONPATH` | `/extensions` | 业务适配器目录，建议只读挂载 |
| 卷 | `/var/lib/taiyiflow/worker`、`/var/lib/taiyiflow/state` | workspace 与 Outbox 状态 |
| 端口 | `8081` | 仅当 `health_check.port: 8081` 时监听 |

镜像构建默认使用国内镜像源，可按网络环境用 `--build-arg` 覆盖（Compose 中对应 `build.args`）：

| 参数 | 默认值 | 用途 |
|------|--------|------|
| `BASE_IMAGE` | `docker.m.daocloud.io/library/python:3.12-slim` | 基础镜像；境外可改为 `python:3.12-slim` |
| `NODE_IMAGE` | `docker.m.daocloud.io/library/node:22-bookworm-slim` | 提供 node 22 二进制；境外可改为 `node:22-bookworm-slim` |
| `PIP_INDEX_URL` | `https://pypi.tuna.tsinghua.edu.cn/simple` | pip 安装依赖的包索引 |
| `APT_MIRROR` | `mirrors.tuna.tsinghua.edu.cn` | apt 换源用的主机名，须同时提供 Debian 与 Debian security 两个仓库 |
| `PLAYWRIGHT_DOWNLOAD_HOST` | `https://cdn.npmmirror.com/binaries/playwright` | Chromium 下载源；境外可改为 `https://playwright.azureedge.net` |
| `INSTALL_CHROMIUM` | `true` | 设为 `false` 时不安装 `browser` extra 与 Chromium（见下文） |

镜像默认自带与桌面端一致的常用工具：`git`、`node` 22、`python` 3.12、`rg`、`uv`（含 `uvx`），后台助理在容器里可以直接使用。默认构建参数 `INSTALL_CHROMIUM=true`，镜像同时自带 Playwright Chromium（与 Java、Node SDK 一致），`tools.browser.mode: HEADLESS` 开箱可用。

不需要浏览器时，构建时显式去掉以缩小镜像：

```bash
docker build --build-arg INSTALL_CHROMIUM=false -t taiyiflow-worker:slim .
```

默认构建会安装 `taiyiflow-sdk[worker,browser]` 和 Playwright 自带的 Chromium，版本与 Java SDK 的 Playwright 1.49.0 匹配。浏览器固定安装在 `PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers`，运行期不会联网下载。也可以自行扩展镜像安装 `taiyiflow-sdk[worker,browser]` 与 Chromium 运行依赖，或使用 `REMOTE_CDP` 模式连接外部浏览器（见[浏览器工具](browser.md)）。

## 健康检查

健康检查端点默认关闭，由 `health_check` 段启用：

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
| `state` | Worker 状态机状态，例如 `online`、`busy`、`paused`、`offline` |
| `connected` | 协同连接是否在线 |
| `active_tasks` | 在途任务数 |
| `outbox_pending` | 待补传的 Outbox 记录数 |
| `last_heartbeat_at` | 最近一次建连成功或收到协同数据的 UTC 时间；从未连上时为 `null` |

容器内默认的 `127.0.0.1` 无法经端口映射访问，需改为 `host: 0.0.0.0` 并只在编排层限制暴露范围（示例见 `deploy/worker.yml`）。

## 信号处理与优雅停机

`taiyiagent-worker` 为 `SIGTERM` 与 `SIGINT` 注册处理函数（Windows 上无法注册信号时依赖 `KeyboardInterrupt`）。收到信号后不会再接收新任务，并按下面的顺序关闭：

```mermaid
sequenceDiagram
    participant P as 平台
    participant W as Worker 进程
    participant T as 在途任务
    Note over W: 收到 SIGTERM，状态转为 PAUSED
    W->>W: detach_all：本地脱离在途任务
    W->>T: 中断本地会话执行（不向平台发起取消）
    Note over W,T: 冻结中的运行保持服务端冻结状态
    W->>W: 等待在途任务收尾，上限 drain-timeout
    alt 超时
        W->>W: 触发 on_error("drain", TimeoutError)
        W->>W: 本地强制取消剩余协程（最多再等 5 秒）
    end
    W->>P: 关闭协同连接
    W->>W: 释放会话、Outbox、REST 客户端与认证资源
    Note over W: 调用 on_stop，退出码 0
```

关于这条链路，需要明确三点：

1. **停机不取消平台任务，也不回报终态。** 停止或重启单实例时，SDK 只做本地脱离：在途任务在平台侧保持 `running`（冻结中的保持冻结），重启后由对账与恢复机制重新接管。只有用户或平台发起的取消才会走取消通道并回报 `cancelled`。因此「先停再起」不会把进行中的任务判成失败。
2. **drain 只等待本地收尾。** `execution.drain-timeout` 是等待在途协程退出、刷新 Outbox 的时间，不是任务继续执行的时间。超时会触发 `on_error("drain", TimeoutError)` 诊断事件，随后剩余协程被本地取消；平台任务状态不受影响。
3. **宽限期要留足。** 容器 `stop_grace_period` 与 systemd `TimeoutStopSec` 应大于 `execution.drain-timeout` 加上关闭连接与刷新 Outbox 的时间。仓库样例在 drain 为 30 秒时统一取 45 秒；调大 `drain-timeout` 时必须同步调大这两项，否则进程会被强杀，未及落盘的 Outbox 记录只能依赖平台对账。

启动阶段收到停止信号会取消连接等待并正常退出（退出码 0）；平台在 `execution.connect-timeout` 内不可达时以退出码 2 结束。

## 单实例约束

同一个 workerId 只能运行一个实例。原因有三：

- **平台按 workerId 维持一条协同连接。** 第二个实例以相同身份建连时，平台会向旧连接发送 `connection.kicked`，旧实例随即本地关闭并退出。两个实例会互相踢出，连接反复中断。
- **本地状态没有跨进程协调。** 会话句柄、后台进程注册表、工具检查点与 Outbox 都保存在进程内或该实例的 state 目录中，SDK 不提供选主、fencing 或分布式锁，两个实例同时写同一目录会互相破坏。
- **任务按 flow + session 串行。** 两个实例同时认领同一会话的任务会产生执行竞争与重复副作用。

部署层必须保证单实例：systemd 每个实例名一个单元；Kubernetes 使用 `replicas: 1` 且 `strategy.type: Recreate`，或每个 workerId 一个单副本 StatefulSet；滚动更新策略会短暂出现两个实例。需要扩容时新增 workerId，而不是给同一个 workerId 加副本。

## 使用 systemd 运行

仓库提供模板单元 `deploy/taiyiflow-worker@.service`，每个实例名对应 `/etc/taiyiflow-worker/<实例>.yml` 与 `<实例>.env`：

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

单元文件的关键设置：

| 设置 | 作用 |
|------|------|
| `Environment=TAIYIFLOW_WORKER_CONFIG=/etc/taiyiflow-worker/%i.yml` | 每个实例一份配置 |
| `EnvironmentFile=/etc/taiyiflow-worker/%i.env` | 密钥以环境变量注入，不出现在单元文件中 |
| `TimeoutStopSec=45`、`KillSignal=SIGTERM`、`KillMode=mixed` | 停止宽限大于默认 drain（30 秒）；先发 SIGTERM，超时后再发 SIGKILL |
| `Restart=on-failure`、`RestartSec=5` | 异常退出后重启；正常退出不重启 |
| `ProtectSystem=strict`、`ReadWritePaths=...` | 根文件系统只读，仅列出的目录可写 |
| `PrivateDevices`、`ProtectKernel*`、`NoNewPrivileges` 等 | 收紧进程的系统权限 |

使用 Shell、MCP 工作目录或技能目录时，需要把相应目录加入 `ReadWritePaths`；使用本机 Chromium 时还需要放宽 `PrivateDevices` 等隔离项。

## 在 Kubernetes 上运行

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: taiyiflow-worker-1
spec:
  replicas: 1                      # 同一 workerId 只允许一个 Pod
  strategy:
    type: Recreate                 # 先停旧 Pod 再起新 Pod，避免短暂双实例
  selector:
    matchLabels: { app: taiyiflow-worker-1 }
  template:
    metadata:
      labels: { app: taiyiflow-worker-1 }
    spec:
      terminationGracePeriodSeconds: 60   # 大于 drain-timeout（30 秒）加收尾时间
      containers:
        - name: worker
          image: your-registry/taiyiflow-worker:0.1.0
          ports:
            - containerPort: 8081
          livenessProbe:                 # 存活只看 HTTP 200
            httpGet: { path: /health, port: 8081 }
            periodSeconds: 30
            failureThreshold: 3
          readinessProbe:                # 就绪必须读响应体的 connected 字段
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

配置时的取舍：

- **探针语义**：`/health` 返回 200 只表示进程存活。存活探针看 HTTP 200 即可；就绪探针必须检查响应体 `connected` 字段，否则平台断连期间流量调度会误判就绪。
- **`health_check.host` 需为 `0.0.0.0`**：容器内回环地址无法被 kubelet 探测。暴露范围由 NetworkPolicy/Service 限制。
- **state 用 `emptyDir` 是可接受的**：Pod 重建即丢失 Outbox，但平台是任务与结果的权威，重启后靠对账恢复。若希望减少重启后的补传窗口，可为 state 使用持久卷，但同一 workerId 的卷不可被两个 Pod 同时挂载。
- **目录分离**：workspace、state、加密凭证分别挂载；凭证 Secret 只读挂载到 workspace 外路径。

## 完整部署示例

下面是一份面向生产环境的 `worker.yml`，按默认值显式写出关键项并说明取值理由。它以 `deploy/worker.yml` 为基础，只改动了需要按环境决定的部分。

```yaml
base-url: https://gateway.example.com            # 平台或网关地址；Worker 只需出站访问
workspace: /var/lib/taiyiflow/worker              # 会话工作区，独立卷
state-dir: /var/lib/taiyiflow/state               # Outbox 落盘；独立于 workspace
client-id: python-worker-1                        # 固定终端标识，便于在平台侧识别

identity:
  worker-id: python-worker-1                      # 固定 workerId，部署层保证单实例
  display-name: Python Digital Worker
  role: collaboration_worker
  abilities: []                                   # 只声明已实现的能力

auth:
  type: api_key
  token-secret: TAIYIFLOW_API_KEY                 # 环境变量名，令牌由密钥系统注入

recovery-policy: auto                             # 任务会话断连后按内置策略恢复
permission-policy: confirm                        # 写操作需要确认
approval:
  channel: platform                               # 审批走平台通道，形成平台审计

execution:
  concurrency: 3                                  # 与平台配额和机器资源匹配
  connect-timeout: PT15S
  drain-timeout: PT30S                            # 必须小于容器 stop_grace_period 与 systemd TimeoutStopSec
  request-timeout: PT30S
  stream-idle-timeout: PT20M

outbox:
  max-entries: 1000                               # 保持有界；积压说明回报链路异常，应告警而非扩容
  max-entry-bytes: 1048576
  max-total-bytes: 16777216
  max-retries: 32

health_check:
  port: 8081                                      # 容器内监听所有接口，暴露范围交给编排层
  host: 0.0.0.0

extensions:
  identity-validator: worker_extensions:identity_validator   # 必填：由使用方实现
  # task-handler: worker_extensions.tasks:EchoHandler       # 可选：自定义任务处理
  hooks: []
```

这样配置的理由：

- **非敏感配置进 YAML，敏感值只以环境变量名出现。** YAML 可以进镜像或 ConfigMap，`worker.env` / Secret 才承载令牌。
- **workspace 与 state 分目录。** workspace 会被模型写的文件填充，state 只保存有界的瞬态记录；分开挂载便于分别设置配额与清理策略。
- **drain 取默认 30 秒。** 停机只等待本地收尾，不等待任务完成，通常不需要更长的 drain；调大它只会延长滚动更新的停机时间。
- **健康检查监听 `0.0.0.0`。** 这是容器与 K8s 环境下探针可达的前提；裸机 systemd 部署保留 `127.0.0.1`。
- **`identity-validator` 必填。** 身份校验适配器由使用方实现，用于把平台登记的身份与本地身份治理对接，见[数字员工](digital-worker.md#身份与扩展-spi)。

配套的 `worker.env`（属主为运行用户，权限 0600，已被 Git 忽略）：

```bash
# deploy/worker.env —— 从 deploy/worker.env.example 复制并填入
TAIYIFLOW_API_KEY=<由密钥系统注入>
```

本地用 Compose 验证镜像与停止流程：

```bash
cp deploy/worker.env.example deploy/worker.env
docker build -t taiyiflow-worker:local .
docker compose up -d
docker compose stop      # 发送 SIGTERM，等待 stop_grace_period（45 秒）内退出
```

`docker-compose.yml` 把健康检查端口只发布到宿主机回环地址（`127.0.0.1:8081:8081`），并以 `urlopen` 成功作为容器健康判定。

身份校验适配器必须由使用方实现（见[数字员工](digital-worker.md#身份与扩展-spi)）。镜像把 `/extensions` 加入 `PYTHONPATH`，把业务适配器只读挂载到该目录，并在 `worker.yml` 的 `extensions` 中按 `module:attribute` 引用。

容器与 systemd 样例已在本地完成构建与停机冒烟（平台不可达场景）；接入真实平台后的 drain、回报与恢复需要在真实环境验证，见[质量验证与验收](verification.md)。

## 日志收集与监控告警

### 日志收集

`taiyiagent-worker` 命令把 `taiyiagent` 下的日志以每行一个 JSON 对象输出到 stdout；作为库嵌入时 SDK 不配置全局 logging，由调用方自行决定输出（见[可观测性](observability.md#日志)）。

| 字段 | 说明 |
|------|------|
| `timestamp` | UTC ISO 8601 时间（毫秒） |
| `level` | `DEBUG`、`INFO`、`WARNING`、`ERROR`、`CRITICAL` |
| `logger` | logger 名称，Worker 主流程为 `taiyiagent.worker` |
| `message` | 已脱敏的日志文本 |
| `exception` | 仅异常记录出现，已脱敏的堆栈 |
| `session_id` / `run_id` / `tool_name` / `duration_ms` | 仅当日志调用通过 `extra=` 显式提供时出现 |

容器与 systemd 环境无需额外配置：

- **K8s**：由节点日志代理（Fluent Bit / Vector 等）按 JSON 解析 `timestamp`/`level`/`logger`/`message`；`exception` 字段保留为独立字段便于检索。
- **systemd**：journald 直接收录，`journalctl -u taiyiflow-worker@<实例> -o cat` 输出原始 JSON 行。
- 作为库嵌入时，把 `taiyiagent` logger 接入自己的日志管线。

脱敏在 SDK 侧完成，但只覆盖已知模式（`__TOKEN__`、`Authorization: Bearer/Basic`、`api_key` / `access_token` / `persistent_token` / `result_token` 的键值与 JSON 形式、URL userinfo）；业务扩展与 Hook 不得把令牌写入日志，收集侧无需也不应尝试「还原」脱敏字段。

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
| `error` | 阶段名（`start`/`task`/`drain`/`report-outbox`/`hook` 等） | `error` 类名 + 脱敏 `message` |

```python
from taiyiagent.worker import WorkerEvent, WorkerEventKind, WorkerHook


class AlertHook(WorkerHook):
    async def on_event(self, event: WorkerEvent) -> None:
        if event.kind is WorkerEventKind.OUTBOX and event.action == "flushed":
            if event.detail.get("dead_letter"):
                notify_ops("outbox dead letters", event.detail)  # 接入自己的告警通道
```

事件是只读快照，不含令牌、凭证或工具结果正文；回调异常只记 warning，不影响执行、重连与回报。上表信号既可从 `on_event` 订阅，也可继续用 `/health` 轮询。事件与错误阶段的完整列表见[可观测性](observability.md#worker-事件回调)。

## 升级与回滚

1. **升级前**：阅读 `CHANGELOG.md`；0.x 阶段 minor 版本可能含破坏性变更。确认新版本与后端协议兼容（见[传输协议参考](protocol.md)）。
2. **排空再切换**：先停止旧实例（SIGTERM → 本地脱离 → 有界 drain → 关闭连接），再启动新版本。在途任务不会被取消，重启后由对账与恢复接管；不要直接强杀，否则未落盘的 Outbox 记录与正在收尾的工具结果会丢失。
3. **状态兼容**：workspace 不保存权威业务结果；state 中的 Outbox 记录是瞬态的，跨版本不保证格式兼容——升级窗口内让 Outbox 尽量清空（`outbox_pending=0`），残留记录由平台对账兜底。加密凭证存储独立于版本升级，不要删除或迁移进 workspace。
4. **回滚**：保留旧版本镜像/虚拟环境。回滚同样走「排空 → 切换」；任务与结果以平台为权威，回滚后 Worker 重连对账即可，不需要本地数据迁移。
5. **验证**：升级后确认 `/health` 的 `connected=true`、平台 presence 在线、一次真实任务的派单-执行-回报闭环，再视为完成。

## 平台支持矩阵

**Linux / macOS 优先，Windows 实验性支持。** Windows 下已知差异（未做专门验证，不进 CI 必过矩阵）：

- 后台进程清理只结束主进程（`process.kill()`），不杀进程树；
- CLI 无法使用 `add_signal_handler`，依赖 `KeyboardInterrupt` 退出，drain 行为与 POSIX 信号路径不完全一致；
- systemd 部署样例不适用，需使用方自行选择 Windows 服务包装。

生产部署建议 Linux（容器或 systemd）；Windows 仅建议开发调试使用。

## SDK 包构建、持续集成与发布

### 本地构建

```bash
python -m pip install -e '.[dev]'
python -m build
```

构建产物位于 `dist/`。发布前应在干净虚拟环境分别安装并检查 wheel 与 sdist，不要把当前开发环境测试通过等同于目标部署平台验证。

### 持续集成

`.github/workflows/` 提供三条流水线：

| 工作流 | 触发 | 内容 |
|--------|------|------|
| `ci.yml` | 推送 main、拉取请求 | Python 3.12/3.13 × Ubuntu/macOS 矩阵：Ruff、Mypy、离线测试与 82% 覆盖率门禁；另有提交历史密钥扫描（gitleaks）与依赖漏洞审计（critical 阻断，其余列出） |
| `build.yml` | 推送 `v*` 标签、手动 | 校验标签与包版本一致，构建 wheel 与 sdist，在干净虚拟环境安装校验，生成 CycloneDX SBOM 并上传产物；发布 PyPI 为可选步骤 |
| `docs.yml` | 推送 main 的 `docs/**`、`src/taiyiagent/**`、`scripts/build_api_docs.py`，涉及这些路径的拉取请求，或手动 | 生成 pdoc API 参考并构建文档；只有非拉取请求触发时部署到 GitHub Pages |

发布到 PyPI 需要仓库变量 `PUBLISH_TO_PYPI` 为 `true`、secret `PYPI_API_TOKEN` 与 `pypi` 环境，默认关闭。密钥扫描直接安装开源 gitleaks CLI（固定版本）执行，不使用 `gitleaks-action@v2`（该 action 对组织所属仓库要求 `GITLEAKS_LICENSE` secret），因此无需额外配置许可。仓库镜像到其他托管平台时，GitHub 工作流不会随之运行，流水线状态以实际运行结果为准。

本地依赖审计与 SBOM：

```bash
python -m pip install -e '.[audit]'
make audit
make sbom
```

### 发布流程

1. 在 main 分支、工作区干净时执行 `PYTHON=.venv/bin/python scripts/release.sh <版本号>`。脚本依次完成：更新 `pyproject.toml` 与 `__version__` → 在 `CHANGELOG.md` 的 `[Unreleased]` 下建立版本小节并填写日期 → Ruff、Mypy 与覆盖率门禁测试 → 构建 wheel 与 sdist → 两个干净虚拟环境分别安装并校验版本 → 生成 `dist/sbom.cdx.json`。演练模式下版本文件会还原，只保留 `dist/`。
2. 确认后执行 `scripts/release.sh <版本号> --tag`：重复上述步骤，提交版本文件并创建注解标签 `v<版本号>`。脚本不推送。
3. 手动推送提交与标签，触发 `build.yml`。本地直接上传使用 `--tag --upload`（需安装 twine）。

发布前应完成[质量验证与验收](verification.md)中的真实环境验证；0.x 版本的破坏性变更须在 `CHANGELOG.md` 中标注。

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

## Dashserv 服务融合网关

经 Dashserv 网关接入平台时，SDK 的鉴权方式统一：REST、对话 WS 与协同 WS 均使用 `Authorization: Bearer` 头。网关的 WS 鉴权与后端的身份解析都只读取请求头，令牌不会进入 URL。网关负责注入 `X-Credential-Username`、`X-Credential-Userid`、`X-User-Scope`、`X-App-Id` 身份头，SDK 与 Worker 不伪造这些头；直连部署需要附加凭证头时使用构造层 `credential_headers`。注意：直连后端（不经网关）时，协同 WS 的身份解析只读取凭证头；此场景必须通过 `credential_headers` 提供 `X-Credential-Username` 等凭证头，否则连接会停留在已握手但未就绪状态。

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

## 部署边界

本仓库提供 Worker 容器、进程管理样例与文档构建脚本，不包含 Nginx、文档站点容器或目标平台的中间件配置。容器与 systemd 样例只在本地做过构建与停机冒烟（平台不可达场景）；真实平台上的 drain、回报与恢复，以及真实 Chromium/CDP、MCP server、第三方身份与 SSO，都需要在目标环境验证。

## 相关文档

- [数字员工](digital-worker.md)：运行模型、最小配置、身份与扩展 SPI
- [可观测性](observability.md)：日志、Worker 事件与 OpenTelemetry
- [故障排查](troubleshooting.md)：启动退出、连接、任务状态等问题的定位
- [版本策略](versioning.md)：版本号与破坏性变更约定
