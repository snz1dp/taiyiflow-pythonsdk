from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

from ..models import ToolCall, ToolResult
from ..plugins.definitions import tool_definition
from ..plugins.manager import PluginManager, ToolExecutionContext
from .archives import read_declared_skill_file
from .manager import SkillManager
from .models import SkillQuery, SkillSelection, SkillSource
from .supplier import SkillSupplier

_READ_ONLY = {SkillSource.COMPAT, SkillSource.BUNDLED, SkillSource.PLATFORM}
_IDENTIFIER_SCHEMA = {
    "name": {"type": "string"},
    "slug": {"type": "string"},
    "skill_dir": {"type": "string"},
}


class SkillTools:
    def __init__(
        self,
        supplier: SkillSupplier,
        manager: SkillManager,
        default_names: tuple[str, ...] = (),
    ) -> None:
        self.supplier = supplier
        self.manager = manager
        self.default_names = default_names

    def register(self, plugins: PluginManager) -> None:
        plugins.register(
            "skill_list",
            self.list,
            definition=tool_definition(
                "skill_list", "List skills visible to the current session", {}
            ),
        )
        plugins.register(
            "skill_fetch",
            self.fetch,
            definition=tool_definition(
                "skill_fetch",
                "Fetch visible skill content or a declared attachment; "
                "identify by skill_dir > slug > name",
                {**_IDENTIFIER_SCHEMA, "file": {"type": "string"}},
            ),
        )
        plugins.register(
            "skill_create",
            self.create,
            definition=tool_definition(
                "skill_create",
                "Create a local skill in an allowed scope; name is the friendly "
                "frontmatter name, skill_dir overrides the derived directory slug",
                {
                    "name": {"type": "string"},
                    "slug": {"type": "string"},
                    "skill_dir": {"type": "string"},
                    "content": {"type": "string"},
                    "scope": {"type": "string", "enum": ["workspace", "user"]},
                    "overwrite": {"type": "boolean"},
                },
                required=("content",),
            ),
        )
        plugins.register(
            "skill_upload",
            self.upload,
            definition=tool_definition(
                "skill_upload",
                "Upload a validated local skill archive to the platform; "
                "identify by skill_dir > slug > name",
                {
                    **_IDENTIFIER_SCHEMA,
                    "display_name": {"type": "string"},
                    "summary": {"type": "string"},
                    "version": {"type": "string"},
                },
            ),
        )
        plugins.register(
            "skill_delete",
            self.delete,
            definition=tool_definition(
                "skill_delete",
                "Delete an allowed local or platform skill; identify by skill_dir > slug > name",
                dict(_IDENTIFIER_SCHEMA),
            ),
        )

    async def list(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            skills = await self.supplier.visible_skills(
                self._query(context), self._selection(context)
            )
            values = [
                {
                    "name": skill.name,
                    "slug": skill.slug,
                    "description": skill.description,
                    "summary": skill.summary,
                    "source": skill.source.value,
                    "version": skill.version,
                    "read_only": skill.source in _READ_ONLY,
                    "missing_env": list(skill.missing_environment()),
                }
                for skill in skills
            ]
            return ToolResult.ok(call.id, {"skills": values})
        except Exception as exc:
            return ToolResult.fail(call.id, _safe_message(exc))

    async def fetch(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            reference = _identifier(call.arguments_dict)
            skill = await self.supplier.fetch(
                self._query(context), self._selection(context), reference
            )
            if skill is None:
                return ToolResult.fail(call.id, "Unknown or unavailable skill")
            result: dict[str, Any] = {
                "name": skill.name,
                "slug": skill.slug,
                "source": skill.source.value,
            }
            requested_file = call.arguments_dict.get("file", "")
            if not isinstance(requested_file, str):
                raise ValueError("Invalid skill file")
            if not requested_file.strip():
                result.update({"content": skill.body, "is_summary": False})
            else:
                result.update(
                    {
                        "file": requested_file,
                        "content": read_declared_skill_file(skill, requested_file),
                    }
                )
            return ToolResult.ok(call.id, result)
        except Exception as exc:
            return ToolResult.fail(call.id, _safe_message(exc))

    async def create(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            args = call.arguments_dict
            scope_name = args.get("scope", "workspace")
            if scope_name not in {"workspace", "user"}:
                raise ValueError("Invalid skill scope")
            scope = SkillSource.USER if scope_name == "user" else SkillSource.WORKSPACE
            content = _required(args, "content")
            slug = _create_slug(args, content)
            overwrite = args.get("overwrite") is True
            created = await self.manager.create(scope, slug, content, overwrite=overwrite)
            return ToolResult.ok(
                call.id,
                {
                    "created": True,
                    "name": created.slug,
                    "display_name": created.name,
                    "scope": scope.value,
                    "overwritten": overwrite,
                },
            )
        except Exception as exc:
            return ToolResult.fail(call.id, _safe_message(exc))

    async def upload(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            args = call.arguments_dict
            reference = _identifier(args)
            skill = await self.supplier.fetch(
                self._query(context), self._selection(context), reference
            )
            if skill is None or skill.source in _READ_ONLY or skill.skill_dir is None:
                raise ValueError("Only mutable local skills can be uploaded")
            display_name = args.get("display_name")
            if display_name is not None and (
                not isinstance(display_name, str) or not display_name.strip()
            ):
                raise ValueError("Invalid display_name")
            summary = args.get("summary")
            if summary is not None and (not isinstance(summary, str) or not summary.strip()):
                raise ValueError("Invalid summary")
            version = args.get("version")
            if version is not None and (not isinstance(version, str) or not version.strip()):
                raise ValueError("Invalid version")
            response = await self.manager.upload(
                skill,
                display_name=display_name.strip() if isinstance(display_name, str) else None,
                summary=summary.strip() if isinstance(summary, str) else None,
                version=version.strip() if isinstance(version, str) else None,
            )
            result: dict[str, Any] = {"uploaded": True, "name": skill.slug}
            if isinstance(response, dict) and isinstance(response.get("id"), str):
                result["id"] = response["id"]
            return ToolResult.ok(call.id, result)
        except Exception as exc:
            return ToolResult.fail(call.id, _safe_message(exc))

    async def delete(self, context: ToolExecutionContext, call: ToolCall) -> ToolResult:
        try:
            reference = _identifier(call.arguments_dict)
            skill = await self.supplier.find(
                self._query(context), self._selection(context), reference
            )
            if skill is None:
                return ToolResult.fail(call.id, "Unknown or unavailable skill")
            await self.manager.delete(skill)
            return ToolResult.ok(
                call.id, {"deleted": True, "name": skill.slug, "source": skill.source.value}
            )
        except Exception as exc:
            return ToolResult.fail(call.id, _safe_message(exc))

    @staticmethod
    def _query(context: ToolExecutionContext) -> SkillQuery:
        if not context.flow_id:
            raise ValueError("Skill flow context is unavailable")
        return SkillQuery(
            flow_id=context.flow_id,
            session_id=context.session_id,
            request_mode=context.request_mode,
            principal=f"{context.flow_id}\0{context.session_id}",
            available_tools=context.allowed_tools,
        )

    def _selection(self, context: ToolExecutionContext) -> SkillSelection:
        requested: tuple[str, ...] = ()
        if isinstance(context.capabilities, Mapping):
            values = context.capabilities.get("requested_skill_names", ())
            if isinstance(values, list | tuple):
                requested = tuple(item for item in values if isinstance(item, str))
        return SkillSelection(requested_names=requested, default_names=self.default_names)


def _required(arguments: Mapping[str, Any], field: str) -> str:
    value = arguments.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing '{field}'")
    return value.strip()


def _identifier(arguments: Mapping[str, Any]) -> str:
    """Resolve a skill reference with skill_dir > slug > name priority (Phase 18.3).

    All three forms feed SkillDefinition.matches, which compares case-insensitively
    against slug, name and relative_dir.
    """
    for field in ("skill_dir", "slug", "name"):
        value = arguments.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    raise ValueError("Missing skill identifier (skill_dir, slug or name)")


def _create_slug(arguments: Mapping[str, Any], content: str) -> str:
    """Derive the storage directory slug: skill_dir > slug > slugified frontmatter name.

    Explicit skill_dir/slug keep the strict lowercase-hyphen validation; a friendly
    name (including pure Chinese) is slugified with a stable fallback so the on-disk
    directory always satisfies the archive-safe slug rules.
    """
    for field in ("skill_dir", "slug"):
        value = arguments.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    name = arguments.get("name")
    if isinstance(name, str) and name.strip():
        return _slugify(name.strip())
    match = re.search(r"^name:\s*(.+)$", content, re.MULTILINE)
    if match is None:
        raise ValueError("Missing 'slug' or frontmatter name")
    return _slugify(match.group(1).strip().strip("'\""))


def _slugify(name: str) -> str:
    lowered = unicodedata.normalize("NFKC", name).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")[:64].strip("-")
    if slug:
        return slug
    # Pure non-ASCII names (e.g. Chinese) have no ASCII slug; keep a stable
    # digest-based directory name instead of rejecting the skill.
    return "skill-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]


def _safe_message(exception: Exception) -> str:
    if not isinstance(exception, ValueError):
        return "Skill operation failed"
    return str(exception) or "Invalid skill operation"
