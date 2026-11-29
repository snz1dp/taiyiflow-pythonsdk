"""Generate the pdoc API reference into docs/public/api for the VitePress site.

Usage:
    python scripts/build_api_docs.py [--output docs/public/api]

Requires the ``docs`` extra (``pip install -e '.[docs]'``). The generated tree is
a build artifact: it is git-ignored and rebuilt by ``make docs-api`` and the
docs workflow before the VitePress build.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = ROOT / "docs" / "public" / "api"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    output: Path = args.output.resolve()

    try:
        import pdoc  # noqa: F401
    except ImportError:
        print(
            "pdoc is not installed. Run: python -m pip install -e '.[docs]'",
            file=sys.stderr,
        )
        return 2

    if output.exists():
        shutil.rmtree(output)
    output.mkdir(parents=True)

    command = [
        sys.executable,
        "-m",
        "pdoc",
        str(ROOT / "src" / "taiyiagent"),
        # Submodules not imported by the package root (worker, collaboration,
        # observability, otel, …) are not walked by pdoc automatically; list the
        # public namespaces explicitly so Worker APIs appear in the reference.
        "taiyiagent.worker",
        "taiyiagent.collaboration",
        "taiyiagent.observability",
        "taiyiagent.otel",
        "--docformat",
        "google",
        "--no-show-source",
        "-o",
        str(output),
    ]
    result = subprocess.run(command, cwd=ROOT, check=False)  # noqa: S603 - fixed argv, no shell
    if result.returncode != 0:
        return result.returncode
    # Pydantic injects mkdocs admonitions ("!!! abstract ... [Models]
    # (../concepts/models.md)") into BaseModel-derived docstrings. Those
    # links point at Pydantic's own docs tree and would be dead here; strip
    # the admonition block from the generated HTML.
    admonition = re.compile(
        r"<p>!!! abstract &quot;Usage Documentation&quot;\s*"
        r"<a href=\"\.\./concepts/[^\"]*\">[^<]*</a></p>\s*"
    )
    for page in output.glob("*.html"):
        text = page.read_text(encoding="utf-8")
        cleaned = admonition.sub("", text)
        if cleaned != text:
            page.write_text(cleaned, encoding="utf-8")

    # pdoc names the top-level page taiyiagent.html; provide index.html for
    # static hosting so /api/ resolves without a directory listing.
    top = output / "taiyiagent.html"
    if top.exists():
        shutil.copyfile(top, output / "index.html")
    print(f"API reference written to {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
