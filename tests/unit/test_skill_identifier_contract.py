"""Phase 18.3: skill_dir > slug > name identifier priority, overwrite control,
friendly-name slug derivation and upload display metadata."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from taiyiagent import (
    FileSystemSkillProvider,
    SkillManager,
    SkillRegistry,
    SkillSource,
    SkillSupplier,
    SkillSupplyPolicy,
    SkillTools,
    ToolCall,
    ToolExecutionContext,
)


def markdown(name: str, body: str = "skill body") -> str:
    return f"---\nname: {name}\ndescription: {name} description\n---\n{body}\n"


def write_skill(root: Path, directory: str, name: str, body: str = "skill body") -> None:
    target = root / directory
    target.mkdir(parents=True)
    (target / "SKILL.md").write_text(markdown(name, body), encoding="utf-8")


def make_tools(tmp_path: Path) -> tuple[SkillTools, Path]:
    workspace = tmp_path / "workspace"
    manager = SkillManager(workspace, tmp_path / "user")
    supplier = SkillSupplier(
        SkillRegistry([FileSystemSkillProvider(workspace, SkillSource.WORKSPACE)]),
        SkillSupplyPolicy.local_only(),
    )
    return SkillTools(supplier, manager), workspace


def context() -> ToolExecutionContext:
    return ToolExecutionContext(session_id="session-1", flow_id="flow-1")


def call(call_id: str, tool: str, **arguments: object) -> ToolCall:
    return ToolCall(id=call_id, name=tool, arguments=arguments)


@pytest.mark.asyncio
async def test_identifier_priority_skill_dir_over_slug_over_name(tmp_path: Path) -> None:
    tools, workspace = make_tools(tmp_path)
    write_skill(workspace, "alpha-dir", "Alpha Skill", "alpha body")
    write_skill(workspace, "beta-dir", "Beta Skill", "beta body")

    # skill_dir wins even when slug/name point at another skill.
    by_dir = await tools.fetch(
        context(),
        call("1", "skill_fetch", skill_dir="alpha-dir", slug="beta-dir", name="Beta Skill"),
    )
    assert by_dir.success
    assert by_dir.result["content"] == "alpha body\n"

    # slug wins over name; case-insensitive.
    by_slug = await tools.fetch(
        context(), call("2", "skill_fetch", slug="BETA-DIR", name="Alpha Skill")
    )
    assert by_slug.success
    assert by_slug.result["content"] == "beta body\n"

    # name-only still works (legacy usage).
    by_name = await tools.fetch(context(), call("3", "skill_fetch", name="Alpha Skill"))
    assert by_name.success

    missing = await tools.fetch(context(), call("4", "skill_fetch"))
    assert not missing.success


@pytest.mark.asyncio
async def test_delete_and_upload_accept_three_identifiers(tmp_path: Path) -> None:
    tools, workspace = make_tools(tmp_path)
    write_skill(workspace, "gamma-dir", "Gamma Skill")
    deleted = await tools.delete(context(), call("1", "skill_delete", skill_dir="gamma-dir"))
    assert deleted.success
    assert not (workspace / "gamma-dir").exists()

    write_skill(workspace, "delta-dir", "Delta Skill")
    deleted_slug = await tools.delete(context(), call("2", "skill_delete", slug="DELTA-DIR"))
    assert deleted_slug.success


@pytest.mark.asyncio
async def test_create_friendly_name_derives_slug(tmp_path: Path) -> None:
    tools, workspace = make_tools(tmp_path)
    created = await tools.create(
        context(),
        call("1", "skill_create", name="AI Deploy Helper", content=markdown("AI Deploy Helper")),
    )
    assert created.success
    assert created.result["name"] == "ai-deploy-helper"
    assert created.result["display_name"] == "AI Deploy Helper"
    assert (workspace / "ai-deploy-helper" / "SKILL.md").is_file()

    # skill_dir overrides the derived slug.
    custom = await tools.create(
        context(),
        call(
            "2",
            "skill_create",
            name="AI Deploy Helper",
            skill_dir="custom-dir",
            content=markdown("AI Deploy Helper"),
        ),
    )
    assert custom.success
    assert custom.result["name"] == "custom-dir"
    assert (workspace / "custom-dir").is_dir()


@pytest.mark.asyncio
async def test_create_pure_chinese_name_gets_stable_fallback(tmp_path: Path) -> None:
    tools, workspace = make_tools(tmp_path)
    first = await tools.create(
        context(), call("1", "skill_create", name="代码审查助手", content=markdown("代码审查助手"))
    )
    assert first.success
    slug = first.result["name"]
    assert slug.startswith("skill-")
    assert (workspace / slug).is_dir()
    # Same name derives the same directory; second create without overwrite fails.
    again = await tools.create(
        context(), call("2", "skill_create", name="代码审查助手", content=markdown("代码审查助手"))
    )
    assert not again.success
    assert "already exists" in (again.error or "")


@pytest.mark.asyncio
async def test_create_overwrite_control(tmp_path: Path) -> None:
    tools, workspace = make_tools(tmp_path)
    arguments = {"slug": "demo", "content": markdown("demo", "original")}
    assert (await tools.create(context(), call("1", "skill_create", **arguments))).success
    denied = await tools.create(
        context(),
        call("2", "skill_create", slug="demo", content=markdown("demo", "updated")),
    )
    assert not denied.success
    replaced = await tools.create(
        context(),
        call(
            "3",
            "skill_create",
            slug="demo",
            content=markdown("demo", "updated"),
            overwrite=True,
        ),
    )
    assert replaced.success
    assert replaced.result["overwritten"] is True
    assert "updated" in (workspace / "demo" / "SKILL.md").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_create_legacy_slug_usage_still_works(tmp_path: Path) -> None:
    tools, workspace = make_tools(tmp_path)
    created = await tools.create(
        context(), call("1", "skill_create", slug="legacy", content=markdown("legacy"))
    )
    assert created.success
    assert (workspace / "legacy").is_dir()
    fetched = await tools.fetch(context(), call("2", "skill_fetch", name="legacy"))
    assert fetched.success


class _RecordingUploadClient:
    def __init__(self) -> None:
        self.uploads: list[dict[str, Any]] = []

    async def upload_archive(self, **kwargs: Any) -> dict[str, Any]:
        self.uploads.append(kwargs)
        return {"id": "platform-id"}


@pytest.mark.asyncio
async def test_upload_display_name_summary_version_passthrough(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    client = _RecordingUploadClient()
    manager = SkillManager(workspace, None, client)  # type: ignore[arg-type]
    supplier = SkillSupplier(
        SkillRegistry([FileSystemSkillProvider(workspace, SkillSource.WORKSPACE)]),
        SkillSupplyPolicy.local_only(),
    )
    tools = SkillTools(supplier, manager)
    write_skill(workspace, "upload-demo", "Upload Demo")
    uploaded = await tools.upload(
        context(),
        call(
            "1",
            "skill_upload",
            skill_dir="upload-demo",
            display_name="展示名称",
            summary="上传摘要",
            version="2.1.0",
        ),
    )
    assert uploaded.success
    assert uploaded.result["id"] == "platform-id"
    recorded = client.uploads[0]
    assert recorded["name"] == "upload-demo"
    assert recorded["display_name"] == "展示名称"
    assert recorded["summary"] == "上传摘要"
    assert recorded["version"] == "2.1.0"


@pytest.mark.asyncio
async def test_upload_rejects_readonly_and_invalid_metadata(tmp_path: Path) -> None:
    tools, workspace = make_tools(tmp_path)
    write_skill(workspace, "meta-demo", "Meta Demo")
    invalid = await tools.upload(
        context(), call("1", "skill_upload", name="meta-demo", display_name="  ")
    )
    assert not invalid.success
    missing = await tools.upload(context(), call("2", "skill_upload", name="nope"))
    assert not missing.success
