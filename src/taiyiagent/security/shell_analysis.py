"""Static shell command analysis aligned with the Java SDK ShellCommandAnalysis.

Produces executable candidates plus an opaque flag with reasons when the command cannot be
fully parsed within the analysis budget. The tokenizer deliberately splits attached redirect
operators (``echo x>file``) into standalone tokens, which is stricter than the Electron
reference and keeps the download/overwrite guards effective against no-space redirects.

Wrappers must not hide the command they run: leading ``VAR=value`` tokens are recorded as
environment assignments (never treated as a command), and env/command/exec/nohup/time/builtin,
the value-taking wrappers (xargs, timeout, nice, doas, strace, watch) and the multi-call
binaries (busybox, toybox) are unwrapped so the inner command becomes a candidate itself.
argv-level unwrapping consumes one token per layer and therefore does not spend the
script-nesting budget, which only re-tokenized shell scripts (``sh -c``, ``watch``) consume.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

MAX_DEPTH = 4
MAX_CANDIDATES = 64
MAX_INPUT_LENGTH = 64 * 1024

_UNIX_SHELLS = frozenset({"bash", "sh", "zsh"})
_POWER_SHELLS = frozenset({"powershell", "pwsh"})
_COMMAND_WRAPPERS = frozenset({"command", "exec", "nohup", "time", "builtin"})
_SHELL_FLAG = re.compile(r"-[a-zA-Z]+")
_ENV_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")


@dataclass(frozen=True, slots=True)
class AnalysisLimits:
    """Analysis budget; the defaults are the cross-SDK baseline (Electron SHELL_ANALYSIS_LIMITS)."""

    max_depth: int = MAX_DEPTH
    max_candidates: int = MAX_CANDIDATES
    max_input_length: int = MAX_INPUT_LENGTH


@dataclass(frozen=True, slots=True)
class Candidate:
    executable: str
    executable_base: str
    args: tuple[str, ...]
    normalized_prefix: str
    source: str
    depth: int


@dataclass(frozen=True, slots=True)
class AnalysisResult:
    candidates: tuple[Candidate, ...]
    opaque: bool
    reasons: tuple[str, ...]
    # VAR=value tokens seen in command position (segment-leading, env / export arguments);
    # they are not commands, but loader-class keys are denied by the guard.
    env_assignments: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Unwrapped:
    """Result of unwrapping a wrapper: the inner executable with its args, or a shell script."""

    executable: str | None
    args: tuple[str, ...]
    script: str | None


@dataclass(frozen=True, slots=True)
class _ValueWrapper:
    """Wrappers that run the command after their options.

    ``short``/``long`` are the options that take the following token as their value,
    ``positional`` the number of positional tokens before the command, and ``shell`` marks
    wrappers that join the remaining arguments with spaces and run them through ``sh -c``.
    """

    short: str
    long: tuple[str, ...]
    positional: int = 0
    runs_shell: bool = False


_COMMAND_VALUE_WRAPPERS: Final[dict[str, _ValueWrapper]] = {
    "xargs": _ValueWrapper(
        "ILnPsdEaeJRS",
        (
            "arg-file",
            "delimiter",
            "eof",
            "ignore-case",
            "max-lines",
            "max-args",
            "max-procs",
            "size",
        ),
    ),
    "timeout": _ValueWrapper("sk", ("signal", "kill-after"), positional=1),
    "nice": _ValueWrapper("n", ("adjustment",)),
    "doas": _ValueWrapper("uC", ("user", "config")),
    "strace": _ValueWrapper(
        "abeopsSuI",
        (
            "output",
            "expr",
            "attach",
            "string-limit",
            "user",
            "columns",
            "interruptible",
            "sort-summary",
        ),
    ),
    "watch": _ValueWrapper("n", ("interval",), runs_shell=True),
}
# Multi-call binaries run their first non-option argument as the command; busybox additionally
# hands ``-c`` the remaining arguments as a shell script.
_APPLET_SCRIPT_FLAGS: Final[dict[str, str | None]] = {"busybox": "-c", "toybox": None}


def executable_base(executable: str | None) -> str:
    normalized = (executable or "").replace("\\", "/")
    base = normalized[normalized.rfind("/") + 1 :].lower()
    return base[:-4] if base.endswith(".exe") else base


def analyze(
    raw_command: str | None = None,
    structured_command: str | None = None,
    structured_args: Sequence[str] | None = None,
    limits: AnalysisLimits | None = None,
) -> AnalysisResult:
    state = _State(limits or AnalysisLimits())
    raw = raw_command or ""
    command = (structured_command or "").strip()
    args = list(structured_args) if structured_args is not None else []
    args_length = sum(len(arg) for arg in args)
    input_length = len(raw) if raw else len(command) + args_length

    if input_length > state.limits.max_input_length:
        state.mark_opaque("max-input-length")
        if command and not raw:
            state.add_candidate(command, args, "structured", 0)
        return state.to_result()

    if raw.strip():
        _visit_raw(state, raw, 0)
    elif command:
        _visit(state, command, args, "structured", 0)
    return state.to_result()


def matches_command_prefix(candidate: Candidate | None, prefix: str | None) -> bool:
    """Prefix match against one candidate, mirroring matchesCommandPrefix in the reference."""
    if candidate is None:
        return False
    state = _State(AnalysisLimits())
    segments = _tokenize(state, (prefix or "").strip())
    if state.opaque or len(segments) != 1:
        return False
    tokens = segments[0]
    if not tokens:
        return False
    expected = tokens[0].lower()
    actual = candidate.executable.lower()
    if "/" in expected or "\\" in expected:
        executable_matches = actual.replace("\\", "/") == expected.replace("\\", "/")
    else:
        executable_matches = candidate.executable_base == executable_base(expected)
    if not executable_matches or len(candidate.args) < len(tokens) - 1:
        return False
    return all(candidate.args[i - 1].lower() == tokens[i].lower() for i in range(1, len(tokens)))


class _State:
    def __init__(self, limits: AnalysisLimits) -> None:
        self.limits = limits
        self.opaque = False
        self.reasons: list[str] = []
        self.candidates: list[Candidate] = []
        self.env_assignments: dict[str, str] = {}

    def mark_opaque(self, reason: str) -> None:
        self.opaque = True
        if reason not in self.reasons:
            self.reasons.append(reason)

    def record_env_assignment(self, token: str) -> None:
        key, sep, value = token.partition("=")
        if sep:
            self.env_assignments[key] = value

    def add_candidate(self, executable: str, args: Sequence[str], source: str, depth: int) -> bool:
        if not executable:
            return False
        if len(self.candidates) >= self.limits.max_candidates:
            self.mark_opaque("max-candidates")
            return False
        base = executable_base(executable)
        normalized = tuple(args)
        prefix = (base + " " + " ".join(normalized)).lower()
        self.candidates.append(Candidate(executable, base, normalized, prefix, source, depth))
        return True

    def to_result(self) -> AnalysisResult:
        return AnalysisResult(
            tuple(self.candidates), self.opaque, tuple(self.reasons), dict(self.env_assignments)
        )


def _visit(state: _State, executable: str, args: Sequence[str], source: str, depth: int) -> None:
    while True:
        if not state.add_candidate(executable, args, source, depth):
            return
        base = executable_base(executable)
        unwrapped = _unwrap(state, base, args)
        if unwrapped is None:
            return
        if unwrapped.script is not None:
            if depth >= state.limits.max_depth:
                state.mark_opaque("max-depth")
                return
            _visit_raw(state, unwrapped.script, depth + 1)
            return
        if unwrapped.executable is None:
            return
        # argv-level unwrapping: each layer consumes a token, so the nesting budget is kept
        # for re-tokenized scripts only (env env env env env rm -rf / must stay visible).
        executable, args, source = unwrapped.executable, unwrapped.args, "unwrapped"


def _unwrap(state: _State, base: str, args: Sequence[str]) -> _Unwrapped | None:
    """Peel one wrapper layer: shell scripts, env/command wrappers, value wrappers, applets."""
    script = _shell_script_argument(state, base, args)
    if script is not None:
        return _Unwrapped(None, (), script)
    if base == "export":
        for arg in args:
            if _ENV_ASSIGNMENT.fullmatch(arg):
                state.record_env_assignment(arg)
        return None
    if base == "env":
        return _unwrap_env(state, args)
    if base in _COMMAND_WRAPPERS:
        return _unwrap_command_wrapper(base, args)
    if base in _COMMAND_VALUE_WRAPPERS:
        return _unwrap_value_wrapper(base, args)
    if base in _APPLET_SCRIPT_FLAGS:
        script_flag = _APPLET_SCRIPT_FLAGS[base]
        if script_flag is not None and args and args[0] == script_flag:
            return _Unwrapped(None, (), " ".join(args[1:]))
        if not args or args[0].startswith("-"):
            return None
        return _Unwrapped(args[0], tuple(args[1:]), None)
    return None


def _visit_raw(state: _State, raw: str, depth: int) -> None:
    segments = _tokenize(state, raw)
    for segment in segments:
        if len(state.candidates) >= state.limits.max_candidates:
            state.mark_opaque("max-candidates")
            break
        start = 0
        # Leading VAR=value tokens are assignments for the segment's command, not a command.
        while start < len(segment) and _ENV_ASSIGNMENT.fullmatch(segment[start]):
            state.record_env_assignment(segment[start])
            start += 1
        if start >= len(segment):
            continue
        source = "unwrapped" if depth > 0 else "compound" if len(segments) > 1 else "raw"
        _visit(state, segment[start], segment[start + 1 :], source, depth)


def _shell_script_argument(state: _State, base: str, args: Sequence[str]) -> str | None:
    if base in _UNIX_SHELLS:
        for i, arg in enumerate(args):
            if arg == "-c" or (_SHELL_FLAG.fullmatch(arg) and "c" in arg.lower()):
                if i + 1 >= len(args):
                    state.mark_opaque("missing-shell-script")
                    return None
                return args[i + 1]
        return None
    if base == "cmd":
        for i, arg in enumerate(args):
            if arg.lower() == "/c":
                if i + 1 >= len(args):
                    state.mark_opaque("missing-shell-script")
                    return None
                return args[i + 1]
        return None
    if base in _POWER_SHELLS:
        for i, arg in enumerate(args):
            if arg.lower() in ("-command", "-c"):
                if i + 1 >= len(args):
                    state.mark_opaque("missing-shell-script")
                    return None
                return args[i + 1]
    return None


def _unwrap_env(state: _State, args: Sequence[str]) -> _Unwrapped | None:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            break
        if _ENV_ASSIGNMENT.fullmatch(arg):
            state.record_env_assignment(arg)
            index += 1
            continue
        if arg in ("-u", "--unset", "-C", "--chdir"):
            index += 2
            continue
        if arg in ("-S", "--split-string"):
            state.mark_opaque("dynamic-env")
            return None
        if arg.startswith("-"):
            index += 1
            continue
        break
    if index >= len(args):
        return None
    return _Unwrapped(args[index], tuple(args[index + 1 :]), None)


def _unwrap_command_wrapper(base: str, args: Sequence[str]) -> _Unwrapped | None:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            break
        takes_value = (base == "exec" and arg == "-a") or (
            base == "time" and arg in ("-o", "--output", "-f", "--format")
        )
        if takes_value:
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        break
    if index >= len(args):
        return None
    return _Unwrapped(args[index], tuple(args[index + 1 :]), None)


def _unwrap_value_wrapper(base: str, args: Sequence[str]) -> _Unwrapped | None:
    spec = _COMMAND_VALUE_WRAPPERS[base]
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            break
        if arg.startswith("--"):
            index += 1 if "=" in arg or arg[2:] not in spec.long else 2
            continue
        if len(arg) > 1 and arg.startswith("-"):
            index += 2 if len(arg) == 2 and arg[1] in spec.short else 1
            continue
        break
    index += spec.positional
    if index >= len(args):
        return None
    rest = tuple(args[index:])
    # watch joins its command arguments with spaces and hands them to sh -c.
    return (
        _Unwrapped(None, (), " ".join(rest))
        if spec.runs_shell
        else _Unwrapped(rest[0], rest[1:], None)
    )


@dataclass(frozen=True, slots=True)
class _Heredoc:
    delimiter: str
    quoted: bool
    strip_tabs: bool
    end_index: int


def _parse_heredoc_operator(raw: str, start: int, state: _State) -> _Heredoc | None:
    index = start
    strip_tabs = False
    if index < len(raw) and raw[index] == "-":
        strip_tabs = True
        index += 1
    while index < len(raw) and raw[index] in (" ", "\t"):
        index += 1
    delimiter: list[str] = []
    quoted = False
    quote = ""
    while index < len(raw):
        c = raw[index]
        if quote:
            if c == quote:
                quote = ""
            else:
                delimiter.append(c)
            index += 1
            continue
        if c in ("'", '"'):
            quote = c
            quoted = True
            index += 1
            continue
        if c == "\\":
            quoted = True
            index += 1
            if index < len(raw):
                delimiter.append(raw[index])
                index += 1
            continue
        if c in " \t\r\n;|&<>()":
            break
        delimiter.append(c)
        index += 1
    if quote:
        state.mark_opaque("unclosed-quote")
        return None
    text = "".join(delimiter)
    if not text:
        state.mark_opaque("invalid-heredoc")
        return None
    return _Heredoc(text, quoted, strip_tabs, index - 1)


def _skip_heredoc_bodies(
    raw: str, newline_index: int, heredocs: list[_Heredoc], state: _State
) -> int:
    index = newline_index + 1
    for heredoc in heredocs:
        terminated = False
        while index < len(raw):
            line_end = raw.find("\n", index)
            if line_end == -1:
                line_end = len(raw)
            line = raw[index:line_end]
            if line.endswith("\r"):
                line = line[:-1]
            terminator = line.lstrip("\t") if heredoc.strip_tabs else line
            if terminator == heredoc.delimiter:
                index = line_end + 1
                terminated = True
                break
            # Unquoted delimiters allow shell expansion inside the body; keep the safe downgrade.
            if not heredoc.quoted:
                if "`" in line or "$(" in line:
                    state.mark_opaque("command-substitution")
                elif "$" in line:
                    state.mark_opaque("dynamic-expansion")
            index = line_end + 1
        if not terminated:
            state.mark_opaque("unclosed-heredoc")
            return len(raw)
    return index - 1


def _tokenize(state: _State, raw: str) -> list[list[str]]:
    segments: list[list[str]] = [[]]
    current: list[str] = []
    token_started = False
    quote = ""
    pending_heredocs: list[_Heredoc] = []
    length = len(raw)

    def push_token() -> None:
        nonlocal token_started
        if not token_started:
            return
        segments[-1].append("".join(current))
        current.clear()
        token_started = False

    def push_segment() -> None:
        push_token()
        if segments[-1]:
            segments.append([])

    index = 0
    while index < length:
        c = raw[index]
        next_c = raw[index + 1] if index + 1 < length else ""
        has_next = index + 1 < length

        if quote == "'":
            if c == "'":
                quote = ""
            else:
                current.append(c)
            token_started = True
            index += 1
            continue
        if quote == '"':
            if c == '"':
                quote = ""
                token_started = True
                index += 1
                continue
            if c == "\\" and has_next:
                if next_c == "\n":
                    index += 2
                    continue
                current.append(next_c)
                index += 2
                token_started = True
                continue
            if c == "`" or (c == "$" and next_c == "("):
                state.mark_opaque("command-substitution")
            elif c == "$" and not segments[-1]:
                # Expansion in command position can spell any executable; argument position cannot.
                state.mark_opaque("dynamic-expansion")
            current.append(c)
            token_started = True
            index += 1
            continue

        if c in ("'", '"'):
            quote = c
            token_started = True
            index += 1
            continue
        if c == "#" and not token_started:
            line_end = raw.find("\n", index)
            index = length if line_end == -1 else line_end
            continue
        if c == "\\":
            if next_c == "\n":
                index += 2
                continue
            token_started = True
            if has_next:
                current.append(next_c)
                index += 2
            else:
                current.append(c)
                state.mark_opaque("trailing-escape")
                index += 1
            continue
        if c == "`" or (c == "$" and next_c == "("):
            state.mark_opaque("command-substitution")
            current.append(c)
            token_started = True
            index += 1
            continue
        if c == "$" and next_c == "'":
            token_started = True
            index += 2
            closed = False
            while index < length:
                inner = raw[index]
                if inner == "'":
                    closed = True
                    break
                if inner == "\\" and index + 1 < length:
                    current.append(raw[index + 1])
                    index += 2
                    continue
                current.append(inner)
                index += 1
            if not closed:
                state.mark_opaque("unclosed-quote")
            index += 1
            continue
        if c == "$" and not segments[-1]:
            state.mark_opaque("dynamic-expansion")
        if c == "(":
            state.mark_opaque("subshell")
        if c == "{":
            command_position = not segments[-1]
            reserved_word_form = not token_started and (not has_next or next_c in " \t\r\n;|&")
            if command_position or reserved_word_form:
                state.mark_opaque("subshell")
        if c in (" ", "\t", "\r"):
            push_token()
            index += 1
            continue
        if c in ("\n", ";"):
            if c == ";" and next_c == ";":
                index += 1
            push_segment()
            if c == "\n" and pending_heredocs:
                index = _skip_heredoc_bodies(raw, index, pending_heredocs, state)
                pending_heredocs.clear()
            index += 1
            continue
        if c == "|":
            if next_c == "|":
                index += 1
            push_segment()
            index += 1
            continue
        if c == "&":
            if next_c == ">":
                # bash &> / &>> redirect operator: emit as a standalone token.
                operator = "&>"
                consumed = 1
                if index + 2 < length and raw[index + 2] == ">":
                    operator += ">"
                    consumed = 2
                push_token()
                segments[-1].append(operator)
                index += consumed + 1
                continue
            if next_c == "&":
                index += 1
            push_segment()
            index += 1
            continue

        if (
            c == "<"
            and next_c == "<"
            and not (index + 2 < length and raw[index + 2] == "<")
            and not (index > 0 and raw[index - 1] == "<")
        ):
            heredoc = _parse_heredoc_operator(raw, index + 2, state)
            if heredoc is not None:
                current.append("<<" + ("-" if heredoc.strip_tabs else "") + heredoc.delimiter)
                token_started = True
                pending_heredocs.append(heredoc)
                index = heredoc.end_index + 1
                continue

        if c in (">", "<"):
            # Attached redirect operators are separate shell tokens (echo x>file ≡ echo x > file).
            # Splitting them keeps the download/overwrite guards effective against no-space
            # redirects. Deliberate hardening beyond the Electron reference, which keeps them
            # attached to the adjacent word and misses these forms.
            if c == "<" and next_c == "<" and index + 2 < length and raw[index + 2] == "<":
                operator = "<<<"
                consumed = 2
            else:
                operator = c
                consumed = 0
                if next_c == c:
                    operator += c
                    consumed = 1
                after = index + consumed + 1
                if after < length and raw[after] == "&":
                    operator += "&"
                    consumed += 1
                elif c == ">" and after < length and raw[after] == "|":
                    # bash >| forces overwrite under noclobber; keep it in the operator
                    # token so the target stays a redirect target instead of a new command.
                    operator += "|"
                    consumed += 1
            prefix = "".join(current)
            fd_prefix = token_started and bool(prefix) and all(ch in "0123456789" for ch in prefix)
            if fd_prefix:
                operator = prefix + operator
                current.clear()
                token_started = False
            else:
                push_token()
            segments[-1].append(operator)
            index += consumed + 1
            continue

        current.append(c)
        token_started = True
        index += 1

    if quote:
        state.mark_opaque("unclosed-quote")
    push_token()
    return [segment for segment in segments if segment]
