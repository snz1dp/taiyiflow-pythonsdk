# 浏览器工具

浏览器是可选能力，默认 `DISABLED`。启用后注册 18 个 `taiyiflow-in-chrome__*` 工具，覆盖页签、导航、等待、交互、元素引用、截图、文本/控制台读取、受开关控制的 JavaScript 执行，以及固定返回不支持的 `set_browser_type` 占位工具。

## 安装

```bash
python -m pip install -e '.[browser]'
```

HEADLESS 还需调用方安装 Playwright Chromium。

## HEADLESS

```python
from taiyiagent import BrowserMode, BrowserSettings, TaiyiAgent

settings = BrowserSettings(
    mode=BrowserMode.HEADLESS,
    allowed_hosts=frozenset({"example.com"}),
)

agent = TaiyiAgent(..., browser_settings=settings)
```

HEADLESS 关闭时只关闭 SDK 自己创建的 Browser。

## REMOTE_CDP

```python
import os

settings = BrowserSettings(
    mode=BrowserMode.REMOTE_CDP,
    remote_endpoint=os.environ["TAIYIFLOW_CDP_ENDPOINT"],
    remote_headers={"Authorization": os.environ["TAIYIFLOW_CDP_AUTHORIZATION"]},
)
```

- endpoint 只接受 HTTP(S)/WS(S)，不允许 URL userinfo。
- SDK 只创建并管理自己的 BrowserContext 和页面，不接管既有页签，不关闭外部 Browser。
- endpoint 与 Authorization 不出现在普通配置快照或诊断输出中。
- Worker YAML 通过环境变量名称引用 endpoint 和 Authorization，不直接保存值。

## 网络与资源策略

导航只接受 `about:blank` 和无 userinfo 的 HTTP(S) URL。默认阻断本地、私网、链路本地、组播和未指定地址，可通过以下配置收敛放行：

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `allowed_hosts` | 空 | 精确主机 allowlist |
| `allowed_cidrs` | 空 | IP/CIDR allowlist |
| `action_timeout` | 15 秒 | 浏览器操作超时，最大 120 秒 |
| `max_pages_per_session` | 10 | 单会话页面上限 |
| `max_read_text_characters` | 8000 | 文本读取上限 |
| `max_console_messages` | 200 | 控制台消息上限 |
| `max_screenshot_bytes` | 10 MiB | 截图大小上限 |
| `execute_js_enabled` | `False` | JavaScript 执行开关 |

每个 flow + session 使用独立 BrowserContext、页签、console 与 element ref 状态。操作超时或取消会使对应浏览器会话失效。

截图只能写入 workspace 的 `.snz1dp/browser` 下。SDK 不提供浏览器下载与上传工具；截图理解复用媒体理解服务，不占用浏览器 action timeout。

## 参数兼容与固定行为

交互工具接受 Electron 风格参数别名，别名只在规范键**缺席**时生效（按键是否存在判断，与值无关），并全部声明在工具 schema 中：

| 工具 | 规范键 | 别名 | 语义 |
|------|--------|------|------|
| `type` | `clear` | `append` | `clear` 缺席时 `clear = !append`（`append` 默认 `false`） |
| `type` | `submit` | `press_enter` | `submit` 缺席时取 `press_enter`（默认 `false`） |
| `select_option` | `label` | `text` | `label` 键存在即优先（即使为空串，不回退 `text`）；`value`/`label` 必须二选一 |
| `read_text` | `max_characters` | `max_chars` | 钳制在 `[1, max_read_text_characters]` |
| `screenshot` | `input` | `input_value` | 仅用于理解提示词 |

- `screenshot` 拒绝自定义 `path`：键存在且非空白时直接失败，提示截图固定保存到会话 workspace（`.snz1dp/browser/`）并使用返回路径；空白 `path` 静默忽略。
- `set_browser_type` 是注册的占位工具（必填 `os`/`browser`），固定返回失败：Python SDK 浏览器运行时仅支持 Chromium，不能切换浏览器类型或 UserAgent 预设，不应重试。

完整示例见 `examples/browser.py`。

## 登录页探测

`navigate`、`tabs_create`、`click` 成功后，SDK 对当前页面地址做一次只读判断，命中时在结果末尾追加系统提示，引导模型调用 `request_user_action` 等待用户本人登录。探测不改变页面、不自动挂起，探测自身出错时结果保持原样。

命中时结果由对象变为文本：原结果的 JSON 序列化 + 空行 + 提示，例如 `{"clicked":true}\n\n[系统提示] 当前页面（<地址>）看起来是登录或授权页面…`。按 `result["tab_id"]` 等字段读取这三个工具结果的调用方需要先判断类型。

判定顺序：

1. 非 http/https 地址与 `about:blank` 不判。
2. 地址带 `ticket` 参数（SSO 登录回跳）不判。
3. 配置了 `login_path_patterns` 时只按声明匹配（对「路径 + #片段」做包含判断），不再使用后两条规则。
4. 与 SSO 登录地址同源且归一化路径相同则判定命中。
5. 路径（不区分大小写）包含 `/login`、`/signin`、`/logout`。

`BrowserSettings` 的三个相关设置：

| 设置 | 默认值 | 说明 |
|------|--------|------|
| `login_gate_detection` | `True` | 是否探测 |
| `login_path_patterns` | 空 | 声明的登录路径片段，例如 `('/auth/oauth',)`；声明后关闭第 4、5 条 |
| `sso_login_url` | 无 | SSO 登录地址；留空时读取一次平台 `/api/v1/config` 的 `xeai_sso_login_url`（读取失败 30 秒内不重试，只用第 5 条）。以 `/` 开头的值按 `base_url` 解析为绝对地址 |

Worker 对应 `tools.browser.login-gate-detection`、`login-path-patterns`、`sso-login-url`。
