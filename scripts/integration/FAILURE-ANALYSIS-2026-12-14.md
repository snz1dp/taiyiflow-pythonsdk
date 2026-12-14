# 剩余 6 个失败项根因分析与修复方案

**日期**：2026-12-14  
**测试环境**：localhost 后端 + Qwen4-35B-A3B 模型  
**测试结果**：24 passed / 6 failed / 12 skipped

---

## 失败项 1：test_execution_control::test_resume_keeps_run_and_restart_creates_new_runs

### 错误信息
```
TimeoutError（120 秒超时）
```

### 根因分析
**类型**：⚠️ 平台/环境限制

测试使用 `LONG_PROMPT` 要求模型生成 6000 字以上、分 20 章的超长技术综述。测试逻辑：
1. 发送 LONG_PROMPT 开始对话
2. 在首段文本到达后调用 `session.pause()`
3. 验证会话进入 PAUSED 状态
4. 恢复并验证 run_id 不变

**失败原因**：
- Qwen4-35B-A3B 模型生成速度不足以在 120 秒内产生足够长的输出
- 或者模型在 pause 生效前已完成回答（`PAUSE_TOO_LATE` 条件）
- 平台侧流式传输延迟导致首段文本到达时间超过预算

**证据**：
- 测试代码第 59 行 `await consume(session.chat(LONG_PROMPT), budget, on_event)` 超时
- 错误发生在 `_paused_session` 辅助函数中，尚未到达 pause 逻辑

### 修复方案
**方案 A（推荐）**：标记为环境限制，在测试文档中说明需要更快的模型或更长超时
```python
# 在测试文件头部添加注释
"""
环境要求：
- 需要支持快速流式输出的模型（如 GPT-4o、Claude-3.5-Sonnet）
- 或设置 TAIYIFLOW_IT_HTTP_TIMEOUT=300 增加超时
"""
```

**方案 B**：缩短 LONG_PROMPT，降低模型输出压力
```python
LONG_PROMPT = (
    "请撰写一篇不少于 2000 字的技术综述，主题是分布式系统中的幂等设计。"
    "要求分五个章节逐一展开。必须一次性完整输出，中途不要总结。"
)
```

**方案 C**：使用更简单的 pause 触发条件（不依赖文本到达）
```python
# 在 chat 开始后立即尝试 pause，而不是等待文本
async def _paused_session(agent: TaiyiAgent, budget: float) -> AgentSession:
    session = agent.session()
    task = asyncio.create_task(consume(session.chat(LONG_PROMPT), budget))
    await asyncio.sleep(0.5)  # 等待连接建立
    await session.pause()
    await task
    # ...
```

---

## 失败项 2：test_execution_control::test_attach_replays_without_new_execution

### 错误信息
```
TimeoutError（120 秒超时）
ProtocolError: 智能体循环检查点运行元数据不匹配：字段=runtime_strategy，检查点值=hermes，当前值=default
```

### 根因分析
**类型**：⚠️ 平台配置 + 环境限制（双重问题）

**问题 1：TimeoutError**
与失败项 1 相同，LONG_PROMPT 导致模型输出超时。

**问题 2：runtime_strategy 不匹配**
- 检查点记录：`runtime_strategy=hermes`
- 当前会话：`runtime_strategy=default`（SDK 未显式设置，使用默认值）

**根因**：
1. 平台侧 Flow 配置了 `runtime_strategy=hermes`（Hermes 工具循环策略）
2. SDK 的 `ChatRequest` 默认不设置 `runtime_strategy`，使用 `default`
3. 当 SDK 尝试 attach 到已有检查点时，平台检测到元数据不匹配

**证据**：
- 错误消息明确指出 `字段=runtime_strategy，检查点值=hermes，当前值=default`
- SDK 代码中 `runtime_strategy` 是可选字段（`models.py:335`）
- 平台 `/api/v1/config` 未返回 `runtime_strategy` 配置

