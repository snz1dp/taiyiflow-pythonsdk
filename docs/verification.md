# 质量验证与验收

SDK 的质量验证分为两部分。仓库内的自动化检查（单元、契约、集成与长稳测试，加上静态检查、依赖审计和基准）证明的是**离线行为**：在与后端协议一致的假服务上，SDK 的行为符合预期。真实平台、真实浏览器、真实 MCP 服务端和目标部署环境上的表现，只能由使用方在真实环境验证。本页说明前者是如何组织的、如何在本地复现，以及后者需要覆盖哪些范围。

## 测试分层

`tests/` 按验证对象分层，各层的运行条件不同：

| 目录 | 验证对象 | 依赖 | 默认是否运行 |
|------|----------|------|--------------|
| `tests/unit/` | 单个组件与组件间协作的行为：会话状态机、工具链与权限、Outbox、恢复、Worker 生命周期、协议解析 | 本地假对象：`respx` 拦截的 HTTP、回环地址上的假 WS/SSE 服务、Playwright 接口替身、内存版 OTel 导出器 | 是 |
| `tests/contract/` | 协议模型与线上 JSON 形状的一致性 | `tests/fixtures/` 中的协议黄金样本 | 是 |
| `tests/integration/` | 真实后端上的端到端行为：对话、执行控制、工具审批、媒体、MCP、浏览器、Worker 生命周期、通知、授权拒绝 | 真实平台与显式配置的环境变量 | 否（`integration` marker） |
| `tests/unit/test_long_running.py` | 长期运行稳定性：循环创建与关闭、反复重连、大容量 Outbox、长时间事件流 | 本地假服务，虚拟时钟加速 | 否（`slow` marker） |

测试统一使用 `pytest-asyncio` 的 auto 模式。离线测试的隔离规则由 `tests/conftest.py` 与各用例共同保证：不访问真实网络，清空进程的代理环境变量，文件系统使用 `tmp_path`，不执行任意本机命令，不写用户目录。

### 契约测试与黄金样本

`tests/fixtures/` 保存后端协议的黄金样本，避免协议形状以字典字面量的形式散落在测试代码里：

| 样本 | 对应模型 |
|------|----------|
| `chat_request_full.json` | 对话首帧请求的全部常用字段与别名 |
| `stream_events/*.json` | 11 类流式事件各一个样本 |
| `tool_call_result.json` | 工具结果回报的 ok / fail 两种形状 |
| `collaboration_envelope.json` | 协同 WS 的 `task.dispatch` 封套 |
| `config_full.json` | `/api/v1/config` 完整响应 |

样本形状以后端代码为准。修改协议模型、事件常量或端点时，必须同步更新样本与契约断言；`ChatRequest` 对未知字段直接拒绝，出站字段拼写错误会在契约测试中暴露，而不是在真实平台上才被发现。

## 本地复现质量门禁

### 静态检查与离线测试

```bash
python -m pip install -e '.[dev]'
ruff check .                        # 规则集：E、F、I、B、UP、ASYNC、S
ruff format --check .               # 行宽 100
mypy src                            # strict 模式
pytest                              # 默认已排除 integration 与 slow
pytest -m 'not integration and not slow'
pytest --cov --cov-report=term-missing   # 与 CI 相同的覆盖率统计
python -m build
```

对应的 Make 目标：`make lint`、`make format-check`、`make typecheck`、`make test`、`make test-offline`、`make check`（测试、Ruff、格式与 Mypy）、`make build`。`make format` 会就地格式化。

CI 在 Python 3.12/3.13 × Ubuntu/macOS 矩阵上运行同一组命令，并要求分支覆盖率不低于 82%（`--cov-fail-under=82`）。覆盖率门禁只是下限：协议、Hook、恢复、安全与 Worker 的关键用例需要能追溯到对应的对照场景，新增协议字段时补契约样本比追求覆盖率数字更重要。

### 长期运行测试

```bash
make stress                         # 等价于 pytest -m slow
```

`slow` 用例全部基于本地假服务：

- 1000 次会话创建/对话/关闭循环，用 `tracemalloc` 比较前后快照，检查每会话状态是否被释放；
- 100 次 WS 连接/断开/重连（回环服务器），以及 100 次连接失败，检查连接与任务是否泄漏；
- 10000 条 Outbox 写入后的容量控制、重启加载与补传，并验证默认容量（1000 条）在第 1001 次写入时被拒绝；
- 用虚拟时钟模拟 30 分钟持续事件流（每秒 10 个事件）以及慢消费者背压。

这些用例运行时间较长，默认排除，CI 不运行。它们验证的是离线稳定性行为，不能替代真实平台的长时间运行观察。

### 依赖审计与 SBOM

```bash
python -m pip install -e '.[audit]'
make audit                          # pip-audit：列出全部发现，仅 critical 阻断
make sbom                           # CycloneDX SBOM 到 dist/sbom.cdx.json
```

