"""Run pip-audit and fail only on critical findings; every finding is printed."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

CRITICAL = "CRITICAL"


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="taiyiflow-audit-") as directory:
        report = Path(directory) / "audit.json"
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [
                sys.executable,
                "-m",
                "pip_audit",
                "--progress-spinner",
                "off",
                "--format",
                "json",
                "--output",
                str(report),
            ],
            check=False,
        )
        if not report.is_file():
            print("pip-audit produced no report", file=sys.stderr)
            return completed.returncode or 2
        dependencies = json.loads(report.read_text(encoding="utf-8"))["dependencies"]
    findings = [
        (dependency["name"], vulnerability)
        for dependency in dependencies
        for vulnerability in dependency.get("vulns", [])
    ]
    for name, vulnerability in sorted(
        findings,
        key=lambda finding: ((finding[1].get("severity") or "").upper(), finding[0]),
        reverse=True,
    ):
        severity = (vulnerability.get("severity") or "UNKNOWN").upper()
        print(f"{severity}: {name} {vulnerability['id']} {vulnerability.get('aliases', [])}")
    if any(
        (vulnerability.get("severity") or "").upper() == CRITICAL for _, vulnerability in findings
    ):
        print("Critical vulnerability found; update the affected dependency.", file=sys.stderr)
        return 1
    print(f"{len(findings)} non-critical findings" if findings else "No known vulnerabilities")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
