# 变更日志

本文件记录项目的所有重要变更，格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本 2.0.0](https://semver.org/lang/zh-CN/)。完整版本策略见[版本策略](docs/versioning.md)。

0.x 阶段的 minor 版本可能包含破坏性变更，并在对应条目标注；1.0 之后严格遵循语义化版本。内部模块（`taiyiagent` 包根未导出的内容）不承诺兼容。

## [Unreleased]

### 修复

- Outbox 状态变更（`mark_reporting`/`mark_retry`/`mark_dead_letter`）的容量记账由全量重算改为增量更新，消除大规模积压下补传的 O(n²) 退化；语义与默认容量不变。
- 安全加固（计划 14.3 审计决策 Q13，方案 B）：`redact()` 扩展覆盖 `access_token` / `persistent_token` 键值与 JSON 形式、`Authorization: Basic` 与 URL userinfo；persistentToken 换牌失败不再把携带令牌的原始 httpx 异常挂入异常链；项目指令目录读取前解析符号链接并复查包含关系，指向目录外的链接被跳过；加密凭证与密钥文件读取时权限宽于 0600 记录告警（不拒绝）；`list_files` 改用 `lstat`，符号链接不再跟随目标元数据。

### 新增

- `RedactingFormatter`（包根导出）：纯文本日志 formatter，消息与异常 traceback 统一脱敏，供保留文本 handler 的调用方显式挂载；库代码不自动安装。
- 离线性能基准 `benchmarks/`（事件吞吐、工具调度、会话并发、Outbox）与 `make bench` 入口，结果记入 `benchmarks/RESULTS.md`，只做趋势参考，不进 CI 门禁。
- 长期运行测试 `tests/unit/test_long_running.py`（`slow` marker，`make stress` 触发）：1000 次会话生命周期循环（tracemalloc 泄漏检查）、100 次 WS 断线重连（本地回环假服务）、10000 条 Outbox 容量控制与补传、模拟 30 分钟持续事件流与慢消费者背压；默认 pytest 与 CI 排除。
- 可选 OpenTelemetry 集成（`otel` extra）：`taiyiagent.otel.setup(agent=..., worker=...)` 显式启用，提供 `session.chat`、`tool.execute`、`ws.connect`、`mcp.call`、`worker.task` 五类 span 与 `chat_duration`、`tool_duration`、`ws_reconnect_count`、`outbox_depth` 四个指标；核心包不依赖 OpenTelemetry，`OtelIntegration.aclose()` 幂等解除布线且由 `agent.aclose()` 自动调用。用法与边界见[可观测性](docs/observability.md)。
- Notebook 示例 `examples/jupyter_notebook.ipynb`（ipykernel 内直接 `async for`、增量刷新、多会话并行）；快速开始新增「在同步代码中使用」（最小 `asyncio.run` 包装）与「在 Jupyter / Notebook 中使用」两节。不新增 `taiyiagent.sync` 模块。
- 文档：[版本策略](docs/versioning.md)（SemVer、0.x 例外、废弃流程）；[传输协议参考](docs/protocol.md)新增「协议版本与兼容性」一节（后端版本自查方式与已知差异入口，SDK 不做运行时版本协商）。

## [0.1.0] - 未发布

首个发布候选版本。代码、契约 fixtures 与离线测试已完成；真实平台、媒体 Flow、平台技能、Chromium/CDP、MCP 服务端、协同 Worker、第三方身份与 SSO 的验收尚未完成，见[质量验证与验收](docs/verification.md)。

### 新增

- `TaiyiAgent`：绑定单个 Flow，支持多会话并行、WS/SSE 流式对话、REST 能力、工具执行与四类 Hook。
- 会话与执行控制：`pause`、`cancel`、`interrupt`、`attach`、`resume`、`retry`、`repeat`；MANUAL 与 AUTO 两种恢复策略；Outbox 补传工具结果与 checkpoint，不重新执行工具。
- 首帧请求默认值与项目指令：模型、推理、联网搜索、知识库范围、`auto-loop`、关联会话、`client-type` 等可按会话配置；项目指令只从显式目录加载。
- 工具与插件：File、Search、Shell（命令白名单、后台进程）、媒体理解、SKILL 供应与同步、受控子任务。
- 浏览器（可选 extra）：本机 Chromium 与远端 CDP 两种模式，主机与 CIDR 网络策略。
- MCP：Streamable HTTP 与 stdio 传输，与内置工具共用权限、Hook、取消与回报链。
- `DigitalWorker`：协同连接、任务执行与回报、平台与本地审批、状态对账、恢复策略、加密持久凭证、`taiyiagent-worker` 命令行。
- 授权适配：对话 `license_expired`、协同 `license_terminal_limit` 与 REST 403 不触发重连或重跑。
- 部署与运维：Worker 健康检查端点、JSON 结构化日志、有界 drain 的停止顺序、`Dockerfile`、Compose 与 systemd 样例。
- 工程化：CI（Python 3.12/3.13 × Ubuntu/macOS）、覆盖率门禁、依赖漏洞审计、密钥扫描、CycloneDX SBOM、发布脚本、联调脚本与示例。
- 许可证：MIT。

[Unreleased]: https://github.com/snz1dp/taiyiflow-pythonsdk/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/snz1dp/taiyiflow-pythonsdk/releases/tag/v0.1.0