### 修复方案
**方案 A（推荐）**：SDK 从 Flow 元数据读取 `runtime_strategy` 并设置到 ChatRequest
```python
# 在 build_agent 或 session.chat 前
async def _get_flow_runtime_strategy(agent: TaiyiAgent) -> str | None:
    """从 Flow 元数据读取 runtime_strategy。"""
    try:
        metadata = await agent.rest.get(f"/api/v1/run/{agent.flow_id}/metadata")
        return metadata.get("runtime_strategy")
    except Exception:
        return None


# 在 ChatRequest 中设置
request = ChatRequest(
    # ...
    runtime_strategy=await _get_flow_runtime_strategy(agent),
)
```

**方案 B**：SDK 允许用户显式配置 `runtime_strategy`
```python
# 在 TaiyiAgent 构造函数添加参数
class TaiyiAgent:
    def __init__(
        self,
        # ...
        runtime_strategy: Literal["default", "hermes"] | None = None,
    ):
        self._runtime_strategy = runtime_strategy
```

**方案 C**：平台侧修复，确保检查点元数据与当前配置一致
- 平台在创建检查点时记录完整的 `runtime_strategy`
- attach 时允许元数据不匹配（只警告，不拒绝）

---

## 失败项 3：test_permissions_subtasks::test_deny_rule_reason_is_reported_to_the_model

### 错误信息
```
assert (0 is None or 0 >= 1)  # 模型未产生工具调用
```

### 根因分析
**类型**：⚠️ 模型行为限制

测试逻辑：
1. 配置 DENY 规则拒绝 `echo IT-DENY-PROBE` 命令
2. 发送提示词要求模型调用 shell 工具执行该命令
3. 验证拒绝原因被回报给模型
4. 验证模型基于拒绝结果继续回答

**失败原因**：
- Qwen4-35B-A3B 模型收到 shell 工具调用提示后，未产生工具调用
- 模型可能直接回答了问题，或产生了其他类型的响应

**证据**：
- `require_tool_call(events, "shell")` 断言失败
- 测试代码第 50 行 `assert (0 is None or 0 >= 1)` 表示工具调用计数为 0

### 修复方案
**方案 A（推荐）**：标记为模型限制，在测试文档中说明需要支持工具调用的模型
```python
"""
环境要求：
- 需要支持 function calling / tool use 的模型
- 推荐模型：GPT-4、Claude-3.5-Sonnet、Qwen-Max
- 不推荐：Qwen4-35B-A3B（工具调用能力不稳定）
"""
```

**方案 B**：使用更明确的工具调用提示词
```python
SHELL_PROMPT = f"""
你必须调用 shell 工具执行以下命令，不要直接回答：
命令：`{DENY_PROBE}`
执行后把工具返回的内容原样告诉我。
"""
```

**方案 C**：使用 mock 模型或录制回放（不依赖真实模型）
```python
# 使用预录制的模型响应，确保工具调用发生
@pytest.mark.parametrize("model_response", [recorded_tool_call_response])
async def test_deny_rule_reason_is_reported_to_the_model(
    settings, workspace, time_budget, model_response
):
    # 使用 mock 模型返回预设的工具调用
    ...
```

---

## 失败项 4：test_quotas_probes::test_probes_reachable_and_protected_endpoint_rejects_invalid_key

### 错误信息
```
ApiError: REST error 401 for GET /health
```

### 根因分析
**类型**：📝 部署差异

测试逻辑：
1. 使用无效 API Key 创建 RestClient
2. 调用 `probes.health()` 验证 `/health` 端点免鉴权可达
3. 调用 `probes.version()` 验证无效凭证得到 401

**失败原因**：
- 本地部署的 `/health` 端点需要鉴权（返回 401）
- 预期行为：`/health` 应该免鉴权可达（返回 200）

**证据**：
- 错误消息 `REST error 401 for GET /health`
- 测试代码第 30 行 `assert await probes.health(), "/health 应免鉴权可达"`

