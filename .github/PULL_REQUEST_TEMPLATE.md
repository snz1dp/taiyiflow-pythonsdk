## 变更说明

<!-- 做了什么，为什么做；关联的 issue -->

## 验证

- [ ] `ruff check .`、`ruff format --check .`、`mypy src` 通过
- [ ] `pytest -m 'not integration'` 通过，覆盖率不低于 82%
- [ ] 新增或修改的行为有对应测试
- [ ] 用户可见行为已更新 `docs/` 与 `CHANGELOG.md` 的 `[Unreleased]`
- [ ] 涉及协议模型、事件常量或端点时，已同步契约 fixtures 与对照测试

## 风险与待联调项

<!-- 兼容性、可靠性语义的变化；哪些行为只能由真实平台验证 -->
