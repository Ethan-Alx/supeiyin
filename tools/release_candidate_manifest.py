from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from verify_release_artifacts import verify_updater_signature  # noqa: E402


MANIFEST_NAME = "candidate-manifest.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _files(candidate_dir: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(candidate_dir.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"release candidate contains a symbolic link: {path}")
        if path.is_file() and path.name not in {
            MANIFEST_NAME,
            f"{MANIFEST_NAME}.sig",
        }:
            files.append(path)
    return files


def write_candidate_manifest(
    candidate_dir: Path,
    build_identity: dict[str, Any],
) -> dict[str, object]:
    candidate_dir = Path(candidate_dir).resolve()
    if (
        bool(build_identity.get("dirty"))
        or build_identity.get("build_channel") != "stable"
        or not build_identity.get("build_id")
        or not build_identity.get("git_commit")
    ):
        raise ValueError("release candidate requires a clean stable build identity")
    records = []
    for path in _files(candidate_dir):
        records.append(
            {
                "path": path.relative_to(candidate_dir).as_posix(),
                "size_bytes": path.stat().st_size,
                "sha256": _sha256(path),
            }
        )
    manifest: dict[str, object] = {
        "schema_version": 1,
        "build_identity": build_identity,
        "files": records,
    }
    (candidate_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def verify_candidate_manifest(
    candidate_dir: Path,
    *,
    signature_path: Path | None = None,
    public_key: str | None = None,
) -> dict[str, object]:
    candidate_dir = Path(candidate_dir).resolve()
    manifest_path = candidate_dir / MANIFEST_NAME
    failures: list[str] = []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return {
            "passed": False,
            "candidate_dir": str(candidate_dir),
            "failures": [f"invalid_candidate_manifest:{exc}"],
        }
    identity = manifest.get("build_identity")
    if not isinstance(identity, dict):
        failures.append("missing_build_identity")
        identity = {}
    if bool(identity.get("dirty")):
        failures.append("dirty_build_identity")
    if identity.get("build_channel") != "stable":
        failures.append("non_stable_build_identity")
    if signature_path is not None or public_key is not None:
        if signature_path is None or not public_key:
            failures.append("candidate_manifest_signature_configuration_incomplete")
        else:
            failures.extend(
                f"candidate_manifest:{failure}"
                for failure in verify_updater_signature(
                    manifest_path,
                    Path(signature_path),
                    public_key,
                )
            )
    expected: dict[str, dict[str, object]] = {}
    raw_files = manifest.get("files")
    if not isinstance(raw_files, list):
        failures.append("invalid_file_records")
        raw_files = []
    for item in raw_files:
        if not isinstance(item, dict) or not item.get("path"):
            failures.append("invalid_file_record")
            continue
        relative = str(item["path"])
        if relative in expected:
            failures.append(f"duplicate_file_record:{relative}")
        expected[relative] = item
    actual: dict[str, Path] = {}
    try:
        for path in _files(candidate_dir):
            actual[path.relative_to(candidate_dir).as_posix()] = path
    except ValueError as exc:
        failures.append(str(exc))
    for relative in sorted(set(expected) - set(actual)):
        failures.append(f"missing_file:{relative}")
    for relative in sorted(set(actual) - set(expected)):
        failures.append(f"unrecorded_file:{relative}")
    for relative in sorted(set(expected) & set(actual)):
        path = actual[relative]
        record = expected[relative]
        if path.stat().st_size != int(record.get("size_bytes") or -1):
            failures.append(f"size_mismatch:{relative}")
        if _sha256(path) != str(record.get("sha256") or "").lower():
            failures.append(f"hash_mismatch:{relative}")
    return {
        "schema_version": 1,
        "candidate_dir": str(candidate_dir),
        "build_identity": identity,
        "file_count": len(actual),
        "failures": sorted(set(failures)),
        "passed": not failures,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Write or verify an immutable RC manifest.")
    parser.add_argument("--candidate-dir", type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--write", action="store_true")
    group.add_argument("--verify", action="store_true")
    parser.add_argument("--build-identity", type=Path)
    parser.add_argument("--signature", type=Path)
    parser.add_argument("--public-key")
    args = parser.parse_args()
    if args.write:
        if args.build_identity is None:
            parser.error("--build-identity is required with --write")
        identity = json.loads(args.build_identity.read_text(encoding="utf-8-sig"))
        result = write_candidate_manifest(args.candidate_dir, identity)
    else:
        result = verify_candidate_manifest(
            args.candidate_dir,
            signature_path=args.signature,
            public_key=args.public_key,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if args.write or result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