CI 另外用固定版本的 gitleaks 扫描完整提交历史中的密钥。

### 性能基准

```bash
make bench                          # 依次运行四个基准
python benchmarks/bench_event_throughput.py --events 5000 --rate 1000
python benchmarks/bench_tool_dispatch.py --calls 100 --rounds 5
python benchmarks/bench_session_concurrency.py --scales 50,100,200
python benchmarks/bench_outbox.py --entries 10000
```

基准只依赖核心包与标准库，用假流与假 REST 驱动，输出事件延迟分布、工具调度延迟、并发会话的墙钟与峰值内存、Outbox 写入与补传吞吐。结果用于同机同版本的纵向趋势对比，**不是发布门禁**；口径与历史结果见 `benchmarks/README.md` 与 `benchmarks/RESULTS.md`。

### 文档门禁

```bash
npm --prefix docs install
npm --prefix docs run docs:build
```

VitePress 构建包含站内死链检查。文档界面还应在浏览器检查首页、导航、搜索、代码块、Mermaid 和深色/浅色主题。

## 真实环境集成测试

集成测试统一使用 `integration` marker，默认跳过，需要安装 `integration` extra（`browser` 与 `worker`）。只有真实后端与环境变量准备完成后才显式运行：

```bash
python -m pip install -e '.[integration]'
export TAIYIFLOW_BASE_URL=https://your-platform.example.com
export TAIYIFLOW_API_KEY=your-api-key
export TAIYIFLOW_FLOW_ID=your-flow-id
pytest -m integration                   # 等价于 make test-integration
```

三个变量缺任意一个时，集成用例整体跳过且不访问网络。可选变量用于适配具体环境：

| 变量 | 用途 |
|------|------|
| `TAIYIFLOW_IT_TIMEOUT` | 单步超时（秒），默认 120 |
| `TAIYIFLOW_IT_CLIENT_TYPE` | 平台限制 `supported_client_types` 时覆盖客户端类型 |
| `TAIYIFLOW_IT_HTTP_TIMEOUT` | 放宽 HTTP 读超时，用于长回答或慢模型 |
| `TAIYIFLOW_IT_TOKEN_FILE` | 指向可热更新的令牌文件，由外部进程刷新 |
| `TAIYIFLOW_IT_WORKER_ID`、`TAIYIFLOW_IT_MCP_URL`、`TAIYIFLOW_IT_PERSISTENT_TOKEN` 等 | Worker 生命周期、真实 MCP 服务端、persistentToken 等专项场景所需，见各用例文件 |

集成用例会在真实平台上创建会话、派发任务并产生副作用，应在专用的 flow 与测试账号下运行。不要在命令历史、CI 日志或测试报告中输出真实凭证；仓库不提交任何真实凭证。

## 需要在真实环境验证的范围

离线测试覆盖了协议形状与状态机的分支，但以下内容依赖真实平台、第三方系统或目标机器的行为，离线测试无法证明：

| 范围 | 关注点 |
|------|--------|
| 真实对话 | WS/SSE、默认 Flow、多会话、执行控制与恢复 |
| 工具回报 | 权限审批、REST 结果回报、Outbox 补传与冲突 |
| 媒体 Flow | 文档/图像/音频/视频上传、专用理解 Flow、异步轮询 |
| 平台技能 | 技能包上传、来源优先级、管理工具与快照 |
| 浏览器 | HEADLESS Chromium、REMOTE_CDP、网络限制、截图理解、登录页探测 |
| MCP | 真实 Streamable HTTP 与 stdio 服务端的兼容性与取消 |
| 协同 Worker | ready/recent、任务对账、回报、审批、子任务、停机后的恢复与 drain |
| 第三方身份 / SSO | registrar/validator、persistentToken 轮换与 `/xeai/sso` |
| 可观测性 | OpenTelemetry span 与指标在真实 collector 下的端到端导出 |
| 目标部署 | 目标 Python/OS、系统权限、资源限制、日志脱敏与单实例 |

离线测试通过只说明对应离线行为成立。真实环境的结果应单独记录并注明平台版本与 SDK 版本；增加 mock 用例不能替代真实验证，修改协议或可靠性语义后应重新执行相关的真实环境用例。

## 发布前的检查

`scripts/release.sh` 把上述门禁串成一次可演练的流程：更新版本号与变更日志 → Ruff、Mypy 与覆盖率门禁测试 → 构建 wheel 与 sdist → 在两个干净虚拟环境中分别安装并校验版本 → 生成 SBOM。发布流程与 CI 的触发方式见[部署](deployment.md#sdk-包构建、持续集成与发布)。

## 相关文档

- [部署](deployment.md)：CI 流水线、发布流程与容器样例
- [故障排查](troubleshooting.md)：真实环境问题的定位
- [版本策略](versioning.md)：版本号与破坏性变更约定
