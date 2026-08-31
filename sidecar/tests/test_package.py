import json
import re
import tomllib
from pathlib import Path


def test_package_exposes_version() -> None:
    import supeiyin

    root = Path(__file__).resolve().parents[2]
    canonical = json.loads((root / "version.json").read_text(encoding="utf-8"))["version"]

    assert supeiyin.__version__ == canonical


def test_release_metadata_uses_version_json_as_canonical_source() -> None:
    root = Path(__file__).resolve().parents[2]
    canonical = json.loads((root / "version.json").read_text(encoding="utf-8"))["version"]
    package = json.loads((root / "package.json").read_text(encoding="utf-8"))
    package_lock = json.loads((root / "package-lock.json").read_text(encoding="utf-8"))
    tauri = json.loads((root / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))
    cargo = tomllib.loads((root / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8"))
    cargo_lock = (root / "src-tauri" / "Cargo.lock").read_text(encoding="utf-8")
    lock_match = re.search(
        r'name = "supeiyin"\s+version = "([^"]+)"',
        cargo_lock,
    )

    assert package["version"] == canonical
    assert package_lock["version"] == canonical
    assert package_lock["packages"][""]["version"] == canonical
    assert tauri["version"] == canonical
    assert cargo["package"]["version"] == canonical
    assert lock_match and lock_match.group(1) == canonical
