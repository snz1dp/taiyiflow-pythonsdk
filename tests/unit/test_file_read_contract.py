"""Phase 18.1: read_file line window, encoding detection and binary handling."""

from __future__ import annotations

import codecs
from pathlib import Path

import pytest

from taiyiagent import ToolCall
from taiyiagent.plugins import FilePlugin


def call(call_id: str, **arguments: object) -> ToolCall:
    return ToolCall(id=call_id, name="read_file", arguments=arguments)


@pytest.mark.asyncio
async def test_read_line_window_and_metadata(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\ntwo\nthree\nfour\n", encoding="utf-8")
    plugin = FilePlugin(tmp_path)
    result = await plugin.read_file(call("1", path="a.txt", start_line=2, end_line=3))
    assert result.success
    assert result.result["content"] == "two\nthree"
    assert result.result["total_lines"] == 4
    assert result.result["total_bytes"] == len(b"one\ntwo\nthree\nfour\n")
    assert result.result["encoding"] == "utf-8"
    assert result.result["binary"] is False
    assert result.result["start_line"] == 2
    assert result.result["end_line"] == 3


@pytest.mark.asyncio
async def test_read_line_window_boundaries(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    plugin = FilePlugin(tmp_path)
    beyond = await plugin.read_file(call("1", path="a.txt", start_line=10))
    assert beyond.success
    assert beyond.result["content"] == ""
    clipped = await plugin.read_file(call("2", path="a.txt", start_line=2, end_line=99))
    assert clipped.result["content"] == "two"
    assert clipped.result["end_line"] == 2
    invalid = await plugin.read_file(call("3", path="a.txt", start_line=3, end_line=1))
    assert not invalid.success
    zero = await plugin.read_file(call("4", path="a.txt", start_line=0))
    assert not zero.success
    boolean = await plugin.read_file(call("5", path="a.txt", start_line=True))
    assert not boolean.success


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["gbk", "gb18030", "utf-16", "utf-8-sig"])
async def test_read_encoding_matrix(tmp_path: Path, encoding: str) -> None:
    text = "中文内容\n第二行\n"
    (tmp_path / "cn.txt").write_bytes(text.encode(encoding))
    plugin = FilePlugin(tmp_path)
    result = await plugin.read_file(call("1", path="cn.txt"))
    assert result.success
    assert result.result["content"] == "中文内容\n第二行"
    assert result.result["binary"] is False
    line = await plugin.read_file(call("2", path="cn.txt", start_line=2, end_line=2))
    assert line.result["content"] == "第二行"


@pytest.mark.asyncio
async def test_read_big5_encoding(tmp_path: Path) -> None:
    # Big5 lacks some simplified characters; use a traditional-Chinese sample.
    text = "測試內容\n第二行\n"
    (tmp_path / "tw.txt").write_bytes(text.encode("big5"))
    plugin = FilePlugin(tmp_path)
    result = await plugin.read_file(call("1", path="tw.txt"))
    assert result.success
    assert result.result["content"] == "測試內容\n第二行"
    assert result.result["encoding"] == "big5"


@pytest.mark.asyncio
async def test_read_utf16_with_nul_bytes_is_not_binary(tmp_path: Path) -> None:
    (tmp_path / "u16.txt").write_bytes(codecs.BOM_UTF16_LE + "hi\n".encode("utf-16-le"))
    plugin = FilePlugin(tmp_path)
    result = await plugin.read_file(call("1", path="u16.txt"))
    assert result.success
    assert result.result["binary"] is False
    assert result.result["content"] == "hi"
    assert result.result["encoding"] == "utf-16"


@pytest.mark.asyncio
async def test_read_binary_file_returns_marker(tmp_path: Path) -> None:
    (tmp_path / "blob.bin").write_bytes(b"\x89PNG\x00\x01\x02\x03")
    plugin = FilePlugin(tmp_path)
    result = await plugin.read_file(call("1", path="blob.bin"))
    assert result.success
    assert result.result["binary"] is True
    assert result.result["content"] == ""
    assert result.result["total_bytes"] == 8


@pytest.mark.asyncio
async def test_read_max_bytes_truncates_without_splitting_characters(tmp_path: Path) -> None:
    (tmp_path / "cn.txt").write_text("中文中文中文", encoding="utf-8")
    plugin = FilePlugin(tmp_path)
    # 4 bytes lands inside the second character; truncation must drop the partial one.
    result = await plugin.read_file(call("1", path="cn.txt", max_bytes=4))
    assert result.success
    assert result.result["content"] == "中"
    assert result.result["truncated"] is True
    assert result.result["total_bytes"] == 18
    full = await plugin.read_file(call("2", path="cn.txt"))
    assert full.result["content"] == "中文中文中文"
    assert "truncated" not in full.result


@pytest.mark.asyncio
async def test_read_max_bytes_cannot_raise_configured_limit(tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_text("x" * 2000, encoding="utf-8")
    plugin = FilePlugin(tmp_path, max_file_bytes=1000)
    denied = await plugin.read_file(call("1", path="big.txt", max_bytes=100_000))
    assert not denied.success


@pytest.mark.asyncio
async def test_read_gbk_sandbox_and_symlink_regression(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes("秘密".encode("gbk"))
    plugin = FilePlugin(workspace)
    escaped = await plugin.read_file(call("1", path="../outside.txt"))
    assert not escaped.success
    link = workspace / "link.txt"
    link.symlink_to(outside)
    linked = await plugin.read_file(call("2", path="link.txt"))
    assert not linked.success
