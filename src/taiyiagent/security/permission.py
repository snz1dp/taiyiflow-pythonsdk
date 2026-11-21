"""Immutable permission configuration for :class:`~taiyiagent.security.gate.PermissionGate`.

Values originate only from the SDK constructor or worker YAML; there is no runtime mutation
channel, so skill content and model arguments cannot alter rules or policies.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType

from ..hooks import PermissionPolicy

_BROWSER_PREFIX = "taiyiflow-in-chrome__"


class PermissionRuleAction(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


@dataclass(frozen=True, slots=True)
class PermissionRule:
    """One rule applied to a tool name and/or a shell command prefix."""

    action: PermissionRuleAction
    tool_name: str = ""
    command_prefix: str = ""

    @classmethod
    def of(
        cls,
        action: str | None,
        tool_name: str | None = None,
        command_prefix: str | None = None,
    ) -> PermissionRule | None:
        """Normalize raw configuration values: unknown actions fall back to ASK, selectors are
        lowercased and trimmed, and entries without any selector are dropped (return None)."""
        normalized = (action or "").strip().lower()
        if normalized == "allow":
            parsed = PermissionRuleAction.ALLOW
        elif normalized == "deny":
            parsed = PermissionRuleAction.DENY
        else:
            parsed = PermissionRuleAction.ASK
        name = (tool_name or "").strip().lower()
        prefix = (command_prefix or "").strip().lower()
        if not name and not prefix:
            return None
        return cls(parsed, name, prefix)


class ToolCategory(StrEnum):
    SHELL = "shell"
    FILE = "file"
    BROWSER = "browser"
    SKILL = "skill"
    SCHEDULE = "schedule"

    @classmethod
    def from_key(cls, key: str | None) -> ToolCategory | None:
        if key is None:
            return None
        try:
            return cls(key.strip().lower())
        except ValueError:
            return None

    @staticmethod
    def of(tool_name: str | None) -> ToolCategory | None:
        if tool_name is None:
            return None
        if tool_name.startswith(_BROWSER_PREFIX):
            return ToolCategory.BROWSER
        if tool_name.startswith("skill_"):
            return ToolCategory.SKILL
        if tool_name.startswith("schedule_"):
            return ToolCategory.SCHEDULE
        if tool_name.startswith("process_") or tool_name in {
            "shell",
            "bash",
            "execute_command",
            "shell_exec",
            "task_stop",
            "task_delete",
            "task_cleanup",
        }:
            return ToolCategory.SHELL
        if tool_name in {
            "file_edit",
            "write_file",
            "document_unstructured",
            "read_file",
            "glob_files",
            "search_files",
        }:
            return ToolCategory.FILE
        return None


class WriteConfirmation(StrEnum):
    CONFIRM = "confirm"
    DIRECT = "direct"

    @classmethod
    def of(cls, value: str | None) -> WriteConfirmation:
        return cls.DIRECT if (value or "").strip().lower() == "direct" else cls.CONFIRM


class BrowserPermissionMode(StrEnum):
    ASK = "ask"
    FOLLOW_A_PLAN = "follow_a_plan"
    SKIP_ALL_PERMISSION_CHECKS = "skip_all_permission_checks"

    @classmethod
    def of(cls, value: str | None) -> BrowserPermissionMode:
        normalized = (value or "").strip().lower()
        if normalized == "follow_a_plan":
            return cls.FOLLOW_A_PLAN
        if normalized == "skip_all_permission_checks":
            return cls.SKIP_ALL_PERMISSION_CHECKS
        return cls.ASK


@dataclass(frozen=True)
class PermissionSettings:
    """Immutable gate settings; sequences and mappings are defensively copied on construction."""

    policy: PermissionPolicy = PermissionPolicy.READONLY
    rules: Iterable[PermissionRule] = ()
    write_confirmation: WriteConfirmation = WriteConfirmation.CONFIRM
    browser_permission_mode: BrowserPermissionMode = BrowserPermissionMode.ASK
    category_policies: Mapping[ToolCategory, PermissionPolicy] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "rules", tuple(rule for rule in self.rules if rule is not None))
        object.__setattr__(
            self, "category_policies", MappingProxyType(dict(self.category_policies))
        )
