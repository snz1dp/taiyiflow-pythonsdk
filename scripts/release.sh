#!/usr/bin/env bash
# Release helper: bump the version, run every quality gate, build and verify the
# artifacts. Nothing is committed, tagged or uploaded unless the matching flag is given.
#
#   scripts/release.sh <version>            rehearse: run every step, keep dist/, restore the version files
#   scripts/release.sh <version> --tag      additionally commit the version files and create tag v<version>
#   scripts/release.sh <version> --tag --upload   additionally upload dist/ with twine
#
# The script never pushes. PYTHON selects the interpreter (default: python3); it must
# have the dev and audit extras installed.

set -euo pipefail

usage() {
  sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
}

VERSION=""
TAG=0
UPLOAD=0
for argument in "$@"; do
  case "$argument" in
    --tag) TAG=1 ;;
    --upload) UPLOAD=1 ;;
    -h | --help)
      usage
      exit 0
      ;;
    -*)
      echo "Unknown option: $argument" >&2
      usage >&2
      exit 2
      ;;
    *)
      if [ -n "$VERSION" ]; then
        echo "Only one version is allowed" >&2
        exit 2
      fi
      VERSION="$argument"
      ;;
  esac
done

if [ -z "$VERSION" ]; then
  usage >&2
  exit 2
fi
if [ "$UPLOAD" = 1 ] && [ "$TAG" = 0 ]; then
  echo "--upload requires --tag" >&2
  exit 2
fi
if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+([0-9A-Za-z.-]+)?$ ]]; then
  echo "Not a semantic version: $VERSION" >&2
  exit 2
fi

PYTHON="${PYTHON:-python3}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

step() {
  printf '\n==> %s\n' "$1"
}

step "Check branch and working tree"
[ "$(git branch --show-current)" = "main" ] || {
  echo "Releases are cut from main" >&2
  exit 1
}
[ -z "$(git status --porcelain)" ] || {
  echo "Working tree is not clean; commit or stash first" >&2
  exit 1
}
if git rev-parse -q --verify "refs/tags/v$VERSION" > /dev/null; then
  echo "Tag v$VERSION already exists" >&2
  exit 1
fi
if [ "$UPLOAD" = 1 ] && ! "$PYTHON" -c "import twine" > /dev/null 2>&1; then
  echo "--upload needs twine: $PYTHON -m pip install twine" >&2
  exit 1
fi

step "Set version $VERSION"
"$PYTHON" - "$VERSION" "$(date +%Y-%m-%d)" <<'PY'
import sys
import tomllib
from pathlib import Path

version, today = sys.argv[1], sys.argv[2]
current = tomllib.load(open("pyproject.toml", "rb"))["project"]["version"]

def replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    if text.count(old) != 1:
        sys.exit(f"{path}: expected exactly one {old!r}")
    path.write_text(text.replace(old, new), encoding="utf-8")

replace_once(Path("pyproject.toml"), f'version = "{current}"', f'version = "{version}"')
replace_once(
    Path("src/taiyiagent/__init__.py"),
    f'__version__ = "{current}"',
    f'__version__ = "{version}"',
)

changelog = Path("CHANGELOG.md")
text = changelog.read_text(encoding="utf-8")
text = text.replace(f"## [{version}] - 未发布", f"## [{version}] - {today}")
if f"## [{version}] - {today}" not in text:
    marker = "## [Unreleased]\n"
    if marker not in text:
        sys.exit("CHANGELOG.md has no [Unreleased] section")
    text = text.replace(marker, f"{marker}\n## [{version}] - {today}\n", 1)
changelog.write_text(text, encoding="utf-8")
PY

step "Lint and type check"
"$PYTHON" -m ruff check .
"$PYTHON" -m ruff format --check .
"$PYTHON" -m mypy src

step "Tests with coverage gate"
"$PYTHON" -m pytest -m 'not integration and not slow' --cov --cov-report=term-missing --cov-fail-under=82

step "Build"
rm -rf dist
"$PYTHON" -m build
WHEEL="$(ls dist/*.whl)"
SDIST="$(ls dist/*.tar.gz)"

step "Install artifacts in clean environments"
"$PYTHON" -m venv /tmp/taiyiflow-release-wheel
/tmp/taiyiflow-release-wheel/bin/pip install --disable-pip-version-check "$WHEEL[worker]"
/tmp/taiyiflow-release-wheel/bin/python - "$VERSION" <<'PY'
import importlib.metadata
import sys
import taiyiagent

assert taiyiagent.__version__ == sys.argv[1], taiyiagent.__version__
assert importlib.metadata.version("taiyiflow-sdk") == sys.argv[1]
print("wheel:", taiyiagent.__version__)
PY
"$PYTHON" -m venv /tmp/taiyiflow-release-sdist
/tmp/taiyiflow-release-sdist/bin/pip install --disable-pip-version-check "$SDIST"
/tmp/taiyiflow-release-sdist/bin/python - "$VERSION" <<'PY'
import sys
import taiyiagent

assert taiyiagent.__version__ == sys.argv[1], taiyiagent.__version__
print("sdist:", taiyiagent.__version__)
PY

step "CycloneDX SBOM"
"$PYTHON" -m cyclonedx_py environment --pyproject pyproject.toml --mc-type library \
  --of json -o dist/sbom.cdx.json /tmp/taiyiflow-release-wheel
rm -rf /tmp/taiyiflow-release-wheel /tmp/taiyiflow-release-sdist

if [ "$TAG" = 0 ]; then
  git restore pyproject.toml src/taiyiagent/__init__.py CHANGELOG.md
  printf '\nPrepared %s: every gate passed, dist/ holds the artifacts and the version files were restored. Rerun with --tag to cut the release.\n' "$VERSION"
  exit 0
fi

step "Commit version files and create tag v$VERSION"
git add pyproject.toml src/taiyiagent/__init__.py CHANGELOG.md
git commit -m "chore: 发布 v$VERSION"
git tag -a "v$VERSION" -m "v$VERSION"

if [ "$UPLOAD" = 0 ]; then
  printf '\nTagged v%s. Push the commit and the tag to trigger the build workflow.\n' "$VERSION"
  exit 0
fi

step "Upload with twine"
"$PYTHON" -m twine check --strict dist/*.whl dist/*.tar.gz
"$PYTHON" -m twine upload dist/*.whl dist/*.tar.gz
