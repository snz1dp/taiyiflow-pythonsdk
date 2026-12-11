"""request_user_action: ask the user personally to do something only they can do (AT-A).

The tool declares a suspension that rides the existing tool-suspend chain: the
platform raises an approval-style notification with ``attention{kind, url}``, the
user confirms on their desktop assistant and the run resumes. When the platform
does not support suspend/resume the tool degrades to an error instead of leaving a
session frozen that the platform cannot resume.
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from ..models import ToolCall, ToolResult
from ..plugins.definitions import tool_definition
from ..plugins.manager import PluginManager, ToolExecutionContext

REQUEST_USER_ACTION_MAX_TITLE_LENGTH = 40
REQUEST_USER_ACTION_DEFAULT_TIMEOUT_SECONDS = 1800
REQUEST_USER_ACTION_MAX_TIMEOUT_SECONDS = 86400
REQUEST_USER_ACTION_ATTENTION_KIND = "login"
REQUEST_USER_ACTION_UNSUPPORTED_MESSAGE = (
    "当前服务未开启挂起等待功能，无法等待用户完成操作。请改为告知用户需要其本人完成登录或授权，"
    "待用户回复已完成后再继续。"
)

DESCRIPTION = (
    "请用户本人完成一件只有本人能做的事，并暂停等待其完成，适用于登录网站、授权、扫码、输入验证码等场景。"
    "调用后会话挂起，用户在待办里确认「已完成，继续」后你会收到通过的结果并继续执行；"
    "用户选择「放弃」时返回错误。能自己完成的事情不要使用本工具；"
    "可以截图或用 ask_user 展示二维码让用户扫码时，优先用那种方式。"
)
_PROPERTIES: dict[str, Any] = {
    "title": {
        "type": "string",
        "description": "待办的标题，不超过 40 字，说明需要用户做什么，例如「登录某某平台」。",
    },
    "reason": {
        "type": "string",
        "description": "需要用户本人操作的原因，以及完成后你能继续做什么。",
    },
    "url": {
        "type": "string",
        "description": "可选。需要用户操作的页面地址（http 或 https），用户可从待办里一键打开。",
    },
    "timeout_seconds": {
        "type": "number",
        "description": "可选。最长等待时间（秒），默认 1800，最大 86400；超时后本次申请失效。",
    },
}

SupportSuspend = Callable[[], Awaitable[bool]]


class RequestUserActionPlugin:
    def __init__(self, support_suspend: SupportSuspend) -> None:
        self._support_suspend = support_suspend

    @staticmethod
    def register(manager: PluginManager, support_suspend: SupportSuspend) -> None:
        if support_suspend is None:
            raise ValueError("request_user_action requires a support_suspend supplier")
        plugin = RequestUserActionPlugin(support_suspend)
        manager.register(
            "request_user_action",
            plugin.request,
            definition=tool_definition(
                "request_user_action",
                DESCRIPTION,
                _PROPERTIES,
                required=("title", "reason"),
            ),
        )

    async def request(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            title, reason, url, timeout_seconds = _normalize(call.arguments_dict)
        except ValueError as invalid:
            return ToolResult.fail(call.id, str(invalid))
        try:
            supported = await self._support_suspend()
        except Exception:
            supported = False
        if not supported:
            return ToolResult.fail(call.id, REQUEST_USER_ACTION_UNSUPPORTED_MESSAGE)
        attention: dict[str, Any] = {"kind": REQUEST_USER_ACTION_ATTENTION_KIND}
        if url:
            attention["url"] = url
        result: dict[str, Any] = {"attention": attention}
        task_id = context.task_id if context is not None else None
        if task_id is not None and task_id.strip():
            result["correlation_id"] = task_id
        deadline = datetime.now(UTC) + timedelta(seconds=timeout_seconds)
        return ToolResult.suspended(
            call.id,
            result=result,
            response=f"{title}\n{reason}",
            deadline=deadline.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        )


def _normalize(arguments: Mapping[str, Any]) -> tuple[str, str, str, int]:
    title = _text(arguments, "title")
    if not title:
        raise ValueError("title不能为空")
    if len(title) > REQUEST_USER_ACTION_MAX_TITLE_LENGTH:
        raise ValueError(f"title 不能超过 {REQUEST_USER_ACTION_MAX_TITLE_LENGTH} 字")
    reason = _text(arguments, "reason")
    if not reason:
        raise ValueError("reason不能为空")

    url = _text(arguments, "url")
    if url:
        parsed = urlsplit(url)
        if (
            any(character.isspace() for character in url)
            or parsed.scheme.lower() not in {"http", "https"}
            or parsed.hostname is None
        ):
            raise ValueError("url 必须是完整的 http 或 https 地址")

    timeout_seconds = REQUEST_USER_ACTION_DEFAULT_TIMEOUT_SECONDS
    timeout = arguments.get("timeout_seconds")
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, int | float):
            raise ValueError(_timeout_message())
        if not math.isfinite(timeout) or not 1 <= timeout <= (
            REQUEST_USER_ACTION_MAX_TIMEOUT_SECONDS
        ):
            raise ValueError(_timeout_message())
        timeout_seconds = math.floor(timeout)
    return title, reason, url, timeout_seconds


def _timeout_message() -> str:
    return f"timeout_seconds 须为 1 到 {REQUEST_USER_ACTION_MAX_TIMEOUT_SECONDS} 之间的秒数"


def _text(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    return ""
