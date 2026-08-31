from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from local_subtitle_aligner.runtime import load_runtime_packs

ROOT = Path(__file__).resolve().parents[3]


def _load_tool():
    path = ROOT / "tools" / "sign_runtime_manifest.py"
    spec = importlib.util.spec_from_file_location("sign_runtime_manifest", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_runtime_manifest_signing_writes_a_verifiable_public_key(tmp_path: Path) -> None:
    tool = _load_tool()
    private_key = Ed25519PrivateKey.generate()
    private_key_path = tmp_path / "runtime-key.pem"
    private_key_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    manifest = tmp_path / "runtime-pack-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "runtime_schema": 1,
                "packs": [
                    {
                        "id": "cpu-pack",
                        "version": "1",
                        "profile": "cpu_optimized",
                        "backend": "stable_ts_cpu",
                        "install_policy": "signed_archive",
                        "download_url": "https://downloads.example.test/cpu.zip",
                        "mirrors": ["https://mirror.example.test/cpu.zip"],
                        "sha256": "a" * 64,
                        "size_bytes": 10,
                        "unpacked_size_bytes": 20,
                        "python_version": "3.11.15",
                        "torch_version": "2.13.0+cpu",
                        "app_version_min": "3.0.0",
                        "app_version_max": "3.0.x",
                        "runtime_schema_min": 1,
                        "runtime_schema_max": 1,
                        "rollback_version": "0",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    signature = tmp_path / "runtime-pack-manifest.json.sig"
    keys = tmp_path / "runtime_manifest_keys.json"

    tool.sign_runtime_manifest(
        manifest_path=manifest,
        private_key_path=private_key_path,
        key_id="release-2026",
        signature_path=signature,
        trusted_keys_path=keys,
    )

    trusted_keys = json.loads(keys.read_text(encoding="utf-8"))["keys"]
    packs = load_runtime_packs(
        manifest,
        signature_path=signature,
        trusted_keys=trusted_keys,
        require_signature=True,
        strict_delivery=True,
    )
    assert packs["cpu_optimized"]["_manifest_signature_verified"] is True
