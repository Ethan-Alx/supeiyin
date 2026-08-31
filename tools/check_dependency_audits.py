"""Release gate for npm, production Python and Rust dependency advisories."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
EXCEPTIONS_PATH = ROOT / "docs" / "security" / "dependency-audit-exceptions.json"


def executable(name: str) -> str:
    if os.name == "nt" and name == "npm":
        return "npm.cmd"
    return name


def run(command: list[str], *, capture: bool = False) -> subprocess.CompletedProcess[str]:
    print("AUDIT", " ".join(command), flush=True)
    return subprocess.run(
        command,
        cwd=ROOT,
        check=False,
        text=True,
        capture_output=capture,
    )


def reviewed_rust_ids(today: dt.date) -> list[str]:
    payload = json.loads(EXCEPTIONS_PATH.read_text(encoding="utf-8"))
    ids: list[str] = []
    failures: list[str] = []
    for record in payload.get("rust", []):
        missing = [
            field
            for field in (
                "ids",
                "packages",
                "dependency_chain",
                "target_scope",
                "reason",
                "expires",
                "upgrade_task",
            )
            if not record.get(field)
        ]
        if missing:
            failures.append(f"dependency exception misses {','.join(missing)}: {record!r}")
            continue
        expiry = dt.date.fromisoformat(record["expires"])
        if expiry < today:
            failures.append(
                f"dependency exception expired {record['expires']}: {','.join(record['ids'])}"
            )
        ids.extend(str(item) for item in record["ids"])
    if len(ids) != len(set(ids)):
        failures.append("dependency exception advisory IDs must be unique")
    if failures:
        raise RuntimeError("\n".join(failures))
    return sorted(ids)


def audit_npm() -> None:
    completed = run([executable("npm"), "audit", "--json"], capture=True)
    try:
        payload = json.loads(completed.stdout)
        total = int(payload["metadata"]["vulnerabilities"]["total"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"npm audit returned unreadable output: {completed.stdout[-1000:]}") from exc
    if completed.returncode or total:
        raise RuntimeError(f"npm audit found {total} vulnerabilities: {completed.stdout[-4000:]}")
    print("AUDIT_OK npm vulnerabilities=0")


def audit_python() -> None:
    with tempfile.TemporaryDirectory(prefix="supeiyin-pip-audit-") as temp:
        requirements = Path(temp) / "requirements.txt"
        exported = run(
            [
                "uv",
                "export",
                "--project",
                "sidecar",
                "--locked",
                "--no-dev",
                "--no-emit-project",
                "--format",
                "requirements-txt",
                "--output-file",
                str(requirements),
                "--quiet",
            ],
            capture=True,
        )
        if exported.returncode:
            raise RuntimeError(f"uv export failed: {exported.stderr[-4000:]}")
        audited = run(
            [
                "uvx",
                "pip-audit",
                "-r",
                str(requirements),
                "--progress-spinner",
                "off",
            ],
            capture=True,
        )
        if audited.returncode:
            raise RuntimeError(
                "production Python dependency audit failed:\n"
                + (audited.stdout + audited.stderr)[-6000:]
            )
    print("AUDIT_OK python vulnerabilities=0")


def audit_rust(today: dt.date) -> None:
    command = [
        "cargo",
        "audit",
        "--file",
        str(ROOT / "src-tauri" / "Cargo.lock"),
        "--deny",
        "warnings",
    ]
    for advisory_id in reviewed_rust_ids(today):
        command.extend(["--ignore", advisory_id])
    completed = run(command, capture=True)
    if completed.returncode:
        raise RuntimeError("Rust dependency audit failed:\n" + completed.stderr[-8000:])
    print("AUDIT_OK rust vulnerabilities=0 reviewed_warnings_only=true")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--today", type=dt.date.fromisoformat, default=dt.date.today())
    args = parser.parse_args()
    try:
        audit_npm()
        audit_python()
        audit_rust(args.today)
    except Exception as exc:
        print(f"dependency audit failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
