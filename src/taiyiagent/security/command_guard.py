"""AUTO-mode dangerous command guards aligned with the Java SDK DangerousCommandGuard.

Messages are kept verbatim so deny reasons match the Electron/Java reference. The download
guard always applies: the SDK shell plugin has no sandbox-off escape hatch, so the historical
"沙盒模式" wording is retained while the guard is unconditional. Includes the six deliberate
hardening classes beyond the Electron baseline (attached redirect tokens, bare system roots,
bare home roots, bounded eval/env -S recursion, bounded shell -c peeling, extended pipe
dynamic sources).
"""

from __future__ import annotations

import re
from collections.abc import Callable

from .shell_analysis import AnalysisLimits, AnalysisResult, Candidate, analyze

HIGH_RISK_EXECUTABLES = frozenset(
    {"shutdown", "reboot", "killall", "diskpart", "sudo", "halt", "poweroff"}
)
SHELL_EXECUTABLES = frozenset({"sh", "bash", "zsh", "ksh"})
SCRIPT_EXECUTABLES = frozenset(
    {
        "python",
        "python2",
        "python3",
        "perl",
        "ruby",
        "php",
        "node",
        "nodejs",
        "powershell",
        "powershell.exe",
        "pwsh",
        "pwsh.exe",
    }
)
SENSITIVE_READ_EXECUTABLES = frozenset(
    {
        "cat",
        "less",
        "more",
        "head",
        "tail",
        "vi",
        "vim",
        "nano",
        "xxd",
        "hexdump",
        "od",
        "strings",
        "cp",
        "mv",
        "scp",
        "rsync",
        "base64",
        "tee",
        "dd",
        "grep",
        "awk",
        "sed",
        "ls",
        "type",
        "get-content",
        "get-item",
        "copy-item",
        "import-csv",
    }
)

SENSITIVE_PATH_FRAGMENTS = (
    "/etc/passwd",
    "/etc/shadow",
    "/etc/gshadow",
    "/etc/sudoers",
    "/etc/master.passwd",
    ".ssh/",
    ".ssh\\",
    "id_rsa",
    "id_ecdsa",
    "id_ed25519",
    "id_dsa",
    "authorized_keys",
    "known_hosts",
    ".gnupg/",
    ".gnupg\\",
    ".aws/",
    ".aws\\",
    ".kube/",
    ".kube\\",
    ".docker/",
    ".docker\\",
    ".config/gcloud/",
    ".config\\gcloud\\",
    ".azure/",
    ".azure\\",
    ".config/azure/",
    ".config\\azure\\",
    ".git-credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "library/keychains",
    "system32\\config\\sam",
    "system32\\config\\system",
    "system32\\config\\security",
    "system32\\drivers\\etc\\hosts",
    "microsoft\\credentials",
    ".zshrc",
    ".bashrc",
    ".bash_profile",
    ".zprofile",
    ".profile",
    ".gitconfig",
    "psreadline",
    "consolehost_history.txt",
    "/.gem/",
    "/.terraform.d",
    "/.ansible",
    ".vault-token",
    "/.pki/",
    ".local/share/keyring",
    ".local\\share\\keyring",
    ".config/oci/",
    ".config\\oci\\",
    "/.mozilla",
    "/.thunderbird",
    ".config/google-chrome/",
    ".config/chromium/",
    "library/application support/google/chrome",
    "library/application support/chromium",
    "library/application support/firefox",
    "/etc/hosts",
    "/etc/fstab",
    "/etc/ssh",
    "/etc/ssl/private",
    "/etc/letsencrypt",
    "/etc/passwd-",
    "/etc/shadow-",
    "/etc/gshadow-",
    "system32\\config\\software",
    "system32\\config\\default",
    "system32\\winevt",
    "microsoft\\crypto",
    "microsoft\\protect",
)

SYSTEM_CRITICAL_PATHS = (
    "/etc/hosts",
    "/etc/passwd",
    "/etc/shadow",
    "/etc/gshadow",
    "/etc/sudoers",
    "/etc/fstab",
    "/etc/hostname",
    "/etc/resolv.conf",
    "/etc/sysctl.conf",
    "/etc/crontab",
    "/etc/anacrontab",
    "/etc/master.passwd",
    "/etc/hosts.allow",
    "/etc/hosts.deny",
    "/etc/nsswitch.conf",
    "/etc/ssh/sshd_config",
)

SYSTEM_DIRECTORIES = (
    "/etc/",
    "/usr/",
    "/bin/",
    "/sbin/",
    "/boot/",
    "/dev/",
    "/sys/",
    "/proc/",
    "/lib/",
    "/lib64/",
    "/var/",
)

HOME_DIRECTORY_FRAGMENTS = (
    "~/documents",
    "~/desktop",
    "~/downloads",
    "~/pictures",
    "~/music",
    "~/videos",
    "~/movies",
    "/home/",
)

HISTORY_PATHS = (
    ".bash_history",
    ".zsh_history",
    ".python_history",
    ".lesshst",
    ".viminfo",
    "authorized_keys",
    "psreadline",
    "consolehost_history.txt",
)

SCRIPT_FILE_ACCESS_PATTERNS = (
    "open(",
    "open (",
    "io.read",
    "fileinput",
    "shutil.copy",
    "shutil.move",
    "os.path.join",
    "subprocess",
    "open(my $fh",
    "open(file",
    "file.open",
    "file.read",
    "require('fs')",
    'require("fs")',
    "readfilesync",
    "createreadstream",
    "file_get_contents",
    "fopen(",
    "get-content",
    "get-item",
    "copy-item",
    "import-csv",
)

