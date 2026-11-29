"""Loader for golden protocol fixtures in ``tests/fixtures``.

Fixture shapes are authoritative from the backend repository; see
``tests/fixtures/README.md`` for sources and the update procedure.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))
