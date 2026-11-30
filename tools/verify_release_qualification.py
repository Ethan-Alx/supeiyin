from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]


REQUIRED_COVERAGE: dict[str, set[str]] = {
    "windows_versions": {"windows_10", "windows_11"},
    "security_software": {"none", "defender", "tencent_pc_manager", "other"},
    "runtime_profiles": {"cpu_only", "gtx_1060", "rtx_4060", "rtx_5060"},
    "languages": {"zh-CN", "en-US", "es-ES", "de-DE", "ja-JP", "ko-KR"},
    "synthesis_paths": {
        "rest_neural",
        "rest_mai_flash",
        "batch_neural",
        "batch_mai",
        "unsupported_rejected",
    },
    "input_durations": {"30_minutes", "2_hours", "ultralong"},
    "network_scenarios": {
        "normal",
        "slow",
        "offline_recovery",
        "proxy_switch",
        "sleep_wake",
    },
    "lifecycle_scenarios": {
        "clean_install",
        "upgrade_2_9_5",
        "runtime_repair",
        "uninstall",
        "update_rollback",
    },
}


def _values(value: object) -> set[str]:
    if isinstance(value, list):
        return {str(item) for item in value}
    if value is None:
        return set()
    return {str(value)}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _inside(root: Path, path: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _current_product_version() -> str:
    manifest = json.loads((ROOT / "version.json").read_text(encoding="utf-8-sig"))
    return str(manifest["version"])


def _load_records(evidence_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    records: list[dict[str, Any]] = []
    failures: list[str] = []
    for path in sorted(evidence_dir.rglob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            failures.append(f"invalid_json:{path.name}")
            continue
        if not isinstance(payload, dict) or "evidence_type" not in payload:
            continue
        payload["_path"] = str(path)
        records.append(payload)
    if not records:
        failures.append("no_qualification_records")
    return records, failures


def verify_qualification(
    evidence_dir: Path,
    *,
    expected_product_version: str | None = None,
    expected_build_id: str | None = None,
    expected_git_commit: str | None = None,
    expected_candidate_manifest_sha256: str | None = None,
) -> dict[str, object]:
    evidence_dir = Path(evidence_dir).resolve()
    product_version = expected_product_version or _current_product_version()
    records, failures = _load_records(evidence_dir)
    build_ids: set[str] = set()
    commits: set[str] = set()
    coverage: dict[str, set[str]] = defaultdict(set)
    endurance_records: list[dict[str, Any]] = []
    evidence_ids: set[str] = set()
    candidate_manifest_hashes: set[str] = set()

    for record in records:
        evidence_id = str(record.get("evidence_id") or "")
        if not evidence_id or evidence_id in evidence_ids:
            failures.append("missing_or_duplicate_evidence_id")
        evidence_ids.add(evidence_id)
        identity = record.get("build_identity")
        if not isinstance(identity, dict):
            failures.append(f"missing_build_identity:{evidence_id}")
            continue
        build_id = str(identity.get("build_id") or "")
        commit = str(identity.get("git_commit") or "")
        if build_id:
            build_ids.add(build_id)
        if commit:
            commits.add(commit)
        if bool(identity.get("dirty")):
            failures.append("dirty_build_evidence")
        if str(identity.get("build_channel") or "") not in {"rc", "stable"}:
            failures.append("non_rc_build_evidence")
        if str(identity.get("product_version") or "") != product_version:
            failures.append("wrong_product_version")
        if not bool(record.get("passed")):
            failures.append(f"failed_evidence:{evidence_id}")
        candidate_manifest_hash = str(
            record.get("candidate_manifest_sha256") or ""
        ).lower()
        if not re.fullmatch(r"[0-9a-f]{64}", candidate_manifest_hash):
            failures.append(f"missing_candidate_manifest_hash:{evidence_id}")
        else:
            candidate_manifest_hashes.add(candidate_manifest_hash)
        diagnostic_hash = str(record.get("diagnostic_bundle_sha256") or "")
        if not re.fullmatch(r"[0-9a-fA-F]{64}", diagnostic_hash):
            failures.append(f"missing_diagnostic_hash:{evidence_id}")
        diagnostic_relative = str(record.get("diagnostic_bundle_path") or "")
        diagnostic_path = (evidence_dir / diagnostic_relative).resolve()
        if (
            not diagnostic_relative
            or not _inside(evidence_dir, diagnostic_path)
            or diagnostic_path.is_symlink()
            or not diagnostic_path.is_file()
        ):
            failures.append(f"missing_diagnostic_bundle:{evidence_id}")
        elif re.fullmatch(r"[0-9a-fA-F]{64}", diagnostic_hash):
            if _sha256(diagnostic_path) != diagnostic_hash.lower():
                failures.append(f"diagnostic_hash_mismatch:{evidence_id}")
        dimensions = record.get("dimensions")
        if not isinstance(dimensions, dict):
            failures.append(f"missing_dimensions:{evidence_id}")
            continue
        if record.get("evidence_type") == "field_matrix":
            for category in REQUIRED_COVERAGE:
                coverage[category].update(_values(dimensions.get(category)))
            if any(
                len(_values(dimensions.get(category))) != 1
                for category in REQUIRED_COVERAGE
            ):
                failures.append(f"incomplete_field_case:{evidence_id}")
        if record.get("evidence_type") == "endurance":
            endurance_records.append(record)

    if len(build_ids) != 1:
        failures.append("mixed_build_ids")
    if len(commits) != 1:
        failures.append("mixed_git_commits")
    if expected_build_id is not None and build_ids != {expected_build_id}:
        failures.append("candidate_build_id_mismatch")
    if expected_git_commit is not None and commits != {expected_git_commit}:
        failures.append("candidate_git_commit_mismatch")
    if len(candidate_manifest_hashes) != 1:
        failures.append("mixed_candidate_manifest_hashes")
    if (
        expected_candidate_manifest_sha256 is not None
        and candidate_manifest_hashes
        != {expected_candidate_manifest_sha256.lower()}
    ):
        failures.append("candidate_manifest_hash_mismatch")
    missing = {
        category: sorted(required - coverage[category])
        for category, required in REQUIRED_COVERAGE.items()
        if required - coverage[category]
    }
    endurance_passed = False
    for record in endurance_records:
        dimensions = record["dimensions"]
        assert isinstance(dimensions, dict)
        endurance_passed = (
            bool(record.get("passed"))
            and float(dimensions.get("duration_seconds") or 0) >= 86_400
            and all(
                dimensions.get(name) is False
                for name in (
                    "rss_monotonic_growth",
                    "handle_monotonic_growth",
                    "task_monotonic_growth",
                    "database_latency_monotonic_growth",
                )
            )
        )
        if endurance_passed:
            break
    if not endurance_passed:
        failures.append("endurance_duration_24h")
    failures = sorted(set(failures))
    return {
        "schema_version": 1,
        "evidence_dir": str(evidence_dir),
        "record_count": len(records),
        "product_version": product_version,
        "build_id": next(iter(build_ids)) if len(build_ids) == 1 else None,
        "git_commit": next(iter(commits)) if len(commits) == 1 else None,
        "candidate_manifest_sha256": (
            next(iter(candidate_manifest_hashes))
            if len(candidate_manifest_hashes) == 1
            else None
        ),
        "coverage": {key: sorted(value) for key, value in coverage.items()},
        "missing": missing,
        "failures": failures,
        "passed": not missing and not failures,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify the mandatory SuPeiYin 3.0 RC field qualification matrix."
    )
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--expected-product-version")
    parser.add_argument("--expected-build-id")
    parser.add_argument("--expected-git-commit")
    parser.add_argument("--expected-candidate-manifest-sha256")
    args = parser.parse_args()
    report = verify_qualification(
        args.evidence_dir,
        expected_product_version=args.expected_product_version,
        expected_build_id=args.expected_build_id,
        expected_git_commit=args.expected_git_commit,
        expected_candidate_manifest_sha256=(
            args.expected_candidate_manifest_sha256
        ),
    )
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
