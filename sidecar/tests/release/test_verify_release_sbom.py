from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[3]
MODULE_PATH = ROOT / "tools" / "verify_release_artifacts.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("verify_release_artifacts", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_release_verifier_accepts_a_matching_cyclonedx_sbom(tmp_path: Path) -> None:
    module = _load_module()
    path = tmp_path / "sbom-3.2.1.cdx.json"
    path.write_text(
        json.dumps(
            {
                "bomFormat": "CycloneDX",
                "specVersion": "1.5",
                "metadata": {"component": {"name": "速配音", "version": "3.2.1"}},
                "components": [{"name": "react", "version": "19.0.0"}],
            }
        ),
        encoding="utf-8",
    )

    artifact, failures = module.verify_sbom(path, version="3.2.1")

    assert artifact.exists is True
    assert artifact.label == "sbom"
    assert artifact.sha256
    assert failures == []


def test_release_verifier_rejects_an_sbom_for_another_version(tmp_path: Path) -> None:
    module = _load_module()
    path = tmp_path / "sbom-3.2.1.cdx.json"
    path.write_text(
        json.dumps(
            {
                "bomFormat": "CycloneDX",
                "specVersion": "1.5",
                "metadata": {"component": {"name": "速配音", "version": "3.2.0"}},
                "components": [],
            }
        ),
        encoding="utf-8",
    )

    _artifact, failures = module.verify_sbom(path, version="3.2.1")

    assert failures == ["SBOM component version '3.2.0' != release version '3.2.1'"]


def test_signature_verifier_uses_inbox_windows_powershell_modules(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_module()
    executable = tmp_path / "速配音 signed.exe"
    executable.write_bytes(b"MZ")
    captured: dict[str, object] = {}

    monkeypatch.setattr(module, "_pe_has_certificate_table", lambda _path: True)

    def fake_run(*args, **kwargs):
        captured.update(kwargs)
        return subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stdout='{"Status":"Valid","Subject":"O=Microsoft Corporation","Message":""}',
            stderr="",
        )

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    result = module._signature_status(executable)

    assert result["status"] == "Valid"
    signature_environment = captured["env"]
    assert isinstance(signature_environment, dict)
    assert signature_environment["SUPEIYIN_SIGNATURE_FILE"] == str(executable)
    assert captured["encoding"] == "utf-8"
    assert str(signature_environment["PSModulePath"]).endswith(
        "WindowsPowerShell\\v1.0\\Modules"
    )


