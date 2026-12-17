"""客户端环境提示：随新发起的流请求放在 tweaks.taiyiflow_environment 里，
让服务端模型知道客户端的操作系统、架构与可用工具。格式与桌面端、CLI 一致。"""

from __future__ import annotations

import asyncio
import platform
import shutil
import subprocess
from pathlib import Path

from .models import ChatRequest

ENVIRONMENT_TWEAK_KEY = "taiyiflow_environment"

_PROBED_TOOLS: tuple[tuple[str, ...], ...] = (
    ("node",),
    ("python3", "python"),
    ("rg",),
    ("uv",),
)
_PROBE_TIMEOUT_S = 3.0

_runtime_tools_cache: str | None = None
_runtime_tools_lock = asyncio.Lock()


def _goos() -> str:
    return platform.system().lower() or "unknown"


def _goarch() -> str:
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        return "amd64"
    if machine in {"aarch64", "arm64"}:
        return "arm64"
    if machine in {"x86", "i386", "i686"}:
        return "386"
    return machine or "unknown"


def build_environment_hint(
    working_dir: Path | str | None, tools_inline: str, client_kind: str = ""
) -> str:
    lines = [
        "<taiyiflow_environment>",
        f"操作系统: {_goos()}",
        f"CPU架构: {_goarch()}",
        f"工作目录: {working_dir or '(未设置)'}",
        "执行目标: client",
    ]
    if client_kind:
        lines.append(f"客户端类型: {client_kind}")
    if tools_inline:
        lines.append(f"可用工具: {tools_inline}")
    lines.append("</taiyiflow_environment>")
    return "\n".join(lines)


def detect_runtime_tools_inline() -> str:
    """探测 PATH 上的 node、python3、rg、uv 及其版本，如 "node v20.19.4, rg ripgrep 15.1.0"。"""
    parts: list[str] = []
    for candidates in _PROBED_TOOLS:
        for name in candidates:
            path = shutil.which(name)
            if not path:
                continue
            try:
                completed = subprocess.run(  # noqa: S603 -- 固定命令名与 --version，无外部输入
                    [path, "--version"],
                    capture_output=True,
                    text=True,
                    timeout=_PROBE_TIMEOUT_S,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            version = completed.stdout.strip().split("\n", 1)[0].strip()
            parts.append(f"{name} {version}" if version else name)
            break
    return ", ".join(parts)


async def apply_environment_hint(
    request: ChatRequest, working_dir: Path, client_kind: str = ""
) -> None:
    """进程内只探测一次工具；调用方自带的同名键会被覆盖。"""
    global _runtime_tools_cache
    if _runtime_tools_cache is None:
        async with _runtime_tools_lock:
            if _runtime_tools_cache is None:
                _runtime_tools_cache = await asyncio.to_thread(detect_runtime_tools_inline)
    tweaks = dict(request.tweaks or {})
    tweaks[ENVIRONMENT_TWEAK_KEY] = build_environment_hint(
        working_dir, _runtime_tools_cache, client_kind
    )
    request.tweaks = tweaks