SCRIPT_DESTRUCTIVE_APIS = (
    "os.remove",
    "os.unlink",
    "shutil.rmtree",
    "os.chmod",
    "os.chown",
    "os.system",
    "subprocess.run",
    "subprocess.call",
    "subprocess.popen",
    "path.unlink",
    "path.rmdir",
    "unlinksync",
    "rmsync",
    "rmdirsync",
    "chmodsync",
    "chownsync",
    "fileutils.rm_rf",
    "fileutils.rm",
    "unlink(",
    "remove-item",
    "clear-content",
    "set-content",
    "stop-process",
    "format-volume",
    "clear-disk",
    "remove-partition",
    "stop-computer",
    "restart-computer",
    "remove-itemproperty",
    "clear-item",
)
# 解释器自身就在 bin/ 等系统目录里，整条命令匹配会把任意 unlink 误判成删除系统路径；
# 只认破坏性调用同一行的实参窗口内的路径。实参窗口以 "(" 或空白起头：
# PowerShell cmdlet 形如 Remove-Item ~/Documents/x，不带括号
SCRIPT_DESTRUCTIVE_CALL = re.compile(
    r"(?:"
    + "|".join(re.escape(api.removesuffix("(")) for api in SCRIPT_DESTRUCTIVE_APIS)
    + r")(?:\s*\(\s*|\s+)[^)\n]{0,200}"
)
# 系统目录片段带尾斜杠：既匹配不到 rm_rf("/etc") 这种无尾斜杠写法，又会误中 /tmp/lib/x 这类子串；
# 实参窗口里按完整路径段匹配，目录名后须接斜杠、引号、空白或结尾
_SCRIPT_SYSTEM_DIR_SEGMENTS = tuple(
    d.rstrip("/") for d in (*SYSTEM_DIRECTORIES, *HOME_DIRECTORY_FRAGMENTS) if d.startswith("/")
)
_SCRIPT_SYSTEM_DIR = re.compile(
    r"(?:^|[\"'`\s(])("
    + "|".join(re.escape(d) for d in _SCRIPT_SYSTEM_DIR_SEGMENTS)
    + r")(?=[/\"'`\s)]|$)"
)
_SCRIPT_HOME_FRAGMENTS = tuple(f for f in HOME_DIRECTORY_FRAGMENTS if not f.startswith("/"))

