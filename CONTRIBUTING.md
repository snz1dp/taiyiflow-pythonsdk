# 贡献指南

## 开发环境

要求 Python 3.12 或更高版本。

```bash
python -m venv .venv && source .venv/bin/activate
python -m pip install -e '.[dev]'
make check
```

浏览器工具需要 Playwright Chromium（`python -m pip install -e '.[browser]'`），Worker 加密凭证需要 `worker` extra（`dev` extra 已包含）。依赖审计与 SBOM 工具通过 `audit` extra 安装。

## 质量门禁

提交前至少运行受影响测试与静态检查；合并前完整门禁由 CI 执行：

```bash
ruff check .
ruff format --check .
mypy src
pytest -m 'not integration' --cov --cov-fail-under=82
```

- 覆盖率为含分支覆盖率，门槛为 82%；新增代码不应把总覆盖率拉到门槛以下。
- 测试不访问真实网络、不执行任意本机命令、不写用户目录，文件系统一律使用临时目录。
- 修改协议模型、事件常量或端点时，同步更新契约 fixtures、对照测试与文档。
- 示例与联调脚本只从环境变量读取配置，不硬编码密钥，不打印令牌。

## 代码风格

- 公开 API 使用 `snake_case`、完整类型标注和 `asyncio` 原生接口；内部模块不承诺兼容。
- 线上 JSON 字段和协议字符串保持原样，不随 Python 命名转换。
- 不用 `except Exception: pass` 吞掉协议、取消或状态错误；`asyncio.CancelledError` 按取消语义传播。
- 只在系统边界做校验；库代码不配置全局 logging，logger 以 `taiyiagent` 为前缀。
- 日志、异常与诊断输出中的令牌和凭证头必须脱敏。

## 提交与拉取请求

1. 提交信息使用 `类型: 说明`，类型取 `feat`、`fix`、`docs`、`test`、`refactor`、`ci`、`chore`。
2. 一个拉取请求只做一件事；行为变更在 `CHANGELOG.md` 的 `[Unreleased]` 下补一条。
3. 用户可见的行为变化同步更新 `docs/` 下对应页面；README 只描述已实现的能力。
4. 拉取请求需通过 CI 的矩阵测试、覆盖率门禁、密钥扫描与依赖审计。
5. 范围、公共 API 或可靠性语义的变化，先更新 `plans/001-python-sdk-implementation.md` 再实施。

## 性能基准

`make bench` 运行 `benchmarks/` 下的四个离线基准（事件吞吐、工具调度、会话并发、Outbox），只使用本地假流与假 REST，结果记入 `benchmarks/RESULTS.md` 并标注环境。基准只做趋势参考，不进 CI 门禁；改动会话管线、工具链或 Outbox 热路径后建议跑一次并追加记录。

## 真实环境验证

`tests/integration/` 下的用例带 `integration` marker，默认跳过，只在配置了 `TAIYIFLOW_BASE_URL`、`TAIYIFLOW_API_KEY`、`TAIYIFLOW_FLOW_ID` 的真实后端环境运行。不得提交真实凭证；mock 测试通过不代表已完成平台联调。

## 安全问题

不要在 issue 或拉取请求中公开漏洞细节，按 [SECURITY.md](SECURITY.md) 报告。
