from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PRODUCT_VERSION = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))["version"]


def _load_tool():
    path = ROOT / "tools" / "verify_release_qualification.py"
    spec = importlib.util.spec_from_file_location("verify_release_qualification", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _write_record(
    root: Path,
    name: str,
    *,
    evidence_type: str,
    dimensions: dict[str, object],
    build_id: str = f"{PRODUCT_VERSION}-rc.1-deadbeef",
    passed: bool = True,
    candidate_manifest_sha256: str = "b" * 64,
) -> None:
    diagnostic = root / "diagnostics" / f"{name}.zip"
    diagnostic.parent.mkdir(parents=True, exist_ok=True)
    diagnostic.write_bytes(f"diagnostic:{name}".encode())
    (root / f"{name}.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "evidence_id": name,
                "evidence_type": evidence_type,
                "build_identity": {
                    "product_version": PRODUCT_VERSION,
                    "build_id": build_id,
                    "git_commit": "deadbeef" * 5,
                    "dirty": False,
                    "build_channel": "rc",
                },
                "dimensions": dimensions,
                "passed": passed,
                "candidate_manifest_sha256": candidate_manifest_sha256,
                "diagnostic_bundle_path": diagnostic.relative_to(root).as_posix(),
                "diagnostic_bundle_sha256": hashlib.sha256(
                    diagnostic.read_bytes()
                ).hexdigest(),
            }
        ),
        encoding="utf-8",
    )


def _complete_evidence(root: Path) -> None:
    root.mkdir()
    dimensions: dict[str, list[str]] = {
        "windows_versions": ["windows_10", "windows_11"],
        "security_software": ["none", "defender", "tencent_pc_manager", "other"],
        "runtime_profiles": ["cpu_only", "gtx_1060", "rtx_4060", "rtx_5060"],
        "languages": ["zh-CN", "en-US", "es-ES", "de-DE", "ja-JP", "ko-KR"],
        "synthesis_paths": [
            "rest_neural",
            "rest_mai_flash",
            "batch_neural",
            "batch_mai",
            "unsupported_rejected",
        ],
        "input_durations": ["30_minutes", "2_hours", "ultralong"],
        "network_scenarios": [
            "normal",
            "slow",
            "offline_recovery",
            "proxy_switch",
            "sleep_wake",
        ],
        "lifecycle_scenarios": [
            "clean_install",
            "upgrade_2_9_5",
            "runtime_repair",
            "uninstall",
            "update_rollback",
        ],
    }
    maximum = max(len(values) for values in dimensions.values())
    categories = list(dimensions)
    for index in range(maximum):
        _write_record(
            root,
            f"field-case-{index}",
            evidence_type="field_matrix",
            dimensions={
                category: dimensions[category][index % len(dimensions[category])]
                for category in categories
            },
        )
    _write_record(
        root,
        "endurance-24h",
        evidence_type="endurance",
        dimensions={
            "duration_seconds": 86_400,
            "rss_monotonic_growth": False,
            "handle_monotonic_growth": False,
            "task_monotonic_growth": False,
            "database_latency_monotonic_growth": False,
        },
    )


def test_complete_same_build_field_matrix_passes(tmp_path: Path) -> None:
    tool = _load_tool()
    evidence = tmp_path / "evidence"
    _complete_evidence(evidence)

    report = tool.verify_qualification(evidence)

    assert report["passed"] is True
    assert report["product_version"] == PRODUCT_VERSION
    assert report["build_id"] == f"{PRODUCT_VERSION}-rc.1-deadbeef"
    assert report["missing"] == {}


