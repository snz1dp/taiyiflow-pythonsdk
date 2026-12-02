"""Phase 18.4: write_file mode semantics and file_edit conflict diagnostics
(prefetched_read + retry_hint.recommended_args + nearest excerpt)."""

from __future__ import annotations

from pathlib import Path

import pytest

from taiyiagent import ToolCall
from taiyiagent.plugins import FilePlugin


def call(call_id: str, name: str, **arguments: object) -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments)


@pytest.mark.asyncio
async def test_write_mode_create_rejects_existing(tmp_path: Path) -> None:
    plugin = FilePlugin(tmp_path)
    created = await plugin.write_file(
        call("1", "write_file", path="a.txt", content="first", mode="create")
    )
    assert created.success
    assert created.result["mode"] == "create"
    denied = await plugin.write_file(
        call("2", "write_file", path="a.txt", content="second", mode="create")
    )
    assert not denied.success
    assert (tmp_path / "a.txt").read_text() == "first"


@pytest.mark.asyncio
async def test_write_mode_append_and_default_overwrite(tmp_path: Path) -> None:
    plugin = FilePlugin(tmp_path)
    await plugin.write_file(call("1", "write_file", path="a.txt", content="one\n"))
    appended = await plugin.write_file(
        call("2", "write_file", path="a.txt", content="two\n", mode="append")
    )
    assert appended.success
    assert (tmp_path / "a.txt").read_text() == "one\ntwo\n"
    # append to a missing file creates it.
    fresh = await plugin.write_file(
        call("3", "write_file", path="b.txt", content="new", mode="append")
    )
    assert fresh.success
    assert (tmp_path / "b.txt").read_text() == "new"
    # Default (no mode) keeps the legacy overwrite behaviour.
    replaced = await plugin.write_file(call("4", "write_file", path="a.txt", content="only"))
    assert replaced.success
    assert (tmp_path / "a.txt").read_text() == "only"
    invalid = await plugin.write_file(
        call("5", "write_file", path="a.txt", content="x", mode="upsert")
    )
    assert not invalid.success


@pytest.mark.asyncio
async def test_write_append_respects_size_limit(tmp_path: Path) -> None:
    plugin = FilePlugin(tmp_path, max_file_bytes=10)
    await plugin.write_file(call("1", "write_file", path="a.txt", content="12345"))
    over = await plugin.write_file(
        call("2", "write_file", path="a.txt", content="67890x", mode="append")
    )
    assert not over.success
    assert (tmp_path / "a.txt").read_text() == "12345"


@pytest.mark.asyncio
async def test_edit_conflict_stale_content_carries_prefetch_and_retry(tmp_path: Path) -> None:
    plugin = FilePlugin(tmp_path)
    await plugin.write_file(call("1", "write_file", path="a.txt", content="alpha\nbeta\ngamma\n"))
    conflict = await plugin.edit_file(
        call(
            "2",
            "file_edit",
            path="a.txt",
            old_string="beta",
            new_string="BETA",
            expected_sha256_before="0" * 64,
        )
    )
    assert not conflict.success
    assert conflict.result["reason"] == "STALE_CONTENT"
    prefetch = conflict.result["prefetched_read"]
    assert prefetch["content"] == "alpha\nbeta\ngamma\n"
    assert prefetch["total_lines"] == 3
    assert prefetch["sha256"] == conflict.result["sha256_before"]
    retry = conflict.result["retry_hint"]
    recommended = retry["recommended_args"]
    assert recommended["expected_sha256_before"] == conflict.result["sha256_before"]
    assert recommended["old_string"] == "beta"
    assert recommended["new_string"] == "BETA"
    # The recommended args must directly drive a successful retry.
    retried = await plugin.edit_file(
        call("3", "file_edit", **recommended),
    )
    assert retried.success
    assert (tmp_path / "a.txt").read_text() == "alpha\nBETA\ngamma\n"


@pytest.mark.asyncio
async def test_edit_conflict_not_found_includes_nearest_excerpt(tmp_path: Path) -> None:
    plugin = FilePlugin(tmp_path)
    await plugin.write_file(
        call("1", "write_file", path="a.txt", content="one\ntwo\nthree\nfour\nfive\nsix\n")
    )
    conflict = await plugin.edit_file(
        call("2", "file_edit", path="a.txt", old_string="three-ish", new_string="x")
    )
    assert not conflict.success
    assert conflict.result["reason"] == "MATCH_NOT_FOUND"
    excerpt = conflict.result["nearest_excerpt"]
    assert excerpt["start_line"] <= 3 <= excerpt["end_line"]
    contents = {item["line"]: item["content"] for item in excerpt["lines"]}
    assert contents[3] == "three"
    assert conflict.result["prefetched_read"]["total_lines"] == 6


@pytest.mark.asyncio
async def test_edit_conflict_ambiguous_recommends_replace_all(tmp_path: Path) -> None:
    plugin = FilePlugin(tmp_path)
    await plugin.write_file(call("1", "write_file", path="a.txt", content="same same"))
    conflict = await plugin.edit_file(
        call("2", "file_edit", path="a.txt", old_string="same", new_string="new")
    )
    assert not conflict.success
    assert conflict.result["reason"] == "AMBIGUOUS_MATCH"
    recommended = conflict.result["retry_hint"]["recommended_args"]
    assert recommended["replace_all"] is True
    retried = await plugin.edit_file(call("3", "file_edit", **recommended))
    assert retried.success
    assert (tmp_path / "a.txt").read_text() == "new new"


@pytest.mark.asyncio
async def test_edit_conflict_crlf_prefetch_roundtrip(tmp_path: Path) -> None:
    plugin = FilePlugin(tmp_path)
    (tmp_path / "crlf.txt").write_bytes(b"line one\r\nline two\r\n")
    conflict = await plugin.edit_file(
        call(
            "1",
            "file_edit",
            path="crlf.txt",
            old_string="missing",
            new_string="x",
        )
    )
    assert not conflict.success
    assert conflict.result["prefetched_read"]["content"] == "line one\r\nline two\r\n"
    # CRLF adaptation still applies on a valid edit.
    edited = await plugin.edit_file(
        call(
            "2",
            "file_edit",
            path="crlf.txt",
            old_string="line one\nline two",
            new_string="LINE ONE\nLINE TWO",
        )
    )
    assert edited.success
    assert edited.result["normalized_old_string_match"] is True
    assert (tmp_path / "crlf.txt").read_bytes() == b"LINE ONE\r\nLINE TWO\r\n"
