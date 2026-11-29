# 版本策略

分发名 `taiyiflow-sdk`，导入名 `taiyiagent`。版本号遵循[语义化版本 2.0.0](https://semver.org/lang/zh-CN/)（SemVer），变更记录见仓库 [CHANGELOG.md](https://github.com/snz1dp/taiyiflow-pythonsdk/blob/main/CHANGELOG.md)，格式遵循 Keep a Changelog。

## 版本号语义

`MAJOR.MINOR.PATCH`：

| 位 | 1.0 之后 | 0.x 阶段（当前） |
|----|----------|------------------|
| MAJOR | 不兼容的公共 API 变更 | 固定为 0，不表达稳定性承诺 |
| MINOR | 向后兼容的功能新增 | **可能包含破坏性变更**，逐项在 CHANGELOG 标注 |
| PATCH | 向后兼容的缺陷修复 | 向后兼容的缺陷修复 |

当前处于 `0.1.x` 发布候选阶段：`0.x` 的 minor 版本允许破坏性变更，但每一处都必须在 CHANGELOG 对应版本条目中明确标注（含迁移方式）；`1.0` 发布后严格遵循 SemVer，破坏性变更只进 MAJOR。

## 兼容边界

- **稳定公共 API**：只有从包根 `taiyiagent` 显式导出的名称（`taiyiagent.__all__`）与文档化的命名空间（`taiyiagent.worker`、`taiyiagent.collaboration`、`taiyiagent.observability`、`taiyiagent.otel`）承诺兼容性。
- **内部模块**：`taiyiagent.transport.rest`、`taiyiagent.tools.outbox` 等内部路径不承诺跨版本稳定，即使当前可以从这些路径导入。
- **线上协议**：JSON 字段、事件字符串与关闭码以后端为权威，不随 SDK 版本策略变化；协议兼容性说明见[传输协议参考](protocol.md#协议版本与兼容性)。
- **可选 extra**：`browser`、`worker`、`otel`、`docs` 等 extra 的依赖下界可能随 minor 版本调整；核心运行时依赖保持最小。
- **状态目录**：`state_dir` 中的 Outbox 记录是瞬态数据，跨版本不保证格式兼容；升级窗口应让 Outbox 尽量清空（见[构建与部署](deployment.md#升级与回滚)）。

## 废弃流程

1. 决定废弃某个公共 API 时，先在权威计划登记，再实施。
2. 保留原 API 并使其发出 `DeprecationWarning`，docstring 与文档标注替代方案。
3. CHANGELOG 在对应版本下新增「废弃」条目，写明移除的最早版本。
4. 废弃 API **至少保留一个 minor 版本**后才允许移除；移除属于破坏性变更，0.x 阶段在 minor 的 CHANGELOG 标注，1.0 后只进 MAJOR。

运行测试或应用时可用 `python -W error::DeprecationWarning` 把废弃用法升级为错误，提前发现需要迁移的调用点。

## 升级建议

- 升级前阅读 CHANGELOG 对应版本区间的全部条目，重点检查「废弃」与标注为破坏性的变更。
- Worker 部署遵循「排空 → 切换 → 验证」流程，见[构建与部署](deployment.md#升级与回滚)。
- 后端与 SDK 的协议兼容性以联调记录为准，离线测试通过不代表真实平台验收完成，见[质量验证与验收](verification.md)。