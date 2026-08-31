from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _load_tool():
    path = ROOT / "tools" / "release_candidate_manifest.py"
    spec = importlib.util.spec_from_file_location("release_candidate_manifest", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_candidate_manifest_binds_every_file_to_one_clean_build(tmp_path: Path) -> None:
    tool = _load_tool()
    candidate = tmp_path / "candidate"
    (candidate / "artifacts").mkdir(parents=True)
    (candidate / "artifacts" / "app.exe").write_bytes(b"signed-app")
    (candidate / "latest.json").write_text("{}", encoding="utf-8")
    identity = {
        "product_version": "3.0.0",
        "build_id": "3.0.0-rc.1-deadbeef",
        "git_commit": "deadbeef" * 5,
        "dirty": False,
        "build_channel": "stable",
    }

    manifest = tool.write_candidate_manifest(candidate, identity)
    report = tool.verify_candidate_manifest(candidate)

    assert manifest["build_identity"] == identity
    assert report["passed"] is True
    assert {item["path"] for item in manifest["files"]} == {
        "artifacts/app.exe",
        "latest.json",
    }


def test_candidate_verification_rejects_tampering_and_extra_files(tmp_path: Path) -> None:
    tool = _load_tool()
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    artifact = candidate / "installer.exe"
    artifact.write_bytes(b"original")
    tool.write_candidate_manifest(
        candidate,
        {
            "product_version": "3.0.0",
            "build_id": "candidate-1",
            "git_commit": "a" * 40,
            "dirty": False,
            "build_channel": "stable",
        },
    )
    artifact.write_bytes(b"tampered")
    (candidate / "unrecorded.txt").write_text("extra", encoding="utf-8")

    report = tool.verify_candidate_manifest(candidate)

    assert report["passed"] is False
    assert "hash_mismatch:installer.exe" in report["failures"]
    assert "unrecorded_file:unrecorded.txt" in report["failures"]


def test_candidate_manifest_refuses_dirty_or_non_stable_identity(tmp_path: Path) -> None:
    tool = _load_tool()
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "artifact.bin").write_bytes(b"artifact")

    try:
        tool.write_candidate_manifest(
            candidate,
            {
                "product_version": "3.0.0",
                "build_id": "dirty",
                "git_commit": "b" * 40,
                "dirty": True,
                "build_channel": "internal",
            },
        )
    except ValueError as exc:
        assert "clean stable" in str(exc)
    else:
        raise AssertionError("dirty candidate identity was accepted")


def test_candidate_manifest_signature_is_verified_but_not_self_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _load_tool()
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "artifact.bin").write_bytes(b"signed-artifact")
    tool.write_candidate_manifest(
        candidate,
        {
            "product_version": "3.0.0",
            "build_id": "candidate-1",
            "git_commit": "c" * 40,
            "dirty": False,
            "build_channel": "stable",
        },
    )
    signature = candidate / "candidate-manifest.json.sig"
    signature.write_text("detached-signature", encoding="utf-8")
    calls: list[tuple[Path, Path, str]] = []

    def verify(payload: Path, signature_path: Path, public_key: str) -> list[str]:
        calls.append((payload, signature_path, public_key))
        return []

    monkeypatch.setattr(tool, "verify_updater_signature", verify)

    report = tool.verify_candidate_manifest(
        candidate,
        signature_path=signature,
        public_key="trusted-public-key",
    )

    assert report["passed"] is True
    assert calls == [
        (
            candidate / "candidate-manifest.json",
            signature,
            "trusted-public-key",
        )
    ]
    assert report["file_count"] == 1