VARIABLE_EXPANSION = re.compile(r"\$(?:[A-Za-z_0-9?@*#!]|\{|\()")
ENV_FILE = re.compile(
    r"(?:^|[\\/\s])\.env(?:\.(?!example\b|sample\b)[a-z0-9_-]+)?(?=$|[\\/\s])",
    re.IGNORECASE | re.ASCII,
)
MAC_HOME_ROOT = re.compile(r"(?:^|\s)/users/[^/\s]+/?(?=$|\s)", re.ASCII)
DEV_TCP_UDP = re.compile(r"/dev/(?:tcp|udp)/")
SH_INTERACTIVE_REDIRECT = re.compile(r"\b(?:ba|z)?sh\s+-i\s*>&", re.ASCII)
WINDOWS_SYSTEM_PATH = re.compile(
    r"""system32|\\windows\\|[a-z]:\\windows(?:\\|["']|\s|$)|%systemroot%"""
    r"""|\\program files(?:\\|["']|\s|$)|\\programdata(?:\\|["']|\s|$)""",
    re.ASCII,
)
WINDOWS_USER_PATH = re.compile(
    r"""\\users(?:\\|["']|\s|$)|%userprofile%"""
    r"""|\\(?:desktop|documents|downloads|pictures|music|videos)(?:\\|["']|\s|$)""",
    re.ASCII,
)
RM_WORD = re.compile(r"\brm\s", re.ASCII)
LEADING_REDIRECT = re.compile(r"^\s*>", re.ASCII)
CURL_SHORT_OUTPUT = re.compile(r"-[a-z]*o(.*)", re.IGNORECASE | re.ASCII)
REDIRECT_TOKEN = re.compile(r"(?:\d+|&)?>>?(?:&|\|)?", re.ASCII)
_RECURSIVE_FLAG = re.compile(r"-[a-z]*r.*")
_FORCE_FLAG = re.compile(r"-[a-z]*f.*")
_SYMLINK_FLAG = re.compile(r"-[a-z]*s.*")
_RSYNC_FETCH_FLAG = re.compile(r"-[a-z]*[ra].*")
_PKILL_FORCE_FLAG = re.compile(r"-[a-z]*9.*")
_FORMAT_DRIVE = re.compile(r"[a-z]:")
_SHELL_FLAG = re.compile(r"-[a-zA-Z]+")
DYNAMIC_SCRIPT_SOURCES = frozenset({"base64", "xxd", "echo", "curl", "wget"})
MAX_DYNAMIC_NESTING = 4
_DOWNLOAD_EXECUTABLES = frozenset({"wget", "scp", "ftp", "sftp", "fetch", "aria2c", "axel"})
_GLOBAL_WRITE_MODES = frozenset({"777", "a+rwx", "a+rw", "a=rwx"})
_POWER_SHELL_EXECUTABLES = frozenset({"powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_POWER_SHELL_HIGH_RISK = frozenset(
    {
        "format-volume",
        "clear-disk",
        "remove-partition",
        "stop-computer",
        "restart-computer",
        "remove-itemproperty",
        "clear-item",
    }
)


_LOADER_ENV_KEYS = frozenset(
    {
        "bash_env",
        "env",
        "node_options",
        "node_path",
        "perl5opt",
        "rubyopt",
        "git_config_parameters",
        # git's own execution-class variables (also applied to VAR=value on the command line)
        "git_pager",
        "pager",
        "git_editor",
        "git_sequence_editor",
        "git_external_diff",
        "editor",
        "visual",
    }
)
_LOADER_ENV_PREFIXES = ("git_config_", "git_ssh", "ld_", "dyld_", "python", "perl5")


def guard_loader_env(env: object) -> str | None:
    """AUTO-mode guard against loader-class env injection (Phase 18.2, Electron parity).

    Keys such as LD_PRELOAD / NODE_OPTIONS / PYTHONPATH can load arbitrary code
    outside the analyzed command line; the explicit ``env`` argument of shell_exec
    reintroduces this injection surface, so it is denied under AUTO (switch to
    CONFIRM to run with such variables). The same list covers ``VAR=value``
    assignments written in front of a command on the command line.
    """
    if not isinstance(env, dict):
        return None
    matched = [
        key
        for key in env
        if isinstance(key, str)
        and (
            key.lower() in _LOADER_ENV_KEYS
            or any(key.lower().startswith(prefix) for prefix in _LOADER_ENV_PREFIXES)
        )
    ]
    if not matched:
        return None
    return (
        f"检测到注入加载器类环境变量（{', '.join(matched)}），"
        "可在命令之外加载任意代码，当前为自动模式，拒绝执行。请切换到确认模式后再执行。"
    )


_BUDGET_EXHAUSTION_REASONS = frozenset({"max-candidates", "max-input-length"})
# Raised budget for re-analysis after exhaustion (Electron OVERFLOW_ANALYSIS_LIMITS): candidate
# count and input length scale linearly with the command; the depth budget stays unchanged.
OVERFLOW_ANALYSIS_LIMITS = AnalysisLimits(max_candidates=16384, max_input_length=1024 * 1024)
_BUDGET_EXHAUSTED_MESSAGE = (
    "命令包含过多子命令或过长，无法完整进行安全检查，当前为自动模式，拒绝执行。"
    "请拆分命令或切换到确认模式后再执行。"
)


def guard(
    command: str | None,
    analysis: AnalysisResult | None = None,
    *,
    reanalyze: Callable[[], AnalysisResult | None] | None = None,
) -> str | None:
    """Return the deny message, or None when the command passes all AUTO-mode guards.

    ``reanalyze`` re-runs the caller's analysis (which may come from structured
    ``command + args`` arguments) with :data:`OVERFLOW_ANALYSIS_LIMITS`; it defaults to
    re-analyzing ``command`` as raw shell text.
    """
    if analysis is None:
        analysis = analyze(command)
    if _budget_exhausted(analysis):
        # Commands past the budget never become candidates, so the guards would not see them:
        # re-analyze with the raised budget, and deny when it is still exhausted.
        overflow = (
            reanalyze()
            if reanalyze is not None
            else analyze(command, limits=OVERFLOW_ANALYSIS_LIMITS)
        )
        if overflow is None or _budget_exhausted(overflow):
            return _BUDGET_EXHAUSTED_MESSAGE
        analysis = overflow
    message = _guard_analysis(command or "", analysis)
    if message is None:
        message = guard_loader_env(analysis.env_assignments)
    return message


def guard_sensitive_paths(
    command: str | None, analysis: AnalysisResult | None = None
) -> str | None:
    """Return the deny message when the command touches credential-class sensitive paths.

    Unlike :func:`guard` (AUTO-only), this check also runs before the CONFIRM-mode
    confirmation prompt: credential paths must be rejected even if the user would
    confirm, mirroring taiyiflow-electron security.js. Explicit allow rules remain
    an administrator escape hatch and are evaluated before this check by the gate.
    """
    if analysis is None:
        analysis = analyze(command)
    if analysis is None:
        return None
    preview = (command or "").strip().lower()
    message = _sensitive_file_message(analysis, preview)
    if message is None:
        return None
    return message.replace(
        "当前为自动模式，拒绝执行。", "凭据类敏感路径受保护，用户确认也无法放行，拒绝执行。"
    )


def _budget_exhausted(analysis: AnalysisResult) -> bool:
    return any(reason in _BUDGET_EXHAUSTION_REASONS for reason in analysis.reasons)


def _guard_analysis(command: str, analysis: AnalysisResult) -> str | None:
    preview = command.strip().lower()
    for candidate in analysis.candidates:
        message = _dangerous_command_message(candidate)
        if message is not None:
            return message
    message = _fork_bomb_message(analysis, preview)
    if message is None:
        message = _reverse_shell_message(analysis, preview)
    if message is None:
        message = _sensitive_file_message(analysis, preview)
    if message is None:
        message = _network_download_message(analysis)
    if message is None:
        message = _destructive_action_message(analysis, preview)
    if message is None:
        message = _indirect_execution_message(analysis)
    if message is None:
        message = _script_destructive_message(analysis, preview)
    if message is None:
        message = _windows_destructive_message(analysis, preview)
    if message is None:
        message = _dynamic_execution_message(analysis)
    if message is None:
        message = _deep_nested_script_message(analysis)
    return message


def _dangerous_command_message(candidate: Candidate) -> str | None:
    base = candidate.executable_base
    args = _lower_args(candidate)
    if base in HIGH_RISK_EXECUTABLES or base.startswith("mkfs"):
        return f'检测到高风险命令 "{base}"，当前为自动模式，拒绝执行。请切换到确认模式后再执行。'
    if base == "dd" and any(arg.startswith("of=/dev/") for arg in args):
        return (
            '检测到高风险磁盘覆写命令 "dd of=/dev/"，当前为自动模式，拒绝执行。'
            "请切换到确认模式后再执行。"
        )
    if base in ("del", "rd") and "/s" in args:
        return f'检测到高风险命令 "{base} /s"，当前为自动模式，拒绝执行。请切换到确认模式后再执行。'
    if base == "format" and any(_FORMAT_DRIVE.fullmatch(arg) for arg in args):
        return (
            "检测到格式化磁盘操作（format），该操作不可逆，当前为自动模式，拒绝执行。"
            "请切换到确认模式后再执行。"
        )
    if base == "rm" and any(arg in ("/", "/*", "~") or arg.startswith("~/") for arg in args):
        return (
            "检测到递归删除危险目标（rm），该操作不可逆，当前为自动模式，拒绝执行。"
            "请切换到确认模式后再执行。"
        )
    if base == "rm" and any(_has_variable_expansion(arg) for arg in args):
        return (
            "检测到删除目标含未展开变量（rm），无法核实实际路径，该操作不可逆，"
            "当前为自动模式，拒绝执行。请切换到确认模式后再执行。"
        )
    return None


def _fork_bomb_message(analysis: AnalysisResult, preview: str) -> str | None:
    bases = _candidate_bases(analysis)
    if (":(){" in bases or ":" in bases) and (":(){" in preview or ": () {" in preview):
        return "检测到 Fork Bomb，当前为自动模式，拒绝执行。"
    if "perl" in bases and "fork while fork" in preview:
        return "检测到 Fork Bomb，当前为自动模式，拒绝执行。"
    if any(base.startswith("python") for base in bases) and "os.fork()" in preview:
        return "检测到 Fork Bomb，当前为自动模式，拒绝执行。"
    return None


def _reverse_shell_message(analysis: AnalysisResult, preview: str) -> str | None:
    bases = _candidate_bases(analysis)
    has_shell = bool(bases & SHELL_EXECUTABLES)
    if has_shell and (DEV_TCP_UDP.search(preview) or SH_INTERACTIVE_REDIRECT.search(preview)):
        return "检测到反向 Shell 网络重定向，当前为自动模式，拒绝执行。"
    for candidate in analysis.candidates:
        args = _lower_args(candidate)
        base = candidate.executable_base
        if base in ("nc", "ncat") and any(arg in ("-e", "-c") for arg in args):
            return "检测到 nc/ncat 反向 Shell，当前为自动模式，拒绝执行。"
        if (
            base == "socat"
            and any(arg.startswith("tcp") for arg in args)
            and any(arg.startswith("exec:") for arg in args)
        ):
            return "检测到 socat 反向 Shell，当前为自动模式，拒绝执行。"
    if bases & SCRIPT_EXECUTABLES:
        python_socket = any(base.startswith("python") for base in bases) and (
            "os.dup2(" in preview
            or "socket.socket(" in preview
            or "import socket,subprocess,os" in preview
        )
        if (
            python_socket
            or ("use socket;" in preview and "socket(" in preview)
            or "tcpsocket.open" in preview
            or "tcpsocket.new" in preview
            or "fsockopen(" in preview
            or "socket_create(" in preview
            or "system.net.sockets.tcpclient" in preview
            or "invoke-tcpclient" in preview
        ):
            return "检测到脚本语言反向 Shell，当前为自动模式，拒绝执行。"
    if "mkfifo" in bases and ("nc" in bases or "ncat" in bases) and has_shell:
        return "检测到命名管道反向 Shell，当前为自动模式，拒绝执行。"
    if "telnet" in bases:
        return "检测到 Telnet 反向 Shell 风险，当前为自动模式，拒绝执行。"
    return None


def _sensitive_file_message(analysis: AnalysisResult, preview: str) -> str | None:
    fragment = _matching_sensitive_path_fragment(preview)
    if fragment is None:
        return None
    bases = _candidate_bases(analysis)
    if bases & SENSITIVE_READ_EXECUTABLES:
        return f"检测到敏感文件访问（{fragment}），当前为自动模式，拒绝执行。"
    for candidate in analysis.candidates:
        if candidate.executable_base == "ln" and any(
            _SYMLINK_FLAG.fullmatch(arg.lower()) for arg in candidate.args
        ):
            return f"检测到符号链接指向敏感路径（{fragment}），当前为自动模式，拒绝执行。"
    if bases & SCRIPT_EXECUTABLES and _contains_any(preview, SCRIPT_FILE_ACCESS_PATTERNS):
        return f"检测到脚本语言访问敏感文件（{fragment}），当前为自动模式，拒绝执行。"
    if bases & {"base64", "xxd", "hexdump", "od"} and "|" in preview:
        return f"检测到通过编码绕过访问敏感文件（{fragment}），当前为自动模式，拒绝执行。"
    # 重定向写入与可执行名无关（echo/printf 等任意命令均可写文件），按操作符 token 检测
    for candidate in analysis.candidates:
        args = _lower_args(candidate)
        for index, arg in enumerate(args):
            if not REDIRECT_TOKEN.fullmatch(arg):
                continue
            target = args[index + 1] if index + 1 < len(args) else ""
            # >&N / 2>&1 / >&- 是 fd 复制或关闭而非文件写入；>& file 在 bash 中仍写文件
            if _is_discard_target(target) or target.isdigit():
                continue
            redirect_fragment = _matching_sensitive_path_fragment(target)
            if redirect_fragment is not None:
                return (
                    f"检测到重定向写入敏感文件（{redirect_fragment}），"
                    "当前为自动模式，拒绝执行。"
                )
    return None


def _network_download_message(analysis: AnalysisResult) -> str | None:
    for candidate in analysis.candidates:
        base = candidate.executable_base
        args = _lower_args(candidate)
        if base == "curl":
            # -o /dev/null, -o - and redirects to /dev/null discard output instead of downloading.
            writes_file = False
            for i, arg in enumerate(args):
                following = args[i + 1] if i + 1 < len(args) else ""
                if arg == "--remote-name" or arg.startswith("--remote-name="):
                    writes_file = True
                    break
                if arg == "--output":
                    if not _is_discard_target(following):
                        writes_file = True
                        break
                    continue
                if arg.startswith("--output="):
                    if not _is_discard_target(arg[len("--output=") :]):
                        writes_file = True
                        break
                    continue
                if REDIRECT_TOKEN.fullmatch(arg):
                    if not _is_discard_target(following):
                        writes_file = True
                        break
                    continue
                if arg.startswith("--"):
                    continue
                short_output = CURL_SHORT_OUTPUT.fullmatch(arg)
                if short_output is None:
                    continue
                target = short_output.group(1)
                if not target:
                    target = following
                if not _is_discard_target(target):
                    writes_file = True
                    break
            if writes_file:
                return "沙盒模式下不允许通过 curl 下载外部文件，请关闭沙盒或切换到确认模式。"
        if base in _DOWNLOAD_EXECUTABLES:
            return f"沙盒模式下不允许通过 {base} 下载外部文件，请关闭沙盒或切换到确认模式。"
        if base == "rsync" and any(_RSYNC_FETCH_FLAG.fullmatch(arg) for arg in args):
            return "沙盒模式下不允许通过 rsync 下载外部文件，请关闭沙盒或切换到确认模式。"
    return None


def _is_discard_target(target: str) -> bool:
    return target in ("/dev/null", "-")


def _is_bare_system_directory(args: list[str]) -> bool:
    # rm -rf /usr (no trailing slash) deletes the same tree as /usr/; the fragment lists use
    # trailing slashes for substring matching, so bare roots need an explicit equality check.
    return any(arg == directory[:-1] for arg in args for directory in SYSTEM_DIRECTORIES)


def _is_bare_home_root(args: list[str]) -> bool:
    return any(arg in ("/home", "/home/", "/users", "/users/") for arg in args)


def _destructive_action_message(analysis: AnalysisResult, preview: str) -> str | None:
    sensitive_fragment = _matching_sensitive_path_fragment(preview)
    critical_path = _matching_fragment(preview, SYSTEM_CRITICAL_PATHS)
    history_path = _matching_fragment(preview, HISTORY_PATHS)
    for candidate in analysis.candidates:
        base = candidate.executable_base
        args = _lower_args(candidate)
        targets = " ".join(args)
        recursive = any(_RECURSIVE_FLAG.fullmatch(arg) for arg in args)
        force = any(_FORCE_FLAG.fullmatch(arg) for arg in args)
        if base == "rm":
            if sensitive_fragment is not None:
                return f"检测到删除敏感文件（{sensitive_fragment}），该操作不可逆，已拦截。"
            if critical_path is not None:
                return f"检测到删除系统关键文件（{critical_path}），该操作不可逆，已拦截。"
            if (
                recursive
                and force
                and (
                    _contains_any(targets, HOME_DIRECTORY_FRAGMENTS)
                    or MAC_HOME_ROOT.search(targets)
                    or _is_bare_home_root(args)
                )
            ):
                return "检测到递归删除用户目录，该操作不可逆，已拦截。"
            if (recursive or force) and (
                _contains_any(targets, SYSTEM_DIRECTORIES) or _is_bare_system_directory(args)
            ):
                return "检测到删除系统目录文件，该操作不可逆，已拦截。"
        if (
            base == "chmod"
            and any(arg in _GLOBAL_WRITE_MODES for arg in args)
            and (sensitive_fragment is not None or critical_path is not None)
        ):
            return "检测到修改敏感或系统文件权限为全局可读写，已拦截。"
        if (
            base == "chmod"
            and any(arg in _GLOBAL_WRITE_MODES for arg in args)
            and any(_has_variable_expansion(arg) for arg in args)
        ):
            return "检测到全局可读写权限修改的目标含未展开变量，无法核实实际路径，已拦截。"
        if base == "chown" and (sensitive_fragment is not None or critical_path is not None):
            return "检测到修改敏感或系统文件所有者，已拦截。"
        if base == "chown" and any(_has_variable_expansion(arg) for arg in args):
            return "检测到修改文件所有者的目标含未展开变量，无法核实实际路径，已拦截。"
        if base == "dd" and any(arg.startswith("of=/dev/") for arg in args):
            return "检测到磁盘覆写操作，该操作不可逆，已拦截。"
        if base == "dd" and any(
            arg.startswith("of=") and _has_variable_expansion(arg) for arg in args
        ):
            return "检测到磁盘覆写目标含未展开变量，无法核实实际设备，已拦截。"
        if (
            base == "kill"
            and any(arg in ("-9", "-kill") for arg in args)
            and any(arg in ("1", "-1") for arg in args)
        ):
            return "检测到终止关键系统进程，已拦截。"
        if base == "pkill" and any(_PKILL_FORCE_FLAG.fullmatch(arg) for arg in args):
            return "检测到批量强制终止进程，已拦截。"
        if base == "shred":
            return "检测到安全擦除文件操作，该操作不可逆，已拦截。"
        if base == "umount" and any(arg in ("/", "~") or arg.startswith("~/") for arg in args):
            return "检测到卸载文件系统操作，已拦截。"
        if base == "diskutil" and "unmount" in args:
            return "检测到卸载文件系统操作，已拦截。"
        if base == "init" and any(arg in ("0", "6") for arg in args):
            return "检测到关机/重启操作，已拦截。"
        if base == "truncate" and history_path is not None:
            return f"检测到截断历史文件（{history_path}），已拦截。"
        if any(REDIRECT_TOKEN.fullmatch(arg) for arg in args):
            if critical_path is not None:
                return f"检测到覆盖系统关键文件（{critical_path}），已拦截。"
            if history_path is not None:
                return f"检测到清空历史或敏感文件（{history_path}），已拦截。"
            if sensitive_fragment is not None and (base == ":" or "/dev/null" in targets):
                return f"检测到清空敏感文件内容（{sensitive_fragment}），已拦截。"
    if LEADING_REDIRECT.search(preview) and history_path is not None:
        return f"检测到清空历史文件（{history_path}），已拦截。"
    return None


_FIND_EXECUTABLES = frozenset({"find", "gfind"})
_FIND_EXEC_FLAGS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
# Fixed git -c/--config-env keys whose values are executed by git itself (proposal M2,
# D2-A; matrix aligned with Electron ff1c50e2 / Java a80fcd2). All lowercase; compared
# after .lower().
_GIT_INJECTION_KEYS = frozenset(
    {
        "core.editor",
        "core.pager",
        "core.sshcommand",
        "core.fsmonitor",
        "core.askpass",
        "core.gitproxy",
        "core.hookspath",
        "core.alternaterefscommand",
        "diff.external",
        "sequence.editor",
        "interactive.difffilter",
        "gpg.program",
        "gpg.ssh.program",
        "sendemail.sendmailcmd",
        "uploadpack.packobjectshook",
        "instaweb.httpd",
        "man.cmd",
    }
)
# Whole sections denied outright: sub-key names may embed arbitrary substrings
# (credential.<url>.helper, pager.<cmd>), so per-key enumeration is unreliable.
_GIT_INJECTION_SECTIONS = ("alias.", "credential.", "pager.")
# Keys shaped <section>.<name>.<executable-subkey>; key is already cut at the first '='.
_GIT_INJECTION_SUBKEYS = re.compile(
    r"^(?:filter\..+\.(?:clean|smudge|process)"
    r"|diff\..+\.(?:textconv|command)"
    r"|difftool\..+\.cmd"
    r"|mergetool\..+\.(?:cmd|path)"
    r"|browser\..+\.(?:cmd|path)"
    r"|man\..+\.(?:cmd|path)"
    r"|merge\..+\.driver"
    r"|submodule\..+\.update"
    r"|tar\..+\.command)$",
    re.ASCII,
)

# git global options whose following token is a value (skipped when locating the subcommand).
_GIT_GLOBAL_VALUE_OPTIONS = frozenset(
    {"-c", "--config-env", "-C", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
)
_GIT_EXEC_PATH = re.compile(r"--exec-path(?:=.*)?", re.IGNORECASE | re.ASCII)
_GIT_EXT_TRANSPORT = re.compile(r"^ext::", re.IGNORECASE | re.ASCII)
_GIT_DIFFTOOL_EXTCMD = re.compile(r"(?:-x|--extcmd)(?:=|$)", re.IGNORECASE | re.ASCII)


def _is_git_injection_key(key_lower: str) -> bool:
    return (
        key_lower in _GIT_INJECTION_KEYS
        or key_lower.startswith(_GIT_INJECTION_SECTIONS)
        or _GIT_INJECTION_SUBKEYS.fullmatch(key_lower) is not None
    )


def _indirect_execution_message(analysis: AnalysisResult, depth: int = 0) -> str | None:
    """Deny indirect execution payloads the argv[0] analysis cannot see (proposal M2, D2-A).

    Conservative granularity: find -exec/-execdir/-ok/-okdir and -delete are denied
    outright (predicate scope cannot be verified statically); git configuration injection
    keys are denied, and `!`-prefixed alias bodies are additionally re-checked through the
    existing guards with the dynamic-execution nesting budget.
    """
    for candidate in analysis.candidates:
        base = candidate.executable_base
        args = _lower_args(candidate)
        if base in _FIND_EXECUTABLES:
            if any(arg in _FIND_EXEC_FLAGS for arg in args):
                return (
                    "检测到 find 间接执行子命令（-exec/-execdir/-ok/-okdir），"
                    "无法核实实际执行内容，当前为自动模式，拒绝执行。请切换到确认模式后再执行。"
                )
            if "-delete" in args:
                return (
                    "检测到 find -delete 批量删除，删除范围由谓词决定、无法静态核实，"
                    "当前为自动模式，拒绝执行。请切换到确认模式后再执行。"
                )
        if base == "git":
            message = (
                _git_config_injection_message(candidate.args, depth)
                or _git_indirect_execution_message(candidate.args)
                or _git_config_write_message(candidate.args)
            )
            if message is not None:
                return message
    return None


def _git_indirect_execution_message(args: tuple[str, ...]) -> str | None:
    """difftool --extcmd, ext:: transports and --exec-path run commands outside the argv
    command position."""
    for i, arg in enumerate(args):
        if _GIT_EXT_TRANSPORT.match(arg):
            return (
                "检测到 git ext:: 远程传输可执行任意命令，无法核实实际执行内容，"
                "当前为自动模式，拒绝执行。请切换到确认模式后再执行。"
            )
        # --exec-path without a value only prints the current path.
        if _GIT_EXEC_PATH.fullmatch(arg) and ("=" in arg or i + 1 < len(args)):
            return (
                "检测到 git --exec-path 指定外部子命令的查找目录，无法核实实际执行内容，"
                "当前为自动模式，拒绝执行。请切换到确认模式后再执行。"
            )
    difftool_index = next((i for i, arg in enumerate(args) if arg == "difftool"), None)
    if difftool_index is not None and any(
        _GIT_DIFFTOOL_EXTCMD.match(arg) for arg in args[difftool_index + 1 :]
    ):
        return (
            "检测到 git difftool 外部命令执行（--extcmd），无法核实实际执行内容，"
            "当前为自动模式，拒绝执行。请切换到确认模式后再执行。"
        )
    return None


def _git_config_write_message(args: tuple[str, ...]) -> str | None:
    """`git config <executable key> <value>` persists the injection: later git calls run it."""
    index = 0
    while index < len(args) and args[index].startswith("-"):
        index += 2 if args[index] in _GIT_GLOBAL_VALUE_OPTIONS else 1
    if index >= len(args) or args[index] != "config":
        return None
    operands: list[str] = []
    i = index + 1
    while i < len(args):
        if args[i] == "--default":
            i += 1
        elif not args[i].startswith("-"):
            operands.append(args[i])
        i += 1
    if len(operands) < 2:
        return None
    key = operands[-2].strip().lower()
    if not _is_git_injection_key(key):
        return None
    return (
        f"检测到 git config 写入可执行配置键（{key}），写入后后续 git 调用即执行、无法静态核实，"
        "当前为自动模式，拒绝执行。请切换到确认模式后再执行。"
    )


def _git_config_injection_message(args: tuple[str, ...], depth: int) -> str | None:
    for i, arg in enumerate(args):
        value: str | None = None
        from_env = False
        if arg in ("-c", "--config-env") and i + 1 < len(args):
            value = args[i + 1]
            from_env = arg == "--config-env"
        elif arg.startswith("-c") and len(arg) > 2 and not arg.startswith("--"):
            value = arg[2:]
        elif arg.startswith("--config-env="):
            value = arg[len("--config-env=") :]
            from_env = True
        if value is None:
            continue
        key, sep, body = value.partition("=")
        key_lower = key.strip().lower()
        if not _is_git_injection_key(key_lower):
            continue
        # --config-env carries an environment-variable name, not the config value: the
        # real payload is invisible in argv and the '!' re-check cannot see it, so deny
        # outright (Electron ff1c50e2 / Java a80fcd2 fromEnv branch).
        if from_env:
            return (
                f"检测到 git 配置注入可执行键（{key.strip()}，值由 --config-env 从环境变量读取、"
                "无法静态核实），当前为自动模式，拒绝执行。请切换到确认模式后再执行。"
            )
        if sep and body.lstrip().startswith("!") and depth < MAX_DYNAMIC_NESTING:
            script = body.lstrip()[1:]
            nested = analyze(script)
            nested_preview = script.lower()
            inner = _dangerous_message_for_nested(
                nested, nested_preview
            ) or _indirect_execution_message(nested, depth + 1)
            if inner is not None:
                return f"检测到 git 配置注入高危命令：{inner}"
            if depth + 1 < MAX_DYNAMIC_NESTING:
                deeper = _dynamic_execution_message(nested, depth + 1)
                if deeper is not None:
                    return f"检测到 git 配置注入高危命令：{deeper}"
        return (
            f"检测到 git 配置注入可执行键（{key.strip()}），当前为自动模式，拒绝执行。"
            "请切换到确认模式后再执行。"
        )
    return None


def _dangerous_message_for_nested(analysis: AnalysisResult, preview: str) -> str | None:
    for candidate in analysis.candidates:
        message = _dangerous_command_message(candidate)
        if message is not None:
            return message
    return (
        _destructive_action_message(analysis, preview)
        or _reverse_shell_message(analysis, preview)
        or _network_download_message(analysis)
    )


def _script_destructive_message(analysis: AnalysisResult, preview: str) -> str | None:
    if not (_candidate_bases(analysis) & SCRIPT_EXECUTABLES):
        return None
    for match in SCRIPT_DESTRUCTIVE_CALL.finditer(preview):
        fragment = _matching_fragment(match.group(0), SENSITIVE_PATH_FRAGMENTS)
        if fragment is None:
            fragment = _matching_fragment(match.group(0), _SCRIPT_HOME_FRAGMENTS)
        if fragment is None:
            system_dir = _SCRIPT_SYSTEM_DIR.search(match.group(0))
            fragment = system_dir.group(1) if system_dir else None
        if fragment is None and MAC_HOME_ROOT.search(match.group(0)):
            fragment = "/users/"
        if fragment is None and WINDOWS_SYSTEM_PATH.search(match.group(0)):
            fragment = "Windows 系统目录"
        if fragment is not None:
            return f"检测到脚本语言对敏感路径执行破坏性操作（{fragment}），已拦截。"
    if "shutil.rmtree" in preview:
        return "检测到脚本语言递归删除目录，已拦截。"
    if "os.system" in preview and RM_WORD.search(preview):
        return "检测到脚本语言调用删除命令，已拦截。"
    return None


def _windows_destructive_message(analysis: AnalysisResult, preview: str) -> str | None:
    sensitive_fragment = _matching_sensitive_path_fragment(preview)
    for candidate in analysis.candidates:
        base = candidate.executable_base
        args = _lower_args(candidate)
        if base in ("del", "erase") and sensitive_fragment is not None:
            return "检测到删除 Windows 敏感文件，已拦截。"
        if (
            base in ("del", "erase")
            and _contains_any_arg(args, "/f", "/q", "/s", "/a")
            and WINDOWS_SYSTEM_PATH.search(preview)
        ):
            return "检测到删除 Windows 系统目录文件，已拦截。"
        if (
            base in ("rmdir", "rd")
            and _contains_any_arg(args, "/s", "-s")
            and (
                sensitive_fragment is not None
                or WINDOWS_SYSTEM_PATH.search(preview)
                or WINDOWS_USER_PATH.search(preview)
            )
        ):
            return "检测到递归删除 Windows 敏感目录，已拦截。"
        if (
            base == "taskkill"
            and _contains_any_arg(args, "/f", "-f")
            and (_contains_any_arg(args, "/im", "-im") or _pid_is_one(args))
        ):
            return "检测到强制终止 Windows 进程，已拦截。"
        if base == "sc" and _contains_any_arg(args, "delete", "config"):
            return "检测到修改或删除 Windows 系统服务，已拦截。"
        if base == "reg" and "delete" in args:
            return "检测到删除 Windows 注册表项，已拦截。"
        if base == "bcdedit":
            return "检测到修改 Windows 启动配置，已拦截。"
        if base == "vssadmin" and "delete" in args:
            return "检测到删除 Windows 卷影副本，已拦截。"
        if base == "cipher" and any(arg == "/w" or arg.startswith("/w:") for arg in args):
            return "检测到擦除 Windows 空闲空间，已拦截。"
        if base == "mountvol" and _contains_any_arg(args, "/d", "/n"):
            return "检测到卸载 Windows 卷，已拦截。"
        if base == "icacls" and _contains_any_arg(args, "/grant", "/deny", "/remove", "/reset"):
            if WINDOWS_SYSTEM_PATH.search(preview) or ("everyone" in preview and ":f" in preview):
                return "检测到修改 Windows 系统或公共权限，已拦截。"
        if (
            base == "takeown"
            and _contains_any_arg(args, "/r", "/d")
            and WINDOWS_SYSTEM_PATH.search(preview)
        ):
            return "检测到夺取 Windows 系统目录所有权，已拦截。"
        if base == "fsutil" and _contains_any_arg(
            args, "createnew", "truncate", "zero", "setzerodata"
        ):
            return "检测到 Windows 文件系统破坏性操作，已拦截。"
        if base == "sdelete":
            return "检测到 Windows 安全擦除操作，已拦截。"
        if base == "wmic" and _contains_any(
            " ".join(args), ("call terminate", "service delete", "process delete")
        ):
            return "检测到通过 wmic 终止进程或删除服务，已拦截。"
        if base == "netsh" and _contains_any(
            preview,
            (
                "firewall set opmode disable",
                "advfirewall set allprofiles state off",
                "set opmode mode=disable",
            ),
        ):
            return "检测到禁用 Windows 防火墙，已拦截。"
        if base == "net" and args and args[0] == "user" and "/add" in args:
            return "检测到添加 Windows 用户，已拦截。"
        if (
            base == "remove-item"
            and _contains_any_arg(args, "-recurse", "-force", "-r", "-f")
            and (
                sensitive_fragment is not None
                or WINDOWS_SYSTEM_PATH.search(preview)
                or WINDOWS_USER_PATH.search(preview)
            )
        ):
            return "检测到 PowerShell 递归删除敏感路径，已拦截。"
        if base in ("clear-content", "set-content") and sensitive_fragment is not None:
            return "检测到 PowerShell 覆盖敏感文件，已拦截。"
        if base == "stop-process" and ("-force" in args or _id_is_one(args)):
            return "检测到 PowerShell 终止关键进程，已拦截。"
        if base in _POWER_SHELL_HIGH_RISK:
            return f"检测到 PowerShell 高风险操作（{base}），已拦截。"
        if base == "set-executionpolicy" and _contains_any_arg(args, "bypass", "unrestricted"):
            return "检测到降低 PowerShell 执行策略，已拦截。"
        if base in _POWER_SHELL_EXECUTABLES and _contains_any_arg(args, "-enc", "-encodedcommand"):
            return "检测到 PowerShell Base64 编码命令，已拦截。"
    return None


def _pid_is_one(args: list[str]) -> bool:
    return any(
        arg in ("/pid", "-pid") and i + 1 < len(args) and args[i + 1] == "1"
        for i, arg in enumerate(args)
    )


def _id_is_one(args: list[str]) -> bool:
    return any(
        arg == "-id" and i + 1 < len(args) and args[i + 1] == "1" for i, arg in enumerate(args)
    )


def _dynamic_execution_message(analysis: AnalysisResult, depth: int = 0) -> str | None:
    pipe = _pipe_to_shell_message(analysis)
    if pipe is not None:
        return pipe
    for candidate in analysis.candidates:
        script: str | None = None
        label = ""
        if candidate.executable_base == "eval":
            script = " ".join(candidate.args)
            label = "eval 动态执行"
        elif candidate.executable_base == "env":
            args = candidate.args
            for i, arg in enumerate(args):
                if arg in ("-S", "--split-string") and i + 1 < len(args):
                    script = " ".join(args[i + 1 :])
                    label = "env -S 动态执行"
                    break
        if script is None:
            continue
        nested = analyze(script)
        # VAR=value assignments inside the re-tokenized payload are invisible to the top-level
        # analysis, so the loader-env list is applied to the nested result as well.
        loader_env = guard_loader_env(nested.env_assignments)
        if loader_env is not None:
            return f"检测到 {label}高危命令：{loader_env}"
        nested_preview = script.lower()
        for nested_candidate in nested.candidates:
            message = _dangerous_command_message(nested_candidate)
            if message is not None:
                return f"检测到 {label}高危命令：{message}"
        destructive = _destructive_action_message(nested, nested_preview)
        if destructive is not None:
            return f"检测到 {label}高危命令：{destructive}"
        indirect = _indirect_execution_message(nested, depth)
        if indirect is not None:
            return f"检测到 {label}高危命令：{indirect}"
        reverse_shell = _reverse_shell_message(nested, nested_preview)
        if reverse_shell is not None:
            return f"检测到 {label}高危命令：{reverse_shell}"
        download = _network_download_message(nested)
        if download is not None:
            return f"检测到 {label}高危命令：{download}"
        if depth < MAX_DYNAMIC_NESTING:
            deeper = _dynamic_execution_message(nested, depth + 1)
            if deeper is not None:
                return f"检测到 {label}高危命令：{deeper}"
        else:
            for deeper_candidate in nested.candidates:
                base = deeper_candidate.executable_base
                if base == "eval" or (base == "env" and "-S" in deeper_candidate.args):
                    return (
                        f"检测到 {label}高危命令：动态执行嵌套过深，无法完整解析，"
                        "当前为自动模式，拒绝执行。"
                    )
    return None


def _pipe_to_shell_message(analysis: AnalysisResult) -> str | None:
    candidates = analysis.candidates
    if not candidates:
        return None
    last = candidates[-1]
    if last.executable_base not in SHELL_EXECUTABLES:
        return None
    dynamic_upstream = any(
        candidate.executable_base in DYNAMIC_SCRIPT_SOURCES for candidate in candidates[:-1]
    )
    return (
        "检测到通过管道向 Shell 提供动态脚本，当前为自动模式，拒绝执行。"
        if dynamic_upstream
        else None
    )


def _shell_script_payload(args: tuple[str, ...]) -> str | None:
    for i, arg in enumerate(args):
        if arg == "-c" or (_SHELL_FLAG.fullmatch(arg) and "c" in arg.lower()):
            return args[i + 1] if i + 1 < len(args) else None
    return None


def _deep_nested_script_message(analysis: AnalysisResult) -> str | None:
    """When nesting exceeds the analysis budget, peel shell -c payloads layer by layer (bounded)."""
    if "max-depth" not in analysis.reasons:
        return None
    script: str | None = None
    for candidate in analysis.candidates:
        if candidate.executable_base not in SHELL_EXECUTABLES:
            continue
        payload = _shell_script_payload(candidate.args)
        if payload is not None:
            script = payload
    depth = 0
    while script is not None and depth < 32:
        nested = analyze(script)
        nested_preview = script.lower()
        for candidate in nested.candidates:
            message = _dangerous_command_message(candidate)
            if message is not None:
                return f"检测到深层嵌套高危命令：{message}"
        destructive = _destructive_action_message(nested, nested_preview)
        if destructive is not None:
            return f"检测到深层嵌套高危命令：{destructive}"
        reverse_shell = _reverse_shell_message(nested, nested_preview)
        if reverse_shell is not None:
            return f"检测到深层嵌套高危命令：{reverse_shell}"
        download = _network_download_message(nested)
        if download is not None:
            return f"检测到深层嵌套高危命令：{download}"
        next_script: str | None = None
        for candidate in nested.candidates:
            if candidate.executable_base not in SHELL_EXECUTABLES:
                continue
            payload = _shell_script_payload(candidate.args)
            if payload is not None:
                next_script = payload
        if next_script is None or next_script == script:
            break
        script = next_script
        depth += 1
    return None


def _lower_args(candidate: Candidate) -> list[str]:
    return [arg.lower() for arg in candidate.args]


def _candidate_bases(analysis: AnalysisResult) -> set[str]:
    return {candidate.executable_base for candidate in analysis.candidates}


def _has_variable_expansion(text: str) -> bool:
    return VARIABLE_EXPANSION.search(text) is not None


def _contains_any(text: str, fragments: tuple[str, ...]) -> bool:
    return any(fragment in text for fragment in fragments)


def _contains_any_arg(args: list[str], *values: str) -> bool:
    return any(value in args for value in values)


def _matching_fragment(text: str, fragments: tuple[str, ...]) -> str | None:
    return next((fragment for fragment in fragments if fragment in text), None)


def _matching_sensitive_path_fragment(text: str) -> str | None:
    fragment = _matching_fragment(text, SENSITIVE_PATH_FRAGMENTS)
    if fragment is not None:
        return fragment
    return ".env" if ENV_FILE.search(text) else None
