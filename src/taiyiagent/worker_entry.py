"""Console entry point; imports the Worker CLI lazily so a missing extra reads as an error."""

from __future__ import annotations

import sys
from collections.abc import Sequence

_EXTRA_ROOTS = frozenset({"cryptography"})


def main(argv: Sequence[str] | None = None) -> int:
    try:
        from taiyiagent.worker.cli import main as cli_main
    except ModuleNotFoundError as exc:
        if (exc.name or "").partition(".")[0] in _EXTRA_ROOTS:
            print(
                "Worker failed: the Worker CLI requires the worker extra; "
                "run: python -m pip install 'taiyiflow-sdk[worker]'",
                file=sys.stderr,
            )
            return 2
        raise
    return cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
