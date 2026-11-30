from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PRODUCT_VERSION = json.loads((ROOT / "version.json").read_text(encoding="utf-8"))["version"]


def _run(command: list[str], *, env: dict[str, str] | None = None) -> None:
    completed = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def _write_evidence(
    evidence: Path,
    *,
    build_identity: dict[str, object],
    candidate_manifest_sha256: str,
) -> None:
    dimensions = {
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
    evidence.mkdir()
    diagnostics = evidence / "diagnostics"
    diagnostics.mkdir()

    def write_record(
        evidence_id: str,
        evidence_type: str,
        record_dimensions: dict[str, object],
    ) -> None:
        diagnostic = diagnostics / f"{evidence_id}.zip"
        diagnostic.write_bytes(f"redacted:{evidence_id}".encode())
        payload = {
            "schema_version": 1,
            "evidence_id": evidence_id,
            "evidence_type": evidence_type,
            "build_identity": build_identity,
            "dimensions": record_dimensions,
            "passed": True,
            "candidate_manifest_sha256": candidate_manifest_sha256,
            "diagnostic_bundle_path": diagnostic.relative_to(evidence).as_posix(),
            "diagnostic_bundle_sha256": hashlib.sha256(
                diagnostic.read_bytes()
            ).hexdigest(),
        }
        (evidence / f"{evidence_id}.json").write_text(
            json.dumps(payload), encoding="utf-8"
        )

    count = max(len(values) for values in dimensions.values())
    for index in range(count):
        write_record(
            f"field-{index}",
            "field_matrix",
            {
                category: values[index % len(values)]
                for category, values in dimensions.items()
            },
        )
    write_record(
        "endurance-24h",
        "endurance",
        {
            "duration_seconds": 86_400,
            "rss_monotonic_growth": False,
            "handle_monotonic_growth": False,
            "task_monotonic_growth": False,
            "database_latency_monotonic_growth": False,
        },
    )


@pytest.mark.skipif(os.name != "nt", reason="stable promotion is a PowerShell seam")
def test_signed_candidate_is_promoted_without_rebuilding_or_mutation(
    tmp_path: Path,
) -> None:
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    artifact = candidate / "artifacts" / "supeiyin.exe"
    artifact.parent.mkdir()
    artifact.write_bytes(b"immutable-signed-candidate")

    private_key = tmp_path / "updater.key"
    _run(
        [
            "npm.cmd",
            "run",
            "tauri",
            "--",
            "signer",
            "generate",
            "--ci",
            "--password",
            "test-only-password",
            "--write-keys",
            str(private_key),
        ]
    )
    public_key = private_key.with_suffix(".key.pub").read_text(encoding="utf-8")
    (candidate / "tauri.stable.conf.json").write_text(
        json.dumps({"plugins": {"updater": {"pubkey": public_key}}}),
        encoding="utf-8",
    )
    build_identity = {
        "product_version": PRODUCT_VERSION,
        "build_id": f"{PRODUCT_VERSION}-rc-integration",
        "git_commit": "d" * 40,
        "dirty": False,
        "build_channel": "stable",
    }
    identity_path = tmp_path / "build-identity.json"
    identity_path.write_text(json.dumps(build_identity), encoding="utf-8")
    _run(
        [
            "uv",
            "run",
            "--project",
            "sidecar",
            "python",
            "tools/release_candidate_manifest.py",
            "--candidate-dir",
            str(candidate),
            "--write",
            "--build-identity",
            str(identity_path),
        ]
    )
    _run(
        [
            "npm.cmd",
            "run",
            "tauri",
            "--",
            "signer",
            "sign",
            "--private-key-path",
            str(private_key),
            "--password",
            "test-only-password",
            str(candidate / "candidate-manifest.json"),
        ]
    )
    candidate_manifest_sha256 = hashlib.sha256(
        (candidate / "candidate-manifest.json").read_bytes()
    ).hexdigest()
    evidence = tmp_path / "qualification"
    _write_evidence(
        evidence,
        build_identity=build_identity,
        candidate_manifest_sha256=candidate_manifest_sha256,
    )
    output = tmp_path / "stable"

    _run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ROOT / "packaging" / "promote_stable_release.ps1"),
            "-CandidateDir",
            str(candidate),
            "-QualificationDir",
            str(evidence),
            "-OutputDir",
            str(output),
        ]
    )

    promoted_artifact = output / "candidate" / "artifacts" / "supeiyin.exe"
    assert promoted_artifact.read_bytes() == artifact.read_bytes()
    assert (output / "qualification-report.json").is_file()
    promotion = json.loads((output / "promotion.json").read_text(encoding="utf-8-sig"))
    assert promotion["build_identity"] == build_identity
    assert promotion["candidate_manifest_sha256"] == candidate_manifest_sha256
