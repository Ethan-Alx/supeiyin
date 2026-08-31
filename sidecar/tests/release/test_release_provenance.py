from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TOOLS = ROOT / "tools"


def _load_module():
    sys.path.insert(0, str(TOOLS))
    try:
        spec = importlib.util.spec_from_file_location(
            "write_release_provenance",
            TOOLS / "write_release_provenance.py",
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(TOOLS))


def test_provenance_records_the_versioned_sbom(tmp_path: Path) -> None:
    (tmp_path / "src-tauri").mkdir()
    (tmp_path / "docs" / "releases" / "4.5.6").mkdir(parents=True)
    (tmp_path / "package.json").write_text(
        json.dumps({"version": "4.5.6"}),
        encoding="utf-8",
    )
    (tmp_path / "src-tauri" / "tauri.conf.json").write_text(
        json.dumps(
            {
                "version": "4.5.6",
                "bundle": {
                    "targets": ["nsis"],
                    "externalBin": ["binaries/sidecar"],
                    "resources": ["resources/ffmpeg.exe"],
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "version.json").write_text(
        json.dumps(
            {
                "name": "速配音",
                "identifier": "com.inkforge.supeiyin",
                "version": "4.5.6",
            }
        ),
        encoding="utf-8",
    )
    sbom = tmp_path / "docs" / "releases" / "4.5.6" / "sbom.cdx.json"
    sbom.write_text('{"bomFormat":"CycloneDX"}\n', encoding="utf-8")
    (tmp_path / "packaging").mkdir()
    (tmp_path / "packaging" / "build-identity.json").write_text(
        json.dumps(
            {
                "product_version": "4.5.6",
                "build_id": "4.5.6-rc.1-deadbeef",
                "git_commit": "deadbeef" * 5,
                "dirty": False,
                "build_channel": "rc",
            }
        ),
        encoding="utf-8",
    )

    module = _load_module()
    module.build_release_report = lambda **_kwargs: ({"version": "4.5.6"}, [])
    provenance = module.build_provenance(tmp_path)

    record = provenance["software_bill_of_materials"]
    assert record["path"] == "docs/releases/4.5.6/sbom.cdx.json"
    assert record["size_bytes"] == sbom.stat().st_size
    assert len(record["sha256"]) == 64
    assert provenance["build_identity"]["build_id"] == "4.5.6-rc.1-deadbeef"
    assert provenance["build_identity"]["dirty"] is False


def test_required_signature_provenance_refuses_a_failed_artifact_report(
    tmp_path: Path,
    monkeypatch,
) -> None:
    module = _load_module()
    output = tmp_path / "provenance.json"
    monkeypatch.setattr(
        module,
        "build_provenance",
        lambda *_args, **_kwargs: {
            "version": "3.0.0",
            "release_artifacts": {"failures": ["application is unsigned"]},
        },
    )

    exit_code = module.main(
        [
            "--root",
            str(tmp_path),
            "--output",
            str(output),
            "--require-signatures",
        ]
    )

    assert exit_code == 1
    assert not output.exists()