def test_release_verifier_cli_forwards_the_real_tauri_updater_artifacts(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_module()
    bundle = tmp_path / "速配音_3.0.0_x64-setup.nsis.zip"
    signature = tmp_path / "速配音_3.0.0_x64-setup.nsis.zip.sig"
    guardian = tmp_path / "supeiyin-update-guardian.exe"
    captured: dict[str, object] = {}

    def fake_report(**kwargs):
        captured.update(kwargs)
        return ({"version": "3.0.0", "artifacts": [], "warnings": []}, [])

    monkeypatch.setattr(module, "build_release_report", fake_report)

    exit_code = module.main(
        [
            "--root",
            str(tmp_path),
            "--updater-bundle",
            str(bundle),
            "--updater-signature",
            str(signature),
            "--guardian",
            str(guardian),
            "--require-signatures",
        ]
    )

    assert exit_code == 0
    assert captured["updater_bundle_path"] == bundle
    assert captured["updater_signature_path"] == signature
    assert captured["guardian_path"] == guardian


def test_v2_updater_uses_the_signed_nsis_installer_itself(tmp_path: Path) -> None:
    module = _load_module()
    installer = tmp_path / "速配音_3.0.0_x64-setup.exe"

    assert module.default_updater_bundle_path(installer) == installer
    assert module.default_updater_signature_path(installer) == tmp_path / (
        "速配音_3.0.0_x64-setup.exe.sig"
    )


def _minisign_material(payload: bytes) -> tuple[str, str]:
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes_raw()
    key_id = b"12345678"
    signature = private.sign(hashlib.blake2b(payload, digest_size=64).digest())
    trusted_comment = "timestamp:1787700000\tfile:update.exe"
    global_signature = private.sign(signature + trusted_comment.encode("utf-8"))
    public_packet = b"Ed" + key_id + public
    signature_packet = b"ED" + key_id + signature
    public_text = "untrusted comment: minisign public key\n" + base64.b64encode(
        public_packet
    ).decode("ascii")
    signature_text = "\n".join(
        [
            "untrusted comment: signature from minisign secret key",
            base64.b64encode(signature_packet).decode("ascii"),
            f"trusted comment: {trusted_comment}",
            base64.b64encode(global_signature).decode("ascii"),
        ]
    )
    return public_text, signature_text


def test_updater_signature_is_cryptographically_verified(tmp_path: Path) -> None:
    module = _load_module()
    bundle = tmp_path / "update.exe"
    bundle.write_bytes(b"signed updater content")
    public_key, signature = _minisign_material(bundle.read_bytes())
    signature_path = tmp_path / "update.exe.sig"
    signature_path.write_text(signature, encoding="utf-8")

    assert module.verify_updater_signature(bundle, signature_path, public_key) == []

    bundle.write_bytes(b"tampered updater content")
    failures = module.verify_updater_signature(bundle, signature_path, public_key)

    assert failures == ["updater minisign signature verification failed"]


def test_tauri_generated_base64_wrapped_public_key_is_supported(
    tmp_path: Path,
) -> None:
    module = _load_module()
    bundle = tmp_path / "update.exe"
    bundle.write_bytes(b"signed updater content")
    public_key, signature = _minisign_material(bundle.read_bytes())
    tauri_public_key = base64.b64encode(public_key.encode("utf-8")).decode("ascii")
    tauri_signature = base64.b64encode(signature.encode("utf-8")).decode("ascii")
    signature_path = tmp_path / "update.exe.sig"
    signature_path.write_text(tauri_signature, encoding="utf-8")

    assert (
        module.verify_updater_signature(bundle, signature_path, tauri_public_key) == []
    )


def test_required_updater_signature_rejects_a_missing_public_key(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_module()
    root = tmp_path
    (root / "version.json").write_text('{"version":"3.0.0"}', encoding="utf-8")
    bundle = root / "update.exe"
    signature = root / "update.exe.sig"
    bundle.write_bytes(b"bundle")
    signature.write_text("not empty", encoding="utf-8")
    monkeypatch.setattr(
        module,
        "inspect_artifact",
        lambda label, path, **_kwargs: module.ArtifactRecord(
            label,
            str(path),
            True,
            20_000_000,
            "a" * 64,
            "Valid" if label in {"installer", "sidecar", "application", "guardian"} else None,
        ),
    )
    monkeypatch.setattr(module, "verify_resource_manifest", lambda *_args: ([], []))
    monkeypatch.setattr(
        module,
        "verify_sbom",
        lambda path, **_kwargs: (
            module.ArtifactRecord("sbom", str(path), True),
            [],
        ),
    )

    _report, failures = module.build_release_report(
        root=root,
        updater_bundle_path=bundle,
        updater_signature_path=signature,
        require_signatures=True,
    )

    assert "updater public key is required for cryptographic verification" in failures


def test_release_report_requires_the_signed_update_guardian(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_module()
    (tmp_path / "version.json").write_text('{"version":"3.0.0"}', encoding="utf-8")
    guardian = tmp_path / "missing-guardian.exe"

    def fake_inspect(label, path, **_kwargs):
        exists = label != "guardian"
        return module.ArtifactRecord(
            label=label,
            path=str(path),
            exists=exists,
            size_bytes=20_000_000 if exists else None,
            sha256="a" * 64 if exists else None,
            signature_status="Valid" if exists else None,
        )

    monkeypatch.setattr(module, "inspect_artifact", fake_inspect)
    monkeypatch.setattr(module, "verify_resource_manifest", lambda *_args: ([], []))
    monkeypatch.setattr(
        module,
        "verify_sbom",
        lambda path, **_kwargs: (
            module.ArtifactRecord("sbom", str(path), True),
            [],
        ),
    )

    _report, failures = module.build_release_report(
        root=tmp_path,
        guardian_path=guardian,
    )

    assert failures == [f"update guardian is missing: {guardian}"]
