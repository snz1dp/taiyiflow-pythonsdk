# 技能（SKILL）配置与供应

SKILL 是写给模型看的操作说明：一份带 YAML frontmatter 的 `SKILL.md`，外加若干可选的附件文件。平台上的 Flow 不内置这些知识，Python SDK 负责在每次对话请求前，把本地目录或平台上的技能整理成请求快照（`client_skill_packages` / `requested_skill_names`）发给平台，由平台注入模型上下文。

适用场景：你的后台服务或数字员工需要让模型按团队约定的流程做事（部署步骤、数据规范、排查手册），又不想把这些内容写死在 Flow 提示词里。技能内容随请求下发，改本地文件即生效；同一套目录可以服务于多个会话。

SDK 只负责「发现、校验、下发、管理」技能文本。技能可见不等于工具授权：模型能否真正执行技能里描述的操作，仍由[权限策略](hooks.md#三档策略)与工具目录决定。

## 概念模型

```mermaid
flowchart LR
    subgraph providers["来源提供方 SkillProvider"]
        W["workspace 目录"]
        U["user 目录"]
        C["compat 目录 只读"]
        B["bundled 包内资源 只读"]
        P["平台技能 经 REST"]
    end
    R["SkillRegistry 按来源优先级去重"]
    S["SkillSupplier 过滤并装配快照"]
    Q["ChatRequest.client_skill_packages"]
    T["平台"]
    W --> R
    U --> R
    C --> R
    B --> R
    P --> R
    R --> S
    S --> Q
    Q --> T
    M["技能管理工具 skill_list 等"] -->|"读写"| W
    M -->|"读写"| U
    M -->|"上传 删除"| P
```

四个角色各管一件事：

| 角色 | 职责 |
|------|------|
| 来源提供方 `SkillProvider` | 从某一来源发现技能，按需加载正文 |
| 注册表 `SkillRegistry` | 汇总多个提供方，同键技能按来源优先级保留一个 |
| 供应商 `SkillSupplier` | 按请求过滤可见技能，决定发全文还是摘要，产出快照 |
| 管理器 `SkillManager` / `SkillTools` | 创建、删除、上传技能，并把这些能力注册为模型可调用的工具 |

`TaiyiAgent` 只在构造时传入 `skill_supplier` 才会供应技能；技能管理工具则需要同时提供 `skill_supplier` 与 `skill_manager`（或等价的后置注册，见下文示例）。

## 来源与优先级

| 优先级 | `SkillSource` | 典型提供方 | 可否本地修改 |
|--------|---------------|------------|--------------|
| 1 | `WORKSPACE` | `FileSystemSkillProvider` | 是 |
| 2 | `USER` | `FileSystemSkillProvider` | 是 |
| 3 | `COMPAT` | `FileSystemSkillProvider` | 否 |
| 4 | `BUNDLED` | `BundledSkillProvider` | 否 |
| 5 | `PLATFORM` | `PlatformSkillProvider` | 经平台 REST |

去重键是 `slug` 的小写形式。同名技能出现多个来源时，只保留优先级最高的那个；优先级低的来源不会出现在请求里，也不会出现在 `skill_list` 中。`COMPAT` 与 `BUNDLED` 是只读来源，`skill_delete` 拒绝删除；`PLATFORM` 技能的删除走平台接口而不是本地目录。

### 各来源如何工作

**`FileSystemSkillProvider(root, source)`** 扫描一个目录，`source` 只能是 `WORKSPACE`、`USER` 或 `COMPAT`：

- 根目录必须是真实目录且不能是符号链接，否则视为空来源。
- 递归查找名为 `SKILL.md`（不区分大小写）的文件；不跟随符号链接，跳过以 `.` 开头的目录与 `node_modules`。
- 技能的 `relative_dir` 是 `SKILL.md` 所在目录相对根目录的路径，位于根目录下的 `SKILL.md` 该值为空。`slug` 缺省取 `relative_dir`，再缺省取 frontmatter `name`。
- 发现阶段只读 frontmatter 并保留正文在内存中；解析失败的文档被跳过并记入诊断信息（`run_context.skill_diagnostics`），不会让整个请求失败。

**`BundledSkillProvider(package, resource_roots)`** 读取 Python 包内的资源目录。每个资源根既可以本身是一个技能（直接含 `SKILL.md`），也可以包含多个技能子目录。打包技能始终发送全文，`load()` 直接返回发现结果。

**`PlatformSkillProvider(client)`** 通过 `SkillClient`（`agent.skills`，路径 `/api/v1/agents/skills`）工作：

- `discover` 调用列表接口，请求上下文携带 `flow_id`、`session_id`、`request_type`、`allow_elevated_risk: false`，以及可选的逗号分隔 `available_tools`。`risk_level` 为 `elevated` 的技能被标记为高风险，供应商会直接过滤掉。
- 列表只返回元数据，正文在需要时经 `get_content(format=content)` 拉取，结果按「主体 + flow + session + 技能 id + 版本」缓存，默认缓存 64 条、有效期 300 秒；并发请求同一技能会合并为一次加载。
- 平台不可达时是否放行由 `SkillSupplyPolicy.tolerate_platform_failure` 决定，默认容忍：平台来源被跳过并记入诊断，本地来源照常供应。

### 发现阶段的限制

`SkillLimits` 是所有提供方共用的上限：

| 字段 | 默认值 | 含义 |
|------|--------|------|
| `max_skills` | 100 | 单个提供方最多发现的技能数 |
| `max_depth` | 8 | 目录扫描深度 |
| `max_entries` | 2000 | 扫描过的文件条目总数 |
| `max_file_bytes` | 1,000,000 | 单个 `SKILL.md` 字节数 |
| `max_total_bytes` | 4,000,000 | 扫描累计字节数，超出后不再读取新文档 |
| `max_body_chars` | 200,000 | 正文最大字符数 |
| `max_files_per_skill` | 32 | 单个技能声明的附件数 |

## SKILL.md 的格式

```markdown
---
name: AI Deploy Helper
slug: ai-deploy-helper
description: 内部部署平台的发布流程说明
category: ops
version: "1.0"
metadata:
  request_types: [agent]
  requires_env: [DEPLOY_TOKEN]
files:
  - path: runbook.md
    description: 发布与回滚手册
---
# AI Deploy Helper

正文第一行非空文本会成为技能摘要……
```

解析规则（`SkillDocumentParser`）：

- 必须以 `---` 包裹的 YAML frontmatter 开头，且必须有非空 `name`（不超过 200 字符）；正文不能为空。
- 可选字段：`slug`、`description`（不超过 4000 字符）、`homepage`、`category`、`prerequisites`（不超过 32 项）、`files`（不超过 32 项，每项可为字符串或 `path`/`source`/`description` 对象）、`metadata`、`enabled`（默认 `true`）、`version`。
- frontmatter 只接受字符串键，嵌套深度不超过 16、节点总数不超过 1000，不支持日期等自定义类型。
- `files` 中的相对路径不能是绝对路径、不能含 `..`、深度不超过 8、任一路径段不能以 `.` 开头。
- 摘要缺省取正文第一行非空文本（去掉前导 `#`），最多 500 字符。

## 请求快照是如何装配的

`TaiyiAgent` 在每次新建执行的请求（`chat`/`retry`/`repeat`/安全重启）装配阶段调用 `SkillSupplier.supply(query, selection)`：

```mermaid
sequenceDiagram
    participant A as TaiyiAgent
    participant S as SkillSupplier
    participant R as SkillRegistry
    participant P as 平台技能接口
    A->>S: supply(query, selection)
    S->>R: discover(query)
    R->>P: 列表（仅 platform_enabled 时）
    P-->>R: 技能元数据
    R-->>S: 去重后的技能与诊断
    loop 每个可见技能
        S->>S: 默认或显式点名的技能按需加载全文
    end
    S-->>A: SkillSupplySnapshot
    A->>A: 写入 client_skill_packages 与 requested_skill_names
```

装配规则：

1. **可见性过滤**：`enabled: false` 或高风险技能不可见；`metadata.request_types`（或 `request_type`）存在时，只有与本次请求模式（`agent`/`ask`/`plan`，忽略大小写）匹配的技能可见。
2. **类别过滤**：类别取 `metadata.tool_category`，缺席时取 `category`。请求快照携带可用工具清单时，`browser`/`chrome` 类技能要求清单中存在 `taiyiflow-in-chrome__` 前缀工具，`whiteboard` 类要求存在至少一个 `whiteboard_` 前缀且不是 `whiteboard_open` 的工具；清单未携带时不做类别过滤。
3. **全文与摘要**：`BUNDLED` 技能、`default_skill_names` 中的技能以及 `ChatRequest.requested_skill_names` 点名的技能发送全文，其余可见技能只发送摘要（线上字段 `is_summary: true`）。全文加载失败时退回摘要并记入诊断；正文与摘要都为空时退回 `description`，仍为空则不发送。
4. **分组打包**：按来源分组为 `taiyiflow-{source}` 包（如 `taiyiflow-workspace`），每个技能的线上 `name` 是 slug（打包技能例外，使用 frontmatter `name`）。
5. **快照校验**：最多 50 个包、100 个技能，`content`+`summary`+`description` 总字符数不超过 4,000,000，包与技能的 `root_dir` 必须为空。

`requested_skill_names` 的线上值是「可见技能名 + 默认技能名 + 显式点名」，按小写去重并保持首次出现的顺序。

`attach`/`resume` 不重新扫描：请求复用会话 `RunContext` 中保存的 `client_skill_packages` 与 `requested_skill_names`，所以恢复后的技能集合与首次执行一致，不会因为本地文件在此期间被修改而变化。数字员工的子任务同样把父请求的技能快照原样传给子会话。

如果不配置 `skill_supplier`，也可以在 `ChatRequest` 中直接设置 `client_skill_packages`（与线上格式一致的列表），SDK 会做同样的校验。

## 完整示例

```python
import asyncio
import os
from pathlib import Path

from taiyiagent import (
    FileSystemSkillProvider,
    SkillManager,
    SkillRegistry,
    SkillSource,
    SkillSupplier,
    SkillSupplyPolicy,
    SkillTools,
    TaiyiAgent,
)


async def main() -> None:
    workspace = Path("./workspace")
    skills_dir = workspace / ".snz1dp" / "skills"
    supplier = SkillSupplier(
        SkillRegistry([FileSystemSkillProvider(skills_dir, SkillSource.WORKSPACE)]),
        SkillSupplyPolicy.local_only(),  # 不请求平台技能
    )
    async with TaiyiAgent(
        base_url=os.environ["TAIYIFLOW_BASE_URL"],
        api_key=os.environ["TAIYIFLOW_API_KEY"],
        flow_id=os.environ.get("TAIYIFLOW_FLOW_ID"),
        workspace=workspace,
        skill_supplier=supplier,
        default_skill_names=("ai-deploy-helper",),  # 该技能始终发送全文
    ) as agent:
        # 技能管理工具需要同时有供应商和管理器；传入 agent.skills 后才能上传与删除平台技能
        SkillTools(
            agent.skill_supplier,
            SkillManager(skills_dir, None, agent.skills),
            agent.default_skill_names,
        ).register(agent.plugins)

        session = agent.session()
        async for event in session.chat("按当前可用技能完成这个任务，并说明使用了哪些技能"):
            if event.message_text is not None:
                print(event.message_text, end="", flush=True)
        print()


asyncio.run(main())
```

不需要平台上传时，可以在构造参数中直接传 `skill_manager=SkillManager(skills_dir, None)`，省略上面的后置注册。`examples/skills.py` 是同一结构的最小版本。上述链路只经过离线测试，平台技能列表、正文读取与上传接口的真实行为仍需使用方联调。

### 构造参数

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `TaiyiAgent.skill_supplier` | `SkillSupplier \| None` | `None` | 为 `None` 时不供应技能 |
| `TaiyiAgent.default_skill_names` | `list[str] \| tuple[str, ...]` | `()` | 始终发送全文的技能名（按 slug 或 name 匹配，忽略大小写） |
| `TaiyiAgent.skill_manager` | `SkillManager \| None` | `None` | 与 `skill_supplier` 同时提供时注册技能管理工具 |
| `SkillSupplier(registry, policy)` | `SkillRegistry, SkillSupplyPolicy` | 策略默认全开 | `policy` 缺省时本地与平台来源都启用 |
| `SkillSupplyPolicy.local_enabled` | `bool` | `True` | 为 `False` 时供应空快照 |
| `SkillSupplyPolicy.platform_enabled` | `bool` | `True` | 是否向注册表请求平台来源 |
| `SkillSupplyPolicy.tolerate_platform_failure` | `bool` | `True` | 平台发现失败时跳过而不是抛错 |
| `SkillSupplyPolicy.local_only()` | 类方法 | — | `platform_enabled=False` 的快捷方式 |
| `FileSystemSkillProvider(root, source, limits)` | 路径、来源、`SkillLimits` | `limits` 取默认 | 本地目录来源 |
| `BundledSkillProvider(package, resource_roots, limits)` | 包名、资源根元组 | `limits` 取默认 | 包内资源来源 |
| `PlatformSkillProvider(client, limits, ttl_seconds, cache_size)` | `SkillClient` 等 | 300 秒、64 条 | 平台来源 |
| `SkillManager(workspace_skills, user_skills, client)` | 两个目录、`SkillClient` | 均可为 `None` | 未配置的目录不能创建或删除对应范围的技能 |
| `SkillLimits(...)` | 数据类 | 见上表 | 发现上限 |

## 技能管理工具

`SkillTools.register(agent.plugins)` 注册五个工具。它们与内置工具走同一条权限、Hook 与结果回报链（见[插件](plugins.md)与[Hook](hooks.md#一次工具调用的完整时序)）：

| 工具 | 权限分类 | 说明 |
|------|----------|------|
| `skill_list` | 只读 | 列出当前会话可见的技能 |
| `skill_fetch` | 只读 | 读取技能正文或已声明的附件 |
| `skill_create` | 写操作，`CONFIRM` 下需审批 | 在 workspace 或 user 范围创建本地技能 |
| `skill_upload` | 写操作，`CONFIRM` 下需审批 | 把本地技能打包上传到平台 |
| `skill_delete` | 写操作，`CONFIRM` 下需审批 | 删除本地技能或平台技能 |

工具的可见范围与请求快照一致：`skill_list` 只返回当前请求模式下可见的技能，`skill_fetch`/`skill_upload`/`skill_delete` 也只能命中可见技能。

### 技能标识：skill_dir > slug > name

`skill_fetch`、`skill_upload`、`skill_delete` 接受三种标识参数，按 `skill_dir` > `slug` > `name` 的顺序取第一个非空值，三者至少提供一个。匹配不区分大小写，并且任意一种标识都会同时与技能的 slug、name 和相对目录比较：

- `skill_dir`：本地技能目录名（如 `ai-deploy-helper`）；
- `slug`：目录短名，与 `skill_dir` 同义；
- `name`：frontmatter 的人类友好名称（如 `AI Deploy Helper`）。

`skill_fetch` 可带 `file` 参数读取附件：路径必须是 frontmatter `files` 中声明过的相对路径，文件须为技能目录内的常规文件。

### skill_create

| 参数 | 说明 |
|------|------|
| `content` | 必填，完整 `SKILL.md`。frontmatter `name` 是展示名，不要求等于目录名 |
| `name` | 人类友好名称；未提供 `skill_dir`/`slug` 时据此推导目录短名 |
| `slug` / `skill_dir` | 显式目录短名（`skill_dir` 优先），仅允许小写字母、数字和连字符，最长 64 字符 |
| `scope` | `workspace`（默认）或 `user`；对应目录未配置时报错 |
| `overwrite` | 默认 `false`：目录已存在时报错；`true` 时原子替换 |

目录短名的推导：显式 `skill_dir`/`slug` 原样使用（仍需通过格式校验）；否则取 `name` 参数，再缺省取 frontmatter `name`，经 NFKC 规范化、转小写、非字母数字字符替换为连字符后截取前 64 字符。纯中文等推不出 ASCII 短名的名称，使用 `skill-<sha256 前 12 位>` 作为目录名，同名恒定同目录。

创建过程先写入同级临时目录，再整体重命名为目标目录。`overwrite=true` 是**整目录替换**：新目录只包含本次写入的 `SKILL.md`，旧目录中的附件不会保留。

### skill_upload

只允许上传 workspace/user 范围的本地技能（compat、bundled、platform 来源会被拒绝）。上传前 SDK 在本地打包为 ZIP：

- 归档包含 `SKILL.md` 与 frontmatter 中声明的附件，最多 64 个条目，单文件不超过 1,000,000 字节，总大小不超过 4,000,000 字节；
- 声明的文件必须是技能目录内的常规文件，不能是符号链接；
- ZIP 中的路径以 `<slug>/` 为根。

可选的展示元数据随 multipart 字段透传：`display_name`（默认 frontmatter `name`）、`summary`（默认技能摘要）、`version`（默认 frontmatter `version`）。文件字段名为 `package_file`。成功结果为 `{"uploaded": true, "name": <slug>}`，平台返回 `id` 时一并带上。

平台侧对归档内容会再做一次校验（`inspect_skill_archive`）：拒绝路径穿越、绝对路径、隐藏条目、链接、重复条目、不支持的文件类型、超过 200 倍的压缩比，以及不等于一个带 frontmatter 的 `SKILL.md` 的归档。

### skill_delete

- workspace/user 技能：删除本地目录。技能目录解析后的真实路径必须位于配置的对应根目录内、不能是符号链接，且目录名必须等于 slug，否则拒绝。
- platform 技能：调用平台删除接口，需要管理器配置了 `SkillClient` 且技能带有平台 id。
- compat/bundled 技能：只读，拒绝删除。

## 同步

`SkillSynchronizer` 把平台技能归档安装到 user 目录，支持三种模式：`DISABLED`（默认，直接返回）、`CONFIRM`（调用 `confirmation` 回调，未配置回调视为拒绝，返回 `CONFIRMATION_REQUIRED`）、`AUTO`（直接安装）。高风险技能在任何模式下都被拒绝；安装成功后若技能带平台 id，会向平台上报安装记录。

需要明确的现状：`SkillSynchronizer` 是独立导出的类，`TaiyiAgent` 与数字员工运行时都不会自动调用它；Worker 配置的 `sync-mode` 只接受 `DISABLED`，填写其他值会在启动时报配置错误。需要安装平台技能时，由使用方自行调用 `SkillSynchronizer.install(skill, archive)`，或使用 `SkillManager.install_archive(user_skills, slug, archive)`（目标已存在时报错，归档必须且只能包含一个带 frontmatter 的 `SKILL.md`）。

## 数字员工配置

Worker 的技能供应默认关闭：

```yaml
tools:
  skills:
    enabled: false
    platform-enabled: false
    workspace-dir: ./worker-workspace/.snz1dp/skills
    default-names: []
    bundled-resources: []
    tolerate-platform-failure: true
    sync-mode: DISABLED
```

`user-dir` 与 `compat-dir` 默认不配置，需要时按同样方式添加路径。

| 键 | 默认值 | 说明 |
|----|--------|------|
| `enabled` | `false` | 启用后注册 workspace 来源并注册技能管理工具 |
| `platform-enabled` | `false` | 追加平台来源 |
| `workspace-dir` | `<workspace>/.snz1dp/skills` | workspace 技能目录 |
| `user-dir` | 无 | user 技能目录；未配置时 `skill_create(scope="user")` 不可用 |
| `compat-dir` | 无 | compat 技能目录（只读） |
| `default-names` | `[]` | 始终发送全文的技能名 |
| `bundled-resources` | `[]` | `taiyiagent` 包内的打包技能资源根 |
| `tolerate-platform-failure` | `true` | 平台技能发现失败时跳过 |
| `sync-mode` | `DISABLED` | 当前只接受 `DISABLED` |

其余 Worker 配置见[数字员工](digital-worker.md)。

## 安全注意点与常见误区

- **技能文本是提示词的一部分**。来自平台或共享目录的技能会进入模型上下文，其中可能包含诱导性内容；只启用你信任的来源，`request_types` 等可见性过滤只是范围控制，不是内容审查。
- **技能不等于工具**。技能里描述的操作需要对应的工具已注册且通过权限检查；`CONFIRM` 策略下写操作仍会要求审批。
- **不要把 `.snz1dp` 之外的隐藏目录当作技能根**：发现阶段会跳过所有以 `.` 开头的子目录，技能子目录名不能以 `.` 开头。
- **改了本地文件但会话没变化**：`attach`/`resume` 复用首次执行的快照；需要新内容时新建执行（`chat`/`retry`/`repeat`）。
- **同名技能只剩一个**：低优先级来源的同名技能被静默丢弃，排查时用 `skill_list` 的 `source` 字段确认实际命中的来源。
- **`skill_create` 的 `overwrite` 不会保留旧附件**：需要保留附件时，直接编辑目录中的文件，或在覆盖前先备份。