def test_missing_hardware_and_short_soak_fail_closed(tmp_path: Path) -> None:
    tool = _load_tool()
    evidence = tmp_path / "evidence"
    _complete_evidence(evidence)
    for path in evidence.glob("field-case-*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload["dimensions"]["runtime_profiles"] == "rtx_5060":
            path.unlink()
    endurance = json.loads((evidence / "endurance-24h.json").read_text(encoding="utf-8"))
    endurance["dimensions"]["duration_seconds"] = 3_600
    (evidence / "endurance-24h.json").write_text(json.dumps(endurance), encoding="utf-8")

    report = tool.verify_qualification(evidence)

    assert report["passed"] is False
    assert report["missing"]["runtime_profiles"] == ["rtx_5060"]
    assert "endurance_duration_24h" in report["failures"]


def test_mixed_build_or_dirty_evidence_is_rejected(tmp_path: Path) -> None:
    tool = _load_tool()
    evidence = tmp_path / "evidence"
    _complete_evidence(evidence)
    payload = json.loads((evidence / "field-case-0.json").read_text(encoding="utf-8"))
    payload["build_identity"]["build_id"] = "different-build"
    payload["build_identity"]["dirty"] = True
    (evidence / "field-case-0.json").write_text(json.dumps(payload), encoding="utf-8")

    report = tool.verify_qualification(evidence)

    assert report["passed"] is False
    assert "mixed_build_ids" in report["failures"]
    assert "dirty_build_evidence" in report["failures"]


def test_expected_candidate_identity_must_match(tmp_path: Path) -> None:
    tool = _load_tool()
    evidence = tmp_path / "evidence"
    _complete_evidence(evidence)

    report = tool.verify_qualification(
        evidence,
        expected_build_id="another-build",
        expected_git_commit="f" * 40,
    )

    assert report["passed"] is False
    assert "candidate_build_id_mismatch" in report["failures"]
    assert "candidate_git_commit_mismatch" in report["failures"]


def test_product_version_follows_current_release_manifest(tmp_path: Path) -> None:
    tool = _load_tool()
    evidence = tmp_path / "evidence"
    _complete_evidence(evidence)
    record_path = evidence / "field-case-0.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["build_identity"]["product_version"] = "3.0.0"
    record_path.write_text(json.dumps(record), encoding="utf-8")

    report = tool.verify_qualification(evidence)

    assert report["product_version"] == PRODUCT_VERSION
    assert "wrong_product_version" in report["failures"]


def test_field_record_must_describe_a_complete_concrete_case(tmp_path: Path) -> None:
    tool = _load_tool()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _write_record(
        evidence,
        "incomplete-case",
        evidence_type="field_matrix",
        dimensions={"windows_versions": "windows_11"},
    )

    report = tool.verify_qualification(evidence)

    assert "incomplete_field_case:incomplete-case" in report["failures"]


def test_diagnostic_bundle_and_candidate_manifest_hash_are_verified(
    tmp_path: Path,
) -> None:
    tool = _load_tool()
    evidence = tmp_path / "evidence"
    _complete_evidence(evidence)
    record_path = evidence / "field-case-0.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    diagnostic = evidence / record["diagnostic_bundle_path"]
    diagnostic.write_bytes(b"tampered")

    report = tool.verify_qualification(
        evidence,
        expected_candidate_manifest_sha256="c" * 64,
    )

    assert "diagnostic_hash_mismatch:field-case-0" in report["failures"]
    assert "candidate_manifest_hash_mismatch" in report["failures"]


def test_unknown_evidence_type_cannot_claim_field_matrix_coverage(
    tmp_path: Path,
) -> None:
    tool = _load_tool()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _write_record(
        evidence,
        "self-asserted-summary",
        evidence_type="summary",
        dimensions={
            category: sorted(values)
            for category, values in tool.REQUIRED_COVERAGE.items()
        },
    )
    _write_record(
        evidence,
        "endurance-24h",
        evidence_type="endurance",
        dimensions={
            "duration_seconds": 86_400,
            "rss_monotonic_growth": False,
            "handle_monotonic_growth": False,
            "task_monotonic_growth": False,
            "database_latency_monotonic_growth": False,
        },
    )

    report = tool.verify_qualification(evidence)

    assert report["missing"]
    assert report["passed"] is False
