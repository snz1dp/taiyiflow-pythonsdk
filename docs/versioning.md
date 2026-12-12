# 版本策略

本页说明 SDK 的版本号含义、哪些部分承诺兼容、破坏性变更如何标注，以及升级和发布时各有哪些步骤。分发名为 `taiyiflow-sdk`，导入名为 `taiyiagent`。版本号遵循[语义化版本 2.0.0](https://semver.org/lang/zh-CN/)（SemVer），变更记录见仓库 [CHANGELOG.md](https://github.com/snz1dp/taiyiflow-pythonsdk/blob/main/CHANGELOG.md)，格式遵循 Keep a Changelog。

## 当前版本

| 项 | 值 | 来源 |
|----|----|------|
| 包版本 | `0.1.0` | `pyproject.toml` 的 `project.version` |
| 运行时版本 | `taiyiagent.__version__` | `src/taiyiagent/__init__.py`，与包版本保持一致 |
| 发布状态 | 尚未发布到 PyPI | `CHANGELOG.md` 中 `0.1.0` 标注为未发布，变更集中在 `[Unreleased]` 小节 |
| Python 下界 | 3.12 | `requires-python = ">=3.12"` |
| 持续集成覆盖 | Python 3.12 与 3.13，Ubuntu 与 macOS | CI 矩阵；Windows 为实验性支持，不在矩阵内 |

两处版本号由发布脚本同时修改。安装后可以这样核对：

```python
import importlib.metadata

import taiyiagent

assert importlib.metadata.version("taiyiflow-sdk") == taiyiagent.__version__
print(taiyiagent.__version__)
```

## 版本号语义

`MAJOR.MINOR.PATCH`：

| 位 | 1.0 之后 | 0.x 阶段（当前） |
|----|----------|------------------|
| MAJOR | 不兼容的公共 API 变更 | 固定为 0，不表达稳定性承诺 |
| MINOR | 向后兼容的功能新增 | **可能包含破坏性变更**，逐项在 CHANGELOG 标注 |
| PATCH | 向后兼容的缺陷修复 | 向后兼容的缺陷修复 |

当前处于 `0.1.x` 阶段：`0.x` 的 minor 版本允许破坏性变更，但每一处都必须在 CHANGELOG 对应版本条目中明确标注并给出迁移方式；`1.0` 发布后严格遵循 SemVer，破坏性变更只进 MAJOR。

这意味着升级 minor 版本（例如 `0.1.x` 到 `0.2.0`）前必须阅读 CHANGELOG，不能默认兼容。

## 兼容边界

| 范围 | 是否承诺兼容 | 说明 |
|------|--------------|------|
| `taiyiagent.__all__` 中的名称 | 是 | 包根显式导出的公共 API |
| `taiyiagent.worker`、`taiyiagent.collaboration`、`taiyiagent.observability`、`taiyiagent.otel` 的导出名称 | 是 | 文档化的子命名空间 |
| 其他模块路径 | 否 | 如 `taiyiagent.transport.rest`、`taiyiagent.tools.outbox`、`taiyiagent.plugins.*`，即使当前可以导入 |
| 公共类的构造参数与方法的默认值 | 变更时视为破坏性并标注 | 新增可选参数属于兼容变更；移除参数、收紧取值范围或改变默认行为需标注 |
| 线上协议 | 不随 SDK 版本变化 | JSON 字段、事件字符串与关闭码以后端为权威，见[传输协议参考](protocol.md#协议版本与兼容性) |
| 可选 extra 的依赖范围 | minor 版本可调整 | `browser`、`worker`、`otel`、`docs` 等 extra 的依赖下界可能上调；核心运行时依赖保持最小 |
| `state_dir` 中的 Outbox 记录 | 否 | 瞬态数据，跨版本不保证格式兼容；升级窗口应让 Outbox 尽量清空 |
| 凭证存储 | 独立于版本升级 | 加密凭证存储不在升级时迁移或删除，详见[构建与部署](deployment.md#升级与回滚) |

核心运行时依赖及其允许范围：

| 依赖 | 范围 | 用途 |
|------|------|------|
| `httpx` | `>=0.27,<1` | HTTP 与 SSE |
| `pydantic` | `>=2.10,<3` | 协议模型 |
| `PyYAML` | `>=6,<7` | Worker YAML 配置 |
| `websockets` | `>=12,<16` | 对话与协同 WebSocket |

## 破坏性变更的识别与示例

CHANGELOG 中破坏性条目会在标题或正文标明「破坏性」或「破坏性收紧」，并附迁移指引。已出现过的两类典型形式：

- **类型收紧**：例如 `ToolResult.success` 从 `bool` 改为 `bool | None`。自定义工具或 Hook 返回 `ToolResult` 时，按 `bool` 判断的代码需要处理 `None`。
- **默认行为收紧**：例如 `READONLY` 权限策略改为只读白名单制，名单外的 MCP 工具与自定义工具默认被拒绝。此前依赖旧默认值的部署需要显式添加 `allow` 规则。

遇到行为与预期不符时，先对照 CHANGELOG 中当前版本与上一版本之间的条目，再看[故障排查](troubleshooting.md)。

## 废弃流程

1. 决定废弃某个公共 API 时，保留原 API 并使其发出 `DeprecationWarning`，docstring 与文档标注替代方案。
2. CHANGELOG 在对应版本下新增「废弃」条目，写明移除的最早版本。
3. 废弃 API 至少保留一个 minor 版本后才允许移除。移除属于破坏性变更：0.x 阶段在 minor 的 CHANGELOG 标注，1.0 后只进 MAJOR。

运行测试或应用时可用下面的命令把废弃用法升级为错误，提前发现需要迁移的调用点：

```bash
python -W error::DeprecationWarning -m pytest
python -W error::DeprecationWarning your_app.py
```

## 发布流程

发布相关的脚本与工作流不会在未经操作的情况下创建提交、推送或上传。

| 步骤 | 入口 | 内容 |
|------|------|------|
| 演练 | `scripts/release.sh <版本号>` | 要求在 main 分支且工作区干净；更新版本文件与 CHANGELOG 日期 → Ruff、Mypy、覆盖率门禁测试 → 构建 wheel 与 sdist → 在两个干净虚拟环境中分别安装并校验版本 → 生成 CycloneDX SBOM。演练结束后版本文件还原，只保留 `dist/` |
| 打标签 | `scripts/release.sh <版本号> --tag` | 重复上述步骤，提交版本文件并创建注解标签 `v<版本号>`。脚本不推送 |
| 发布构建 | 推送 `v*` 标签触发 `build.yml` | 校验标签与包版本一致，构建并在干净环境安装校验，生成 SBOM，上传产物 |
| 发布到 PyPI | `build.yml` 的可选步骤 | 需要仓库变量 `PUBLISH_TO_PYPI` 为 `true` 与 `PYPI_API_TOKEN`，默认关闭 |

本地直接上传使用 `scripts/release.sh <版本号> --tag --upload`，需要安装 twine。完整说明见[构建与部署](deployment.md#发布流程)。

## 升级检查清单

1. 阅读 CHANGELOG 中当前版本与目标版本之间的全部条目，重点检查「废弃」与标注为破坏性的变更。
2. 确认目标版本的 Python 下界与可选 extra 的依赖范围与部署环境一致。
3. 在干净虚拟环境安装新版本的 wheel，导入 `taiyiagent` 并核对 `__version__`。
4. Worker 部署遵循「排空 → 切换 → 验证」：停止接新任务、等待在途任务完成并回报、切换版本、确认健康检查与一次真实任务的派发到回报闭环，见[构建与部署](deployment.md#升级与回滚)。
5. 升级窗口内让 Outbox 尽量清空；残留记录由平台对账兜底，不要手工迁移状态目录。
6. 用 `python -W error::DeprecationWarning` 运行一遍主要路径，确认没有命中已废弃的 API。

离线测试通过不代表与真实平台的联调完成；协议兼容性以联调记录为准，见[质量验证与验收](verification.md)。
