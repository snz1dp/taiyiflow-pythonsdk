"""Skill archive safety, manager lifecycle and skill tool error branches (Phase 15.1c)."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

import pytest

from taiyiagent import (
    FileSystemSkillProvider,
    SkillDefinition,
    SkillManager,
    SkillQuery,
    SkillRegistry,
    SkillSelection,
    SkillSource,
    SkillSupplier,
    SkillSupplyPolicy,
    SkillSynchronizer,
    SkillSyncMode,
    SkillSyncStatus,
    SkillTools,
    ToolCall,
    ToolExecutionContext,
)
from taiyiagent.skills.archives import (
    create_skill_archive,
    read_declared_skill_file,
    safe_archive_path,
    validate_skill_slug,
)
from taiyiagent.skills.models import ClientSkillFile
from taiyiagent.skills.providers import BundledSkillProvider, PlatformSkillProvider


def markdown(name: str, body: str = "body", *, extra: str = "") -> str:
    return f"---\nname: {name}\ndescription: {name} description\n{extra}---\n{body}\n"


def local_skill(root: Path, name: str, *, extra: str = "") -> SkillDefinition:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(markdown(name, extra=extra), encoding="utf-8")
    from taiyiagent import SkillDocumentParser

    return SkillDocumentParser().parse(
        markdown(name, extra=extra),
        skill_file=directory / "SKILL.md",
        skill_dir=directory,
        source=SkillSource.WORKSPACE,
        relative_dir=name,
    )


def zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as package:
        for name, content in entries:
            package.writestr(name, content)
    return output.getvalue()


# ---------------------------------------------------------------------------
# archives: slug / path validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slug", ["demo", "a1-b2", "x" * 64])
def test_valid_slugs(slug: str) -> None:
    validate_skill_slug(slug)


@pytest.mark.parametrize("slug", ["", "Demo", "a_b", "-lead", "trail-", "a--b", "x" * 65, "a b"])
def test_invalid_slugs(slug: str) -> None:
    with pytest.raises(ValueError):
        validate_skill_slug(slug)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "   ",
        "a\0b.md",
        "/abs.md",
        "\\abs.md",
        "a\\b.md",
        "C:/x.md",
        "../up.md",
        "a/../b.md",
        ".hidden.md",
        "a/.hidden/b.md",
        "a/b/c/d/e/f/g/h/i.md",
        "noext",
        "binary.exe",
    ],
)
def test_unsafe_archive_paths(path: str) -> None:
    with pytest.raises(ValueError):
        safe_archive_path(path)


def test_safe_archive_path_normalizes() -> None:
    assert safe_archive_path("assets/notes.TXT") == "assets/notes.TXT"


# ---------------------------------------------------------------------------
# archives: create / inspect / read
# ---------------------------------------------------------------------------


def test_create_archive_roundtrip(tmp_path: Path) -> None:
    skill = local_skill(tmp_path, "demo", extra="files: [notes.txt]\n")
    (tmp_path / "demo" / "notes.txt").write_text("attachment", encoding="utf-8")
    archive = create_skill_archive(skill)
    from taiyiagent.skills import inspect_skill_archive

    entries = inspect_skill_archive(archive)
    assert entries["demo/SKILL.md"].startswith(b"---")
    assert entries["demo/notes.txt"] == b"attachment"


def test_create_archive_rejects_unvalidated_skill() -> None:
    with pytest.raises(ValueError):
        create_skill_archive(SkillDefinition(name="demo", body="b", source=SkillSource.PLATFORM))


def test_create_archive_rejects_symlinked_declared_file(tmp_path: Path) -> None:
    skill = local_skill(tmp_path, "demo", extra="files: [link.txt]\n")
    target = tmp_path / "outside.txt"
    target.write_text("outside", encoding="utf-8")
    (tmp_path / "demo" / "link.txt").symlink_to(target)
    with pytest.raises(ValueError):
        create_skill_archive(skill)


def test_create_archive_rejects_missing_declared_file(tmp_path: Path) -> None:
    skill = local_skill(tmp_path, "demo", extra="files: [missing.txt]\n")
    with pytest.raises(ValueError):
        create_skill_archive(skill)


def test_create_archive_rejects_too_many_entries(tmp_path: Path) -> None:
    declarations = [ClientSkillFile(f"f{i}.txt") for i in range(70)]
    skill = local_skill(tmp_path, "demo")
    object.__setattr__(skill, "files", tuple(declarations))
    with pytest.raises(ValueError, match="entries"):
        create_skill_archive(skill)


def test_inspect_rejects_empty_and_corrupt_archives() -> None:
    from taiyiagent.skills import inspect_skill_archive

    with pytest.raises(ValueError):
        inspect_skill_archive(b"")
    with pytest.raises(ValueError):
        inspect_skill_archive(b"not-a-zip")


def test_inspect_requires_exactly_one_skill_document() -> None:
    from taiyiagent.skills import inspect_skill_archive

    with pytest.raises(ValueError, match="one SKILL.md"):
        inspect_skill_archive(zip_bytes([("demo/notes.txt", b"notes")]))
    with pytest.raises(ValueError, match="one SKILL.md"):
        inspect_skill_archive(
            zip_bytes(
                [
                    ("demo/SKILL.md", markdown("demo").encode()),
                    ("other/SKILL.md", markdown("other").encode()),
                ]
            )
        )


def test_inspect_rejects_duplicate_entries() -> None:
    from taiyiagent.skills import inspect_skill_archive

    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as package, pytest.warns(UserWarning, match="Duplicate"):
        package.writestr("demo/SKILL.md", markdown("demo"))
        package.writestr("demo/SKILL.md", markdown("demo"))
    with pytest.raises(ValueError, match="Duplicate"):
        inspect_skill_archive(output.getvalue())


def test_read_declared_file_branches(tmp_path: Path) -> None:
    skill = local_skill(tmp_path, "demo", extra="files: [notes.txt]\n")
    with pytest.raises(ValueError, match="not declared"):
        read_declared_skill_file(skill, "other.txt")
    with pytest.raises(ValueError, match="unavailable"):
        read_declared_skill_file(skill, "notes.txt")
    notes = tmp_path / "demo" / "notes.txt"
    notes.write_text("ok", encoding="utf-8")
    assert read_declared_skill_file(skill, "notes.txt") == "ok"
    notes.write_bytes(b"\xff\xfe invalid utf8")
    with pytest.raises(ValueError, match="unavailable"):
        read_declared_skill_file(skill, "notes.txt")


# ---------------------------------------------------------------------------
# manager: create / upload / delete / install
# ---------------------------------------------------------------------------


async def test_manager_create_validates_scope_slug_and_name(tmp_path: Path) -> None:
    manager = SkillManager(tmp_path / "workspace", None)
    with pytest.raises(ValueError, match="scope"):
        await manager.create(SkillSource.PLATFORM, "demo", markdown("demo"))
    with pytest.raises(ValueError):
        await manager.create(SkillSource.WORKSPACE, "Bad_Slug", markdown("Bad_Slug"))
    with pytest.raises(ValueError, match="not configured"):
        await manager.create(SkillSource.USER, "demo", markdown("demo"))
    # Phase 18.3: the frontmatter name is a friendly display name and no longer
    # has to equal the directory slug.
    friendly = await manager.create(SkillSource.WORKSPACE, "demo", markdown("Other Name"))
    assert friendly.name == "Other Name"
    assert friendly.slug == "demo" or friendly.relative_dir == "demo"
    with pytest.raises(ValueError, match="already exists"):
        await manager.create(SkillSource.WORKSPACE, "demo", markdown("demo"))
    created = await manager.create(SkillSource.WORKSPACE, "demo", markdown("demo"), overwrite=True)
    assert created.skill_dir == tmp_path / "workspace" / "demo"
    with pytest.raises(ValueError, match="already exists"):
        await manager.create(SkillSource.WORKSPACE, "demo", markdown("demo"))


class _UploadClient:
    def __init__(self) -> None:
        self.uploads: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.installations: list[dict[str, Any]] = []

    async def upload_archive(self, **kwargs: Any) -> dict[str, Any]:
        self.uploads.append(kwargs)
        return {"id": "platform-id"}

    async def delete(self, skill_id: str) -> None:
        self.deleted.append(skill_id)

    async def report_installation(self, installation: dict[str, Any]) -> dict[str, Any]:
        self.installations.append(installation)
        return {}


async def test_manager_upload_and_platform_delete(tmp_path: Path) -> None:
    client = _UploadClient()
    manager = SkillManager(tmp_path / "workspace", None)
    skill = await manager.create(SkillSource.WORKSPACE, "demo", markdown("demo"))
    with pytest.raises(ValueError, match="not configured"):
        await manager.upload(skill)
    manager.client = client  # type: ignore[assignment]
    result = await manager.upload(skill)
    assert result == {"id": "platform-id"}
    assert client.uploads[0]["filename"] == "demo.zip"

    platform = SkillDefinition(
        name="remote", body="b", source=SkillSource.PLATFORM, id="platform-id"
    )
    await manager.delete(platform)
    assert client.deleted == ["platform-id"]
    with pytest.raises(ValueError, match="unavailable"):
        await manager.delete(SkillDefinition(name="x", body="b", source=SkillSource.PLATFORM))


async def test_manager_delete_local_scope_guards(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    manager = SkillManager(workspace, None)
    skill = await manager.create(SkillSource.WORKSPACE, "demo", markdown("demo"))
    readonly = SkillDefinition(name="bundled", body="b", source=SkillSource.BUNDLED)
    with pytest.raises(ValueError, match="read-only"):
        await manager.delete(readonly)
    outside = SkillDefinition(
        name="demo",
        body="b",
        source=SkillSource.WORKSPACE,
        slug="demo",
        skill_dir=tmp_path / "elsewhere",
    )
    (tmp_path / "elsewhere").mkdir()
    with pytest.raises(ValueError, match="outside"):
        await manager.delete(outside)
    await manager.delete(skill)
    assert not (workspace / "demo").exists()
    unconfigured = SkillManager(None, None)
    with pytest.raises(ValueError, match="not configured"):
        await unconfigured.delete(
            SkillDefinition(
                name="demo",
                body="b",
                source=SkillSource.WORKSPACE,
                slug="demo",
                skill_dir=workspace / "demo",
            )
        )


async def test_manager_install_archive_guards(tmp_path: Path) -> None:
    manager = SkillManager(None, tmp_path / "user")
    archive = zip_bytes([("demo/SKILL.md", markdown("demo").encode())])
    with pytest.raises(ValueError, match="not configured"):
        await manager.install_archive(None, "demo", archive)
    foreign = zip_bytes([("other/SKILL.md", markdown("other").encode())])
    with pytest.raises(ValueError, match="another skill root"):
        await manager.install_archive(tmp_path / "user", "demo", foreign)
    await manager.install_archive(tmp_path / "user", "demo", archive)
    assert (tmp_path / "user" / "demo" / "SKILL.md").is_file()
    with pytest.raises(ValueError, match="already installed"):
        await manager.install_archive(tmp_path / "user", "demo", archive)


async def test_synchronizer_confirm_flow_and_installation_report(tmp_path: Path) -> None:
    client = _UploadClient()
    skill = SkillDefinition(
        name="demo", body="b", source=SkillSource.PLATFORM, id="pid", slug="demo"
    )
    archive = zip_bytes([("demo/SKILL.md", markdown("demo").encode())])
    sync = SkillSynchronizer(
        client,  # type: ignore[arg-type]
        tmp_path / "user",
        mode=SkillSyncMode.CONFIRM,
    )
    assert await sync.install(skill, archive) == SkillSyncStatus.CONFIRMATION_REQUIRED

    async def approve(name: str) -> bool:
        assert name == "demo"
        return True

    sync.confirmation = approve
    assert await sync.install(skill, archive) == SkillSyncStatus.INSTALLED
    assert client.installations[0]["skill_package_id"] == "pid"

    sync.confirmation = lambda name: False
    other = SkillDefinition(
        name="second", body="b", source=SkillSource.PLATFORM, id="pid2", slug="second"
    )
    archive2 = zip_bytes([("second/SKILL.md", markdown("second").encode())])
    assert await sync.install(other, archive2) == SkillSyncStatus.CONFIRMATION_REQUIRED


# ---------------------------------------------------------------------------
# skill tools: error branches
# ---------------------------------------------------------------------------


def skill_tools(tmp_path: Path) -> tuple[SkillTools, ToolExecutionContext]:
    workspace = tmp_path / "workspace"
    manager = SkillManager(workspace, tmp_path / "user")
    supplier = SkillSupplier(
        SkillRegistry([FileSystemSkillProvider(workspace, SkillSource.WORKSPACE)]),
        SkillSupplyPolicy.local_only(),
    )
    tools = SkillTools(supplier, manager)
    context = ToolExecutionContext(session_id="session-1", flow_id="flow-1")
    return tools, context


async def test_skill_tools_require_flow_context(tmp_path: Path) -> None:
    tools, _ = skill_tools(tmp_path)
    context = ToolExecutionContext(session_id="session-1")
    result = await tools.list(context, ToolCall(id="1", name="skill_list"))
    assert result.success is False
    assert "flow context" in (result.error or "")


async def test_skill_tools_fetch_error_branches(tmp_path: Path) -> None:
    tools, context = skill_tools(tmp_path)
    missing = await tools.fetch(context, ToolCall(id="1", name="skill_fetch"))
    assert missing.success is False
    unknown = await tools.fetch(
        context, ToolCall(id="2", name="skill_fetch", arguments={"name": "ghost"})
    )
    assert unknown.error == "Unknown or unavailable skill"
    created = await tools.create(
        context,
        ToolCall(
            id="3", name="skill_create", arguments={"slug": "demo", "content": markdown("demo")}
        ),
    )
    assert created.success is True
    bad_file = await tools.fetch(
        context, ToolCall(id="4", name="skill_fetch", arguments={"name": "demo", "file": 42})
    )
    assert bad_file.error == "Invalid skill file"
    body = await tools.fetch(
        context, ToolCall(id="5", name="skill_fetch", arguments={"name": "demo"})
    )
    assert body.result["content"] == "body"
    assert body.result["is_summary"] is False


async def test_skill_tools_create_scope_and_upload_guards(tmp_path: Path) -> None:
    tools, context = skill_tools(tmp_path)
    bad_scope = await tools.create(
        context,
        ToolCall(
            id="1",
            name="skill_create",
            arguments={"slug": "demo", "content": markdown("demo"), "scope": "platform"},
        ),
    )
    assert bad_scope.error == "Invalid skill scope"
    upload_unknown = await tools.upload(
        context, ToolCall(id="2", name="skill_upload", arguments={"name": "ghost"})
    )
    assert upload_unknown.success is False
    await tools.create(
        context,
        ToolCall(
            id="3", name="skill_create", arguments={"slug": "demo", "content": markdown("demo")}
        ),
    )
    upload_no_client = await tools.upload(
        context, ToolCall(id="4", name="skill_upload", arguments={"name": "demo"})
    )
    assert upload_no_client.error == "Platform skill client is not configured"
    delete_unknown = await tools.delete(
        context, ToolCall(id="5", name="skill_delete", arguments={"name": "ghost"})
    )
    assert delete_unknown.error == "Unknown or unavailable skill"


async def test_skill_tools_selection_reads_requested_names(tmp_path: Path) -> None:
    tools, _ = skill_tools(tmp_path)
    context = ToolExecutionContext(
        session_id="session-1",
        flow_id="flow-1",
        capabilities={"requested_skill_names": ["demo", 42]},
    )
    result = await tools.list(context, ToolCall(id="1", name="skill_list"))
    assert result.success is True


# ---------------------------------------------------------------------------
# providers: filesystem limits, bundled resources, platform cache
# ---------------------------------------------------------------------------


async def test_filesystem_provider_limits_and_diagnostics(tmp_path: Path) -> None:
    from taiyiagent.skills.models import SkillLimits

    root = tmp_path / "skills"
    for i in range(3):
        directory = root / f"skill-{i}"
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(markdown(f"skill-{i}"), encoding="utf-8")
    invalid = root / "broken"
    invalid.mkdir()
    (invalid / "SKILL.md").write_text("no frontmatter", encoding="utf-8")
    provider = FileSystemSkillProvider(root, SkillSource.WORKSPACE, SkillLimits(max_skills=2))
    discovered = await provider.discover(SkillQuery("f", "s"))
    assert len(discovered.skills) == 2
    assert any("invalid skill" in item for item in discovered.diagnostics)

    tiny = FileSystemSkillProvider(root, SkillSource.WORKSPACE, SkillLimits(max_entries=2))
    limited = await tiny.discover(SkillQuery("f", "s"))
    assert any("entry limit" in item for item in limited.diagnostics)

    symlink_root = tmp_path / "linked"
    symlink_root.symlink_to(root)
    linked = FileSystemSkillProvider(symlink_root, SkillSource.WORKSPACE)
    assert (await linked.discover(SkillQuery("f", "s"))).skills == ()

    with pytest.raises(ValueError):
        FileSystemSkillProvider(root, SkillSource.PLATFORM)


async def test_bundled_provider_reads_packaged_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "fakebundle"
    root = package / "skills"
    for name in ("alpha", "beta"):
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(markdown(name), encoding="utf-8")
    invalid = root / "broken"
    invalid.mkdir()
    (invalid / "SKILL.md").write_text("no frontmatter", encoding="utf-8")
    (root / "empty").mkdir()
    monkeypatch.syspath_prepend(str(tmp_path))
    provider = BundledSkillProvider("fakebundle", ("skills",))
    discovered = await provider.discover(SkillQuery("f", "s"))
    assert [item.name for item in discovered.skills] == ["alpha", "beta"]
    assert any("invalid skill broken" in item for item in discovered.diagnostics)
    for skill in discovered.skills:
        loaded = await provider.load(skill, SkillQuery("f", "s"))
        assert loaded is skill


class _CacheClient:
    def __init__(self) -> None:
        self.calls = 0
        self.fail = False

    async def list(self, *, context: dict[str, object]) -> Any:
        return {
            "data": [
                {"id": "p1", "name": "demo", "display_name": "Demo", "risk_level": "elevated"},
                {"id": "p2", "name": "plain"},
                {"name": "no-id"},
                "not-an-object",
            ]
        }

    async def get_content(self, skill_id: str, *, context: dict[str, object]) -> Any:
        self.calls += 1
        if self.fail:
            raise RuntimeError("platform down")
        return {"data": {"content": markdown("Demo", "platform body")}}


async def test_platform_provider_discovery_shapes_and_cache_eviction() -> None:
    client = _CacheClient()
    provider = PlatformSkillProvider(
        client,  # type: ignore[arg-type]
        ttl_seconds=0.0,
        cache_size=1,
    )
    discovered = await provider.discover(SkillQuery("f", "s"))
    assert [item.slug for item in discovered.skills] == ["demo", "plain"]
    assert discovered.skills[0].elevated_risk is True
    query = SkillQuery("f", "s", available_tools=frozenset({"b", "a"}))
    first = await provider.load(discovered.skills[1], query)
    assert first.body == "platform body\n"
    assert client.calls == 1
    # ttl=0 forces refetch
    await provider.load(discovered.skills[1], query)
    assert client.calls == 2
    # non-platform skills pass through untouched
    local = SkillDefinition(name="local", body="b", source=SkillSource.WORKSPACE)
    assert await provider.load(local, query) is local


async def test_platform_provider_empty_content_raises() -> None:
    class EmptyClient(_CacheClient):
        async def get_content(self, skill_id: str, *, context: dict[str, object]) -> Any:
            return {"content": "  "}

    provider = PlatformSkillProvider(EmptyClient())  # type: ignore[arg-type]
    skill = SkillDefinition(name="demo", body="", source=SkillSource.PLATFORM, id="p1")
    with pytest.raises(ValueError, match="empty"):
        await provider.load(skill, SkillQuery("f", "s"))


async def test_registry_platform_failure_policy(tmp_path: Path) -> None:
    class BrokenPlatform:
        source = SkillSource.PLATFORM

        async def discover(self, query: SkillQuery) -> Any:
            raise RuntimeError("down")

        async def load(self, skill: SkillDefinition, query: SkillQuery) -> SkillDefinition:
            return skill

    registry = SkillRegistry([BrokenPlatform()])  # type: ignore[list-item]
    tolerant = await registry.discover(
        SkillQuery("f", "s"), include_platform=True, tolerate_platform_failure=True
    )
    assert any("discovery unavailable" in item for item in tolerant.diagnostics)
    with pytest.raises(RuntimeError, match="platform skills"):
        await registry.discover(
            SkillQuery("f", "s"), include_platform=True, tolerate_platform_failure=False
        )
    skipped = await registry.discover(
        SkillQuery("f", "s"), include_platform=False, tolerate_platform_failure=False
    )
    assert skipped.skills == ()


async def test_supplier_fetch_and_find_branches(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    directory = root / "demo"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(markdown("demo"), encoding="utf-8")
    supplier = SkillSupplier(
        SkillRegistry([FileSystemSkillProvider(root, SkillSource.WORKSPACE)]),
        SkillSupplyPolicy.local_only(),
    )
    query = SkillQuery("f", "s")
    selection = SkillSelection()
    assert await supplier.find(query, selection, "ghost") is None
    assert await supplier.fetch(query, selection, "ghost") is None
    found = await supplier.find(query, selection, "demo")
    assert found is not None and found.slug == "demo"
    fetched = await supplier.fetch(query, selection, "demo")
    assert fetched is not None and fetched.body == "body\n"
    disabled = SkillSelection(local_supply_enabled=False)
    assert await supplier.find(query, disabled, "demo") is None
    assert await supplier.fetch(query, disabled, "demo") is None
    assert await supplier.visible_skills(query, disabled) == ()
    snapshot = await supplier.supply(query, disabled)
    assert snapshot.packages == ()
