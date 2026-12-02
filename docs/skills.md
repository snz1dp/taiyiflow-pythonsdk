# 技能配置与供应

SKILL 供应链路把本地或平台技能按请求快照发送给平台。默认及显式请求的技能发送全文，其余可见技能发送摘要；attach/resume/retry/repeat 与子任务复用稳定快照，不重新扫描或扩张权限。

## 来源与优先级

| 优先级 | 来源 | 说明 |
|--------|------|------|
| 1 | workspace | 当前工作区技能 |
| 2 | user | 用户级技能 |
| 3 | compat | 兼容目录技能 |
| 4 | bundled | SDK 或使用方打包技能 |
| 5 | platform | 平台技能 |

高优先级同名来源优先。运行时同步模式当前只支持 `DISABLED`，不要配置自动同步并假设其已生效。

## 本地技能供应

```python
from pathlib import Path
from taiyiagent import TaiyiAgent
from taiyiagent.skills import (
    FileSystemSkillProvider,
    SkillRegistry,
    SkillSource,
    SkillSupplier,
    SkillSupplyPolicy,
)

workspace = Path("./workspace")
supplier = SkillSupplier(
    SkillRegistry(
        [
            FileSystemSkillProvider(
                workspace / ".snz1dp/skills",
                SkillSource.WORKSPACE,
            )
        ]
    ),
    SkillSupplyPolicy.local_only(),
)

agent = TaiyiAgent(
    ...,
    workspace=workspace,
    skill_supplier=supplier,
    default_skill_names=("my-skill",),
)
```

完整可运行示例见 `examples/skills.py`。

## 技能包与安全限制

技能 slug 使用小写字母、数字和连字符。归档只接受声明过的常规文件，并限制：

- 条目数量、单文件解压大小、总解压大小和路径深度；
- 路径穿越、绝对路径、隐藏条目、链接和不支持的文件类型；
- 异常压缩比与重复条目；
- 每个归档必须且只能包含一个带 frontmatter 的 `SKILL.md`。

技能上传 ZIP 的 multipart 字段以后端为准，使用 `package_file`，不是 Java 当前代码中的 `file`。

## 技能管理工具

同时提供 `skill_supplier` 与 `skill_manager` 时，可注册查询、读取、安装、更新、删除和显式同步工具。管理工具仍经过统一权限和 Hook 链，写操作需要审批。

### 技能标识：skill_dir > slug > name

`skill_fetch`、`skill_upload`、`skill_delete` 接受三种标识参数，优先级 `skill_dir` > `slug` > `name`，均大小写不敏感（对齐 Electron 契约）：

- `skill_dir`：本地技能目录名（如 `ai-deploy-helper`）；
- `slug`：目录短名，与 `skill_dir` 同义但语义上指代 slug；
- `name`：SKILL.md frontmatter 的人类友好名称（如 `AI Deploy Helper`），兼容既有用法。

三者至少提供一个，否则安全失败。

### skill_create 参数

| 参数 | 说明 |
|------|------|
| `content` | 必填，完整 SKILL.md（frontmatter `name` 为展示名，不再要求等于目录名） |
| `name` | 人类友好名称；未提供 `skill_dir`/`slug` 时自动推导目录短名（如 `AI Deploy Helper` → `ai-deploy-helper`） |
| `slug` / `skill_dir` | 显式目录短名（`skill_dir` 优先），仅允许小写字母、数字、连字符 |
| `scope` | `workspace`（默认）或 `user` |
| `overwrite` | 默认 `false`：同名目录已存在时报错；`true` 时原子替换 |

纯中文等非 ASCII 名称无法推导 ASCII slug 时，使用稳定的 `skill-<sha256 前 12 位>` 目录名兜底（同名恒定同目录）。

### skill_upload 展示元数据

`skill_upload` 支持可选 `display_name`（服务端展示名，默认技能原名称）、`summary`（摘要，默认技能 summary）、`version`（版本，默认技能 version），随 multipart 字段透传后端；仅可变本地技能（workspace/user）可上传。

技能可见性不等于工具授权：Flow Metadata、request mode、allowed tools 和权限策略仍共同过滤工具目录。

技能类别取自 frontmatter `metadata.tool_category`，缺席时回退 `category`，比较忽略大小写。当请求快照携带可用工具清单时：

- `browser`/`chrome` 类技能要求清单中存在 `taiyiflow-in-chrome__` 前缀工具；
- `whiteboard` 类技能要求清单中存在至少一个 `whiteboard_` 前缀且不是 `whiteboard_open` 的工具（仅有打开工具不算具备白板能力）；
- 快照未携带工具清单（`None`）时不做类别过滤。

## Worker 配置

Worker 的技能与平台来源默认关闭：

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

还可配置 `user-dir` 与 `compat-dir`。启用平台技能和管理工具前，应完成真实平台技能上传、读取与权限验收。
