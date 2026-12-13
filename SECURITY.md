# 安全策略

## 支持范围

只修复最新发布版本中的安全漏洞；历史版本不单独回补。

## 报告漏洞

1. 使用本仓库 GitHub 页面的 **Security → Report a vulnerability**（私有漏洞报告）提交，不要在公开 issue、讨论区或拉取请求中披露细节。
2. 报告请包含：受影响版本、复现步骤或概念验证、实际影响评估。请勿在报告中附上真实的 API Key、JWT 或 persistentToken。
3. 该入口需要仓库管理员开启 Private vulnerability reporting；未开启时，请通过所在组织内部的私密渠道联系仓库维护者。

## 响应时限

| 环节 | 时限 |
|------|------|
| 确认收到报告 | 3 个工作日 |
| 给出评估结论与修复计划 | 10 个工作日 |
| 严重、高危漏洞发布修复或缓解方案 | 90 天内 |
| 协调披露 | 修复版本发布后，或与报告方另行约定 |

超出时限未获回复时，可以先公开不含利用细节的摘要。

## 安全边界

SDK 提供以下保护，部署方仍需按[构建与部署](docs/deployment.md)完成自己的隔离：

- 工具执行统一经过权限检查、Hook 与结果回报；默认策略为 `CONFIRM`，Shell 命令白名单默认为空。
- `READONLY` 策略为只读白名单制（fail-closed）：白名单之外的工具（MCP 工具、自定义注册工具、`run_subtask`）一律拒绝，工具目录同步隐藏；显式 `allow` 权限规则可豁免单个工具（跨 SDK 提案 H1，决策 D1-A/D3-A）。`CONFIRM` 与 ask/plan 请求模式过滤维持写操作黑名单语义。
- `AUTO` 高危守卫覆盖间接执行载荷：`find -exec/-execdir/-ok/-okdir` 与 `find -delete` 一律拒绝（保守粒度，谓词作用域无法静态核实）；`git -c`/`--config-env` 注入可执行配置键按三层矩阵拒绝（跨 SDK 提案 M2，决策 D2-A；矩阵对齐 Electron `ff1c50e2` / Java `a80fcd2`）：17 个固定键精确匹配（`core.editor/pager/sshCommand/fsmonitor/askpass/gitProxy/hooksPath/alternateRefsCommand`、`diff.external`、`sequence.editor`、`interactive.diffFilter`、`gpg.program`、`gpg.ssh.program`、`sendemail.sendmailcmd`、`uploadpack.packObjectsHook`、`instaweb.httpd`、`man.cmd`）、整段前缀 `alias.`/`credential.`/`pager.`、9 个子键族（`filter.*.clean/smudge/process`、`diff.*.textconv/command`、`difftool.*.cmd`、`mergetool.*.cmd/path`、`browser.*.cmd/path`、`man.*.cmd/path`、`merge.*.driver`、`submodule.*.update`、`tar.*.command`），大小写不敏感。`--config-env` 命中注入键直接拒绝（值为环境变量名，载荷 argv 不可见）；`-c` 的 `!` 前缀 alias 定义体另按现有守卫递归复查。
- `AUTO` 高危守卫覆盖其余 git 间接执行入口（对齐 Electron `574fb275`）：`git config <可执行键> <值>` 写入（读取、`--unset` 与非可执行键的写入不受影响）、`git difftool -x/--extcmd`、`ext::` 远程传输、带值的 `git --exec-path`（不带值只打印路径，放行）一律拒绝。
- 包装命令不得遮蔽被包装命令：命令段开头的 `VAR=value` 只记为环境变量赋值、不占命令位（权限规则按其后的命令匹配）；`env`/`command`/`exec`/`nohup`/`time`/`builtin`、取值型包装 `xargs`/`timeout`/`nice`/`doas`/`strace`/`watch`（按 `sh -c` 拼接语义）与多调用二进制 `busybox`/`toybox` 逐层展开，内层命令本身进入候选并按同一套守卫判定（`xargs rm -rf ~` 与 `rm -rf ~` 结论一致）。命令行内的加载器类环境变量赋值（`LD_*`/`DYLD_*`/`PYTHON*`/`PERL5*`/`NODE_OPTIONS`/`BASH_ENV`/`ENV`/`RUBYOPT`/`GIT_CONFIG_*`/`GIT_SSH*`/`GIT_PAGER`/`PAGER`/`GIT_EDITOR`/`GIT_SEQUENCE_EDITOR`/`GIT_EXTERNAL_DIFF`/`EDITOR`/`VISUAL`）与 `shell_exec` 的 `env` 参数共用同一清单，`AUTO` 下一律拒绝。分析预算（候选数、输入长度）耗尽时按放宽预算重新分析，仍耗尽则拒绝（提示拆分命令或切换到确认模式）。
- File、Search 工具把路径限制在 workspace 内，并拒绝指向 workspace 外的符号链接；`list_files` 使用 `lstat`，符号链接只报自身名字，不跟随目标元数据。
- 项目指令目录（`CLAUDE.md`/`AGENTS.md` 等）在读取前解析符号链接并复查目录包含关系，指向目录外的链接被跳过。
- stdio MCP 不经过 shell，命令与显式环境变量默认全部拒绝。
- 持久令牌只保存在独立的加密凭证文件中（AES-256-GCM），不写入 workspace、state 或日志；读取凭证或密钥文件时，若 POSIX 权限宽于 0600 会记录告警（不拒绝读取，Windows 与部分挂载卷不适用）。
- 异常与日志脱敏覆盖 `__TOKEN__=`、`Authorization: Bearer/Basic`、`api_key`、`access_token`、`persistent_token` 的键值与 JSON 形式，以及 URL userinfo（`scheme://user:pass@host`）；persistentToken 换牌失败不把携带令牌的原始网络异常挂入异常链。保留纯文本日志 handler 时，可显式挂载 `RedactingFormatter` 使消息与 traceback 统一脱敏。

