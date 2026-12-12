from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from taiyiagent.models import ToolCall
from taiyiagent.plugins.search import SearchPlugin, _glob_to_regex


def call(arguments: dict[str, Any]) -> ToolCall:
    return ToolCall(id="call-1", name="search_files", arguments=arguments)


async def run(plugin: SearchPlugin, arguments: dict[str, Any]) -> Any:
    return await plugin.search_files(call(arguments))


def make_tree(root: Path) -> None:
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("Alpha\nbeta\nALPHA again\n", encoding="utf-8")
    (root / "src" / "util.js").write_text("alpha js\n", encoding="utf-8")
    (root / "readme.md").write_text("alpha root\n", encoding="utf-8")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "dep.py").write_text("alpha hidden\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("alpha git\n", encoding="utf-8")
    (root / ".hidden.txt").write_text("alpha dotfile\n", encoding="utf-8")
    (root / ".snz1dp").mkdir()
    (root / ".snz1dp" / "shot.png").write_text("alpha shot\n", encoding="utf-8")


async def test_literal_search_defaults_and_content_shape(tmp_path: Path) -> None:
    make_tree(tmp_path)
    plugin = SearchPlugin(tmp_path)
    result = await run(plugin, {"pattern": "Alpha"})
    assert result.success
    data = result.result
    assert data["root"] == "."
    assert data["engine"] == "python"
    assert data["output_mode"] == "content"
    assert data["total_matches"] == 1
    assert data["count"] == 1
    assert data["offset"] == 0
    assert data["has_more"] is False
    assert data["matches"] == [
        {"path": "src/app.py", "relative_path": "src/app.py", "line": 1, "text": "Alpha"}
    ]


async def test_case_insensitive_and_regexp_modes(tmp_path: Path) -> None:
    make_tree(tmp_path)
    plugin = SearchPlugin(tmp_path)
    insensitive = await run(plugin, {"pattern": "alpha", "caseSensitive": False})
    assert insensitive.result["total_matches"] == 4
    regexp = await run(plugin, {"pattern": r"ALPHA|beta", "isRegexp": True})
    assert regexp.result["total_matches"] == 2
    literal = await run(plugin, {"pattern": "a.b"})
    assert literal.result["total_matches"] == 0
    (tmp_path / "dots.txt").write_text("a.b\naxb\n", encoding="utf-8")
    literal = await run(plugin, {"pattern": "a.b"})
    assert literal.result["total_matches"] == 1
    regexp = await run(plugin, {"pattern": "a.b", "isRegexp": True})
    assert regexp.result["total_matches"] == 2


async def test_output_modes_and_subdirectory_root(tmp_path: Path) -> None:
    make_tree(tmp_path)
    plugin = SearchPlugin(tmp_path)
    files = await run(
        plugin, {"pattern": "alpha", "caseSensitive": False, "outputMode": "files_with_matches"}
    )
    assert files.result["files"] == [
        {"relative_path": "readme.md", "count": 1},
        {"relative_path": "src/app.py", "count": 2},
        {"relative_path": "src/util.js", "count": 1},
    ]
    assert files.result["count"] == 3
    assert files.result["total_matches"] == 4
    count = await run(plugin, {"pattern": "alpha", "caseSensitive": False, "outputMode": "count"})
    assert count.result["matches"] == []
    assert count.result["count"] == 4
    unknown = await run(plugin, {"pattern": "alpha", "outputMode": "bogus"})
    assert unknown.result["output_mode"] == "content"

    scoped = await run(plugin, {"pattern": "alpha", "caseSensitive": False, "path": "src"})
    assert scoped.result["root"] == "src"
    assert scoped.result["total_matches"] == 3
    assert scoped.result["matches"][0]["path"] == "src/app.py"
    assert scoped.result["matches"][0]["relative_path"] == "app.py"

    single = await run(plugin, {"pattern": "Alpha", "path": "src/app.py"})
    assert single.result["total_matches"] == 1
    assert single.result["matches"][0]["relative_path"] == "app.py"


async def test_offset_window_and_max_results_cap(tmp_path: Path) -> None:
    (tmp_path / "many.txt").write_text("hit\n" * 250, encoding="utf-8")
    plugin = SearchPlugin(tmp_path)
    window = await run(plugin, {"pattern": "hit", "maxResults": 10, "offset": 5})
    assert window.result["count"] == 10
    assert window.result["offset"] == 5
    assert window.result["has_more"] is True
    assert window.result["total_matches"] == 15
    assert [item["line"] for item in window.result["matches"]] == list(range(6, 16))

    capped = await run(plugin, {"pattern": "hit", "maxResults": 500})
    assert capped.result["count"] == 200
    assert capped.result["has_more"] is True
    assert capped.result["total_matches"] == 200

    reset = await run(plugin, {"pattern": "hit", "maxResults": 0})
    assert reset.result["count"] == 200
    exact = await run(plugin, {"pattern": "hit", "maxResults": 250})
    assert exact.result["count"] == 200

    (tmp_path / "few.txt").write_text("hit\n" * 3, encoding="utf-8")
    small = await run(plugin, {"pattern": "hit", "path": "few.txt", "maxResults": 3})
    assert small.result["has_more"] is True
    assert small.result["total_matches"] == 3


async def test_files_mode_window_stops_at_max_results(tmp_path: Path) -> None:
    for index in range(5):
        (tmp_path / f"f{index}.txt").write_text("hit\nhit\n", encoding="utf-8")
    plugin = SearchPlugin(tmp_path)
    result = await run(
        plugin, {"pattern": "hit", "outputMode": "files_with_matches", "maxResults": 2}
    )
    assert result.result["count"] == 2
    assert result.result["total_matches"] == 4
    assert [item["relative_path"] for item in result.result["files"]] == ["f0.txt", "f1.txt"]
    full = await run(plugin, {"pattern": "hit", "outputMode": "count"})
    assert full.result["count"] == 10


async def test_skip_dirs_hidden_binary_and_nul_probes(tmp_path: Path) -> None:
    make_tree(tmp_path)
    (tmp_path / "image.png").write_text("alpha png\n", encoding="utf-8")
    (tmp_path / "nul.txt").write_bytes(b"alpha\x00binary\n")
    (tmp_path / "late-nul.txt").write_bytes(b"alpha line\n" + b"x" * 600 + b"\x00")
    (tmp_path / "invalid.txt").write_bytes(b"\xff\xfealpha\n")
    plugin = SearchPlugin(tmp_path)
    result = await run(plugin, {"pattern": "alpha", "caseSensitive": False})
    paths = {item["path"] for item in result.result["matches"]}
    assert paths == {"readme.md", "src/app.py", "src/util.js", "late-nul.txt"}

    hidden = await run(plugin, {"pattern": "alpha", "caseSensitive": False, "includeHidden": True})
    paths = {item["path"] for item in hidden.result["matches"]}
    assert ".hidden.txt" in paths
    assert "node_modules/dep.py" not in paths
    assert ".git/config" not in paths
    assert ".snz1dp/shot.png" not in paths
    assert "image.png" not in paths
    assert "nul.txt" not in paths


async def test_symlinks_are_not_followed_and_sandbox_is_enforced(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("alpha secret\n", encoding="utf-8")
    (workspace / "real.txt").write_text("alpha real\n", encoding="utf-8")
    (workspace / "link.txt").symlink_to(outside / "secret.txt")
    (workspace / "linkdir").symlink_to(outside, target_is_directory=True)
    plugin = SearchPlugin(workspace)
    result = await run(plugin, {"pattern": "alpha"})
    assert {item["path"] for item in result.result["matches"]} == {"real.txt"}
    escape = await run(plugin, {"pattern": "alpha", "path": "../outside"})
    assert not escape.success
    assert "Path escapes sandbox" in escape.error
    missing = await run(plugin, {})
    assert not missing.success
    assert "Missing 'pattern' argument" in missing.error
    assert missing.error.startswith("Search files failed:")


async def test_glob_include_exclude_filters(tmp_path: Path) -> None:
    make_tree(tmp_path)
    plugin = SearchPlugin(tmp_path)
    py = await run(plugin, {"pattern": "alpha", "caseSensitive": False, "glob": "**/*.py"})
    assert {item["path"] for item in py.result["matches"]} == {"src/app.py"}
    root_level = await run(plugin, {"pattern": "alpha", "glob": "*.md"})
    assert {item["path"] for item in root_level.result["matches"]} == {"readme.md"}
    braces = await run(plugin, {"pattern": "alpha", "caseSensitive": False, "glob": "**/*.{js,md}"})
    assert {item["path"] for item in braces.result["matches"]} == {"readme.md", "src/util.js"}
    included = await run(
        plugin,
        {
            "pattern": "alpha",
            "caseSensitive": False,
            "includePatterns": ["src/**"],
            "excludePatterns": ["**/*.js"],
        },
    )
    assert {item["path"] for item in included.result["matches"]} == {"src/app.py"}


async def test_include_excluded_dirs_is_opt_in(tmp_path: Path) -> None:
    make_tree(tmp_path)
    plugin = SearchPlugin(tmp_path)
    skipped = await run(plugin, {"pattern": "alpha", "caseSensitive": False})
    assert {item["path"] for item in skipped.result["matches"]} == {
        "readme.md",
        "src/app.py",
        "src/util.js",
    }

    included = await run(
        plugin, {"pattern": "alpha", "caseSensitive": False, "includeExcludedDirs": True}
    )
    paths = {item["path"] for item in included.result["matches"]}
    assert paths == {
        "readme.md",
        "src/app.py",
        "src/util.js",
        "node_modules/dep.py",
    }
    # Binary files stay skipped; hidden entries stay under includeHidden.
    (tmp_path / "image.png").write_text("alpha png\n", encoding="utf-8")
    with_binary = await run(
        plugin, {"pattern": "alpha", "caseSensitive": False, "includeExcludedDirs": True}
    )
    paths = {item["path"] for item in with_binary.result["matches"]}
    assert "image.png" not in paths
    assert ".git/config" not in paths


async def test_slashless_patterns_match_file_names_and_ancestor_dirs(tmp_path: Path) -> None:
    (tmp_path / "node_modules" / "dep").mkdir(parents=True)
    (tmp_path / "node_modules" / "dep" / "dep.js").write_text("needle\n", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "deep.js").write_text("needle\n", encoding="utf-8")
    (tmp_path / "root.java").write_text("needle\n", encoding="utf-8")
    plugin = SearchPlugin(tmp_path)

    by_file_name = await run(plugin, {"pattern": "needle", "includePatterns": ["*.js"]})
    assert {item["path"] for item in by_file_name.result["matches"]} == {"src/deep.js"}

    by_ancestor = await run(
        plugin,
        {"pattern": "needle", "excludePatterns": ["src"], "includeExcludedDirs": True},
    )
    assert {item["path"] for item in by_ancestor.result["matches"]} == {
        "node_modules/dep/dep.js",
        "root.java",
    }

    with_slash = await run(
        plugin,
        {
            "pattern": "needle",
            "excludePatterns": ["node_modules/dep"],
            "includeExcludedDirs": True,
        },
    )
    assert {item["path"] for item in with_slash.result["matches"]} == {
        "src/deep.js",
        "root.java",
    }


def test_glob_translation_rules() -> None:
    def matches(pattern: str, path: str) -> bool:
        return re.compile("^" + _glob_to_regex(pattern) + "$").match(path) is not None

    assert matches("**/*.py", "app.py")
    assert matches("**/*.py", "a/b/app.py")
    assert matches("src/**", "src/a/b.py")
    assert matches("src/**/test?.py", "src/test1.py")
    assert matches("src/**/test?.py", "src/unit/test2.py")
    assert not matches("src/**/test?.py", "src/test12.py")
    assert matches("{a,{b,c}}.txt", "b.txt")
    assert matches("{a,{b,c}}.txt", "c.txt")
    assert not matches("{a,{b,c}}.txt", "d.txt")
    assert matches("[!a]*.txt", "b.txt")
    assert not matches("[!a]*.txt", "a.txt")
    assert matches("[]a].txt", "].txt")
    assert matches("file+.txt", "file+.txt")
    assert not matches("file+.txt", "fileee.txt")
    assert matches("a(b).txt", "a(b).txt")
    assert matches("cost$.txt", "cost$.txt")
    assert matches("a|b.txt", "a|b.txt")
    assert matches("unclosed{.txt", "unclosed{.txt")
    assert matches("unclosed[.txt", "unclosed[.txt")
    assert not matches("*.py", "a/b.py")
