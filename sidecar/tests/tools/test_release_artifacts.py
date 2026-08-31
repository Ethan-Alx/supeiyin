from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _load_tool(module_name: str):
    path = PROJECT_ROOT / "tools" / f"{module_name}.py"
    tools_dir = str(PROJECT_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def test_release_manifest_verification_detects_hash_mismatch(tmp_path: Path) -> None:
    verifier = _load_tool("verify_release_artifacts")
    resource = tmp_path / "resource.bin"
    resource.write_bytes(b"actual")
    manifest = tmp_path / "resource-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "resources": [
                    {
                        "name": "resource",
                        "source_path": str(resource),
                        "bundle_path": "resources/resource.bin",
                        "size_bytes": resource.stat().st_size,
                        "sha256": "0" * 64,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    _artifacts, failures = verifier.verify_resource_manifest(tmp_path, manifest)

    assert any("sha256" in failure for failure in failures)


def test_release_manifest_verification_accepts_matching_resource(tmp_path: Path) -> None:
    verifier = _load_tool("verify_release_artifacts")
    resource = tmp_path / "resource.bin"
    resource.write_bytes(b"actual")
    manifest = tmp_path / "resource-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "resources": [
                    {
                        "name": "resource",
                        "source_path": str(resource),
                        "bundle_path": "resources/resource.bin",
                        "size_bytes": resource.stat().st_size,
                        "sha256": verifier.sha256_file(resource),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    artifacts, failures = verifier.verify_resource_manifest(tmp_path, manifest)

    assert failures == []
    assert artifacts[0].label == "resource:resource"
    assert artifacts[0].exists is True


def test_release_provenance_declares_external_release_requirements() -> None:
    provenance_tool = _load_tool("write_release_provenance")
    provenance = provenance_tool.build_provenance(PROJECT_ROOT)

    requirements = provenance["external_requirements"]
    assert "code signing" in requirements["windows_code_signing"]
    assert "update endpoint" in requirements["tauri_updater"]
    assert provenance["release_artifacts"]["version"] == provenance["version"]


def test_tauri_update_manifest_requires_https_and_signature(tmp_path: Path) -> None:
    updater = _load_tool("write_tauri_update_manifest")
    bundle = tmp_path / "速配音_2.7.1_x64-setup.nsis.zip"
    bundle.write_bytes(b"bundle")

    manifest = updater.build_static_update_manifest(
        version="2.7.1",
        platform="windows-x86_64",
        update_url="https://updates.example.com/supeiyin/2.7.1/nsis.zip",
        signature="signed-content",
        bundle_path=bundle,
    )

    assert manifest["version"] == "2.7.1"
    payload = manifest["platforms"]["windows-x86_64"]
    assert payload["signature"] == "signed-content"
    assert payload["sha256"] == updater.sha256_file(bundle)

    try:
        updater.build_static_update_manifest(
            version="2.7.1",
            platform="windows-x86_64",
            update_url="http://updates.example.com/nsis.zip",
            signature="signed-content",
        )
    except ValueError as exc:
        assert "https" in str(exc)
    else:  # pragma: no cover - explicit failure branch
        raise AssertionError("http updater URL should be rejected")