以下情况不在 SDK 的保护范围内，属于已知的边界（与 Java SDK 行为一致的对齐项已在权威计划 14.3/Q13 登记）：

- Shell、stdio MCP 的工作目录只做路径约束，不是操作系统沙盒；白名单内的命令继承当前进程的环境变量（含进程内已有的密钥），SDK 不做环境变量过滤。部署方应在受控环境中运行 Worker，避免在进程环境放置无关密钥。
- Shell 命令白名单只比对命令名（`argv[0]`），不分析参数语义；`AUTO` 高危守卫已覆盖常见破坏类别与上述间接执行形式，但静态守卫不能穷尽所有绕过（桌面端守卫的间接执行同步由桌面团队按提案跟进）。白名单只应加入可信命令，`AUTO` 策略仅用于完全受控的场景。
- `CONFIRM` 策略与 ask/plan 请求模式过滤按写操作黑名单分类：名单外的未分类工具不触发确认（无桌面端的「未分类 → confirm」桶）；需要更强约束时使用 `READONLY` 白名单档或显式 `ask`/`deny` 规则。
- Streamable HTTP MCP 的目标地址由调用方指定，SDK 不限制其访问回环、链路本地或云元数据地址。SDK 自建的客户端不跟随重定向；调用方自己传入开启了重定向的 `httpx.AsyncClient` 时，自定义请求头会随重定向发往新地址。
- 浏览器网络策略中，命中 `allowed_hosts` 的主机直接放行、不再做逐 IP 校验，存在 DNS 重绑定窗口（与 Java SDK 同构）；未命中白名单的主机仍逐地址校验。高敏环境请改用 `allowed_cidrs` 并配合网络层隔离。
- 工具审批裁决按 call ID 关联，不绑定会话；`before` Hook 改写后的参数不再重复过权限检查。Hook 与审批回调是调用方受信代码，恶意的宿主代码不在 SDK 威胁模型内。
- 会话取消或暂停后落下的工具结果不再回报平台（既有设计，与 Java SDK 一致）；平台以任务状态对账为权威。
- 路径检查与使用之间存在理论上的 TOCTOU 窗口；完整消除需要 dirfd 级系统调用改造，SDK 以 resolve+包含检查与拒绝写符号链接缓解，不宣称操作系统级沙盒。
- 凭证加密未使用 AAD 绑定文件路径（密文可被整体搬移到另一路径读取，前提是攻击者已同时取得密钥文件）；格式升级涉及旧文件迁移，登记为后续项。
- 未挂载脱敏 formatter 的纯文本日志 handler 会原样输出异常文本；库代码不自动配置 logging，handler 侧脱敏由调用方负责。
- persistentToken 换牌按第三方 xeai SSO 协议以 GET 查询参数携带令牌（Java SDK 相同），该端点访问日志可能记录令牌；请确保 SSO 端点仅经可信内网或 TLS 通道访问。
- 平台后端、模型服务与第三方身份系统的漏洞不属于本仓库，请向对应系统报告。
