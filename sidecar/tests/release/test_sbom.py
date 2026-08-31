from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MODULE_PATH = ROOT / "tools" / "write_sbom.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("write_sbom", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_fixture(root: Path) -> None:
    (root / "sidecar").mkdir()
    (root / "sidecar" / "runtime-wheels").mkdir()
    (root / "src-tauri").mkdir()
    (root / "version.json").write_text(
        json.dumps(
            {
                "name": "速配音",
                "identifier": "com.inkforge.supeiyin",
                "version": "9.8.7",
            }
        ),
        encoding="utf-8",
    )
    (root / "package-lock.json").write_text(
        json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {
                    "": {"name": "fixture", "version": "9.8.7"},
                    "node_modules/react": {
                        "version": "19.0.0",
                        "integrity": "sha512-test",
                        "license": "MIT",
                    },
                    "node_modules/@scope/tool": {
                        "version": "1.2.3",
                        "dev": True,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (root / "sidecar" / "uv.lock").write_text(
        """
version = 1

[[package]]
name = "httpx"
version = "0.28.1"
source = { registry = "https://pypi.org/simple" }
sdist = { hash = "sha256:abc123" }
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (root / "sidecar" / "runtime-wheels" / "manifest.json").write_text(
        json.dumps(
            {
                "packages": [
                    {
                        "name": "stable-ts",
                        "version": "2.19.1",
                        "filename": "stable_ts-2.19.1-py3-none-any.whl",
                        "sha256": "wheel123",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (root / "src-tauri" / "Cargo.lock").write_text(
        """
version = 4

[[package]]
name = "tauri"
version = "2.11.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "def456"
""".strip()
        + "\n",
        encoding="utf-8",
    )


def test_sbom_is_deterministic_and_covers_all_lockfile_ecosystems(tmp_path: Path) -> None:
    _write_fixture(tmp_path)
    module = _load_module()

    first = module.build_sbom(tmp_path)
    second = module.build_sbom(tmp_path)

    assert first == second
    assert first["bomFormat"] == "CycloneDX"
    assert first["specVersion"] == "1.5"
    assert first["metadata"]["component"]["version"] == "9.8.7"
    assert first["serialNumber"].startswith("urn:uuid:")
    assert [component["purl"] for component in first["components"]] == sorted(
        component["purl"] for component in first["components"]
    )
    assert {component["type"] for component in first["components"]} == {"library"}
    assert {
        property_["value"]
        for property_ in first["metadata"]["properties"]
        if property_["name"] == "supeiyin:lockfile"
    } == {
        "package-lock.json",
        "sidecar/uv.lock",
        "src-tauri/Cargo.lock",
    }
    purls = {component["purl"] for component in first["components"]}
    assert "pkg:npm/react@19.0.0" in purls
    assert "pkg:npm/%40scope/tool@1.2.3" in purls
    assert "pkg:pypi/httpx@0.28.1" in purls
    assert "pkg:pypi/stable-ts@2.19.1" in purls
    assert "pkg:cargo/tauri@2.11.1" in purls
    stable_ts = next(
        component
        for component in first["components"]
        if component["purl"] == "pkg:pypi/stable-ts@2.19.1"
    )
    assert stable_ts["hashes"] == [{"alg": "SHA-256", "content": "wheel123"}]


def test_write_sbom_produces_byte_identical_output(tmp_path: Path) -> None:
    _write_fixture(tmp_path)
    module = _load_module()
    output = tmp_path / "dist" / "sbom.cdx.json"

    module.write_sbom(tmp_path, output)
    first = output.read_bytes()
    module.write_sbom(tmp_path, output)

    assert output.read_bytes() == first