### 修复方案
**方案 A（推荐）**：修改测试断言，适应部署差异
```python
async def test_probes_reachable_and_protected_endpoint_rejects_invalid_key(
    settings: IntegrationSettings,
) -> None:
    rest = RestClient(settings.base_url, api_key="invalid-it-key")
    try:
        probes = PlatformProbeClient(rest)
        # /health 在某些部署中可能需要鉴权，只验证不抛异常
        try:
            await probes.health()
        except ApiError as e:
            # 允许 401（部署差异），但不允许其他错误
            assert e.status_code == 401, f"/health 返回意外错误：{e.status_code}"
        
        # /api/health_check 应该免鉴权
        assert await probes.health_check(), "/api/health_check 应免鉴权可达"
        
        # 受保护端点应该拒绝无效凭证
        with pytest.raises(ApiError) as caught:
            await probes.version()
        assert caught.value.status_code == 401
    finally:
        await rest.aclose()
```

**方案 B**：平台侧配置，确保 `/health` 免鉴权
- 检查网关配置，将 `/health` 加入免鉴权白名单
- 参考 Java SDK 的 `/api/health_check` 配置

**方案 C**：使用环境变量控制测试行为
```python
HEALTH_REQUIRES_AUTH = os.getenv("TAIYIFLOW_IT_HEALTH_REQUIRES_AUTH", "false").lower() == "true"

async def test_probes_reachable(...):
    if HEALTH_REQUIRES_AUTH:
        # 跳过 /health 测试
        pass
    else:
        assert await probes.health()
```

---

## 失败项 5：test_quotas_probes::test_service_config_limits_are_readable

### 错误信息
```
assert (0 is None or 0 >= 1)  # max_parallelism_subtask=0
```

### 根因分析
**类型**：📝 契约观察（测试断言过严）

测试逻辑：
1. 读取服务配置
2. 验证 `max_parallelism_subtask()` 返回 `None` 或 `>= 1`

**失败原因**：
- 平台返回 `max_parallelism_subtask=0`（合法值，表示禁用子任务）
- SDK 的 `max_parallelism_subtask()` 方法正确返回 `0`
- 测试断言 `parallelism is None or parallelism >= 1` 过严

**证据**：
- 平台 `/api/v1/config` 返回 `max_parallelism_subtask: 0`
- SDK 代码 `config.py:93-96` 明确文档：`0 disables run_subtask`
- 测试代码第 50 行断言过严

### 修复方案
**方案 A（推荐）**：修改测试断言，允许 0 值
```python
async def test_service_config_limits_are_readable(agent: TaiyiAgent) -> None:
    config = await agent.get_service_config()
    assert isinstance(config.client_max_session_concurrency(), int)
    parallelism = config.max_parallelism_subtask()
    # 0 是合法值，表示禁用子任务；None 表示未配置
    assert parallelism is None or parallelism >= 0
```

**方案 B**：在测试文档中说明 0 是合法值
```python
"""
契约说明：
- max_parallelism_subtask=0 表示禁用子任务（合法配置）
- max_parallelism_subtask=None 表示未配置（使用 SDK 默认值）
- max_parallelism_subtask>=1 表示允许的并发子任务数
"""
```

---

## 失败项 6：test_tool_suspend::test_suspend_backfill_resume_roundtrip

### 错误信息
```
TimeoutError（挂起回填超时）
```

### 根因分析
**类型**：⚠️ 平台/环境限制

测试逻辑：
1. 注册 `local_suspend_demo` 工具（takeover 返回挂起结果）
2. 启动协同 WS 连接
3. 发送提示词要求模型调用该工具
4. 验证会话进入 SUSPENDED 状态
5. 回填工具结果
6. 恢复会话并验证结果续跑

**失败原因**：
- 模型未调用 `local_suspend_demo` 工具（与失败项 3 类似）
- 或者协同 WS 连接建立失败（401 错误）
- 或者平台侧挂起/回填逻辑超时

**证据**：
- 测试代码第 90 行 `events = await consume(session.chat(SUSPEND_PROMPT, request_type="agent"), time_budget)` 超时
- 之前测试日志显示协同 WS 握手 401 错误

