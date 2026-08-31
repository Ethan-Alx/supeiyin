from __future__ import annotations

import importlib.util
import json
import sys
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[3]


def _load_tool(name: str):
    path = ROOT / "tools" / f"{name}.py"
    tools_dir = str(ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _release_set(tmp_path: Path):
    builder = _load_tool("build_runtime_pack")
    signer = _load_tool("sign_runtime_manifest")
    archives = tmp_path / "archives"
    archives.mkdir()
    entries = []
    for profile in sorted(builder.REQUIRED_RELEASE_PROFILES):
        archive = archives / f"runtime-{profile}.zip"
        metadata = {
            "schema_version": 1,
            "profile": profile,
            "version": "3.0.0-r1",
        }
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("runtime-pack.json", json.dumps(metadata))
            bundle.writestr("python_env/Scripts/python.exe", b"MZ")
        entries.append(
            {
                "id": f"pack-{profile}",
                "version": "3.0.0-r1",
                "profile": profile,
                "backend": "stable_ts_cpu" if profile == "cpu_optimized" else "stable_ts_cuda",
                "install_policy": "signed_archive",
                "download_url": f"https://downloads.example.test/{archive.name}",
                "mirrors": [f"https://mirror.example.test/{archive.name}"],
                "sha256": builder._sha256(archive),
                "size_bytes": archive.stat().st_size,
                "unpacked_size_bytes": 2,
                "python_version": "3.11.15",
                "torch_version": "2.11.0+cpu",
                "app_version_min": "3.0.0",
                "app_version_max": "3.0.x",
                "runtime_schema_min": 1,
                "runtime_schema_max": 1,
                "rollback_version": "3.0.0-r0",
                "cuda_enabled": profile != "cpu_optimized",
                "minimum_driver_version": (
                    "570.65" if profile != "cpu_optimized" else ""
                ),
            }
        )
    manifest = tmp_path / "runtime_pack_manifest.json"
    builder.write_runtime_manifest(manifest, entries)
    private_key = Ed25519PrivateKey.generate()
    private_key_path = tmp_path / "release-key.pem"
    private_key_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    signature = tmp_path / "runtime_pack_manifest.json.sig"
    keys = tmp_path / "runtime_manifest_keys.json"
    signer.sign_runtime_manifest(
        manifest_path=manifest,
        private_key_path=private_key_path,
        key_id="release-test",
        signature_path=signature,
        trusted_keys_path=keys,
    )
    return manifest, signature, keys, archives


def test_runtime_release_verifier_checks_signature_archives_and_profiles(
    tmp_path: Path,
) -> None:
    verifier = _load_tool("verify_runtime_pack_release")
    manifest, signature, keys, archives = _release_set(tmp_path)

    report = verifier.verify_runtime_pack_release(
        manifest_path=manifest,
        signature_path=signature,
        trusted_keys_path=keys,
        archives_dir=archives,
    )

    assert report["passed"] is True
    assert set(report["profiles"]) == {
        "cpu_optimized",
        "modern_cuda",
        "cuda_ada",
        "cuda_blackwell",
    }
    assert all(item["sha256_verified"] for item in report["archives"])


def test_runtime_release_verifier_rejects_archive_hash_drift(tmp_path: Path) -> None:
    verifier = _load_tool("verify_runtime_pack_release")
    manifest, signature, keys, archives = _release_set(tmp_path)
    (archives / "runtime-cpu_optimized.zip").write_bytes(b"tampered")

    with pytest.raises(verifier.RuntimePackReleaseError, match="sha256"):
        verifier.verify_runtime_pack_release(
            manifest_path=manifest,
            signature_path=signature,
            trusted_keys_path=keys,
            archives_dir=archives,
        )


def test_verified_runtime_release_is_promoted_atomically(tmp_path: Path) -> None:
    verifier = _load_tool("verify_runtime_pack_release")
    manifest, signature, keys, archives = _release_set(tmp_path)
    destination = tmp_path / "resources"
    destination.mkdir()
    installed_keys = destination / "runtime_manifest_keys.json"
    installed_keys.write_bytes(keys.read_bytes())

    verifier.promote_runtime_pack_release(
        manifest_path=manifest,
        signature_path=signature,
        trusted_keys_path=keys,
        archives_dir=archives,
        destination=destination,
    )

    assert (destination / "runtime_pack_manifest.json").read_bytes() == manifest.read_bytes()
    assert (destination / "runtime_pack_manifest.json.sig").read_bytes() == signature.read_bytes()
    assert installed_keys.read_bytes() == keys.read_bytes()
    assert not list(destination.glob("*.part"))


def test_runtime_release_promotion_requires_preinstalled_trust_root(
    tmp_path: Path,
) -> None:
    verifier = _load_tool("verify_runtime_pack_release")
    manifest, signature, keys, archives = _release_set(tmp_path)

    with pytest.raises(
        verifier.RuntimePackReleaseError,
        match="preinstalled runtime trust root",
    ):
        verifier.promote_runtime_pack_release(
            manifest_path=manifest,
            signature_path=signature,
            trusted_keys_path=keys,
            archives_dir=archives,
            destination=tmp_path / "resources",
        )


def test_runtime_release_promotion_never_replaces_product_trust_root(
    tmp_path: Path,
) -> None:
    verifier = _load_tool("verify_runtime_pack_release")
    manifest, signature, keys, archives = _release_set(tmp_path)
    destination = tmp_path / "resources"
    destination.mkdir()
    installed_keys = destination / "runtime_manifest_keys.json"
    installed_keys.write_text(
        json.dumps({"schema_version": 1, "keys": {"other": "AAAA"}}),
        encoding="utf-8",
    )
    original = installed_keys.read_bytes()

    with pytest.raises(verifier.RuntimePackReleaseError, match="does not match"):
        verifier.promote_runtime_pack_release(
            manifest_path=manifest,
            signature_path=signature,
            trusted_keys_path=keys,
            archives_dir=archives,
            destination=destination,
        )

    assert installed_keys.read_bytes() == original