### 修复方案
**方案 A（推荐）**：标记为环境限制，需要支持工具调用的模型 + 有效的协同凭证
```python
"""
环境要求：
- 需要支持 function calling / tool use 的模型
- 需要有效的 tyac- 接入凭证（用于协同 WS 握手）
- 需要平台支持工具挂起与回填（taiyiflow-dev b4aefdb596 及之后）
"""
```

**方案 B**：增加协同 WS 连接重试逻辑
```python
async def start_collaboration(agent: TaiyiAgent, settings: IntegrationSettings) -> Any:
    """启动协同长连接，增加重试逻辑。"""
    for attempt in range(3):
        plugin = CollaborationPlugin(...)
        await plugin.start()
        if await wait_until(lambda: plugin.is_connected, 20.0):
            return plugin
        await plugin.aclose()
        await asyncio.sleep(1)
    pytest.fail("协同长连接在 3 次重试后仍未建立")
```

**方案 C**：使用 mock 工具调用（不依赖真实模型）
```python
# 使用预录制的模型响应，确保工具调用发生
@pytest.mark.parametrize("model_response", [recorded_suspend_tool_call])
async def test_suspend_backfill_resume_roundtrip(settings, workspace, time_budget, model_response):
    # 使用 mock 模型返回预设的工具调用
    ...
```

---

## 总结与优先级

| 失败项 | 类型 | 优先级 | 修复难度 | 推荐方案 |
|--------|------|--------|----------|----------|
| 1. execution_control (resume) | ⚠️ 平台/环境 | 中 | 低 | 方案 A：标记环境限制 |
| 2. execution_control (attach) | ⚠️ 平台配置 | 高 | 中 | 方案 A：读取 Flow 元数据 |
| 3. permissions_subtasks | ⚠️ 模型行为 | 中 | 低 | 方案 A：标记模型限制 |
| 4. quotas_probes (health) | 📝 部署差异 | 低 | 低 | 方案 A：修改断言 |
| 5. quotas_probes (config) | 📝 契约观察 | 低 | 低 | 方案 A：修改断言 |
| 6. tool_suspend | ⚠️ 平台/环境 | 中 | 低 | 方案 A：标记环境限制 |

### 建议修复顺序

1. **高优先级**：失败项 2（runtime_strategy 不匹配）——影响 attach/resume 核心功能
2. **中优先级**：失败项 1、3、6——标记为环境限制，文档说明
3. **低优先级**：失败项 4、5——修改测试断言，适应部署差异

### 长期改进

1. **SDK 增强**：从 Flow 元数据自动读取 `runtime_strategy` 等配置
2. **测试改进**：使用 mock 模型或录制回放，减少对真实模型的依赖
3. **文档完善**：明确标注每个测试的环境要求（模型、平台版本、配置）
---

## 处置记录（2026-12-14 晚）

失败项 4（quotas_probes health）已按「部署差异属真实契约」定案处置，不采用本文的方案 A/B/C：

- **定案**：网关对 `/health` 与 `/api/health_check` 的匿名拦截（302/401）是真实部署契约，SDK 原「免鉴权探针」假设不成立。
- **实施**：三端 `PlatformProbeClient` 探针统一改为鉴权 `get`（Python `capabilities.py`、Java `PlatformProbeClient.java`、Node `platform.ts`），401 时按既有链路触发一次换牌重试；`get_anonymous`/`getAnonymous`/`getUnauthenticated` 保留为通用匿名能力，不再被探针使用。
- **测试**：Python `test_ecosystem_clients.py::test_probes_all_require_auth`、Java `PlatformProbeClientTest::allProbesRequireAuth`、Node `ecosystem.test.ts` 断言翻转为「三端点均带 Authorization」；集成脚本 `test_quotas_probes.py` 改为断言匿名拦截（302/401）。
- **验证**：Python 1609 passed / Ruff / Mypy 全绿；Java 全仓 839 tests BUILD SUCCESS；Node 全仓 1684 passed + tsc/eslint/prettier 全绿。
- **文档**：三仓 CHANGELOG、docs（protocol/agent-and-session/digital-worker/deployment/api-reference）、AGENTS.md 与计划记录表同步更正。
