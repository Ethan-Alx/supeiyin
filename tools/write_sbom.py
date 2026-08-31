from __future__ import annotations

import argparse
import hashlib
import json
import tomllib
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote


ROOT = Path(__file__).resolve().parents[1]
LOCKFILES = (
    Path("package-lock.json"),
    Path("sidecar/uv.lock"),
    Path("src-tauri/Cargo.lock"),
)
RUNTIME_WHEEL_MANIFEST = Path("sidecar/runtime-wheels/manifest.json")


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _purl(ecosystem: str, name: str, version: str) -> str:
    encoded_name = quote(name, safe="/")
    return f"pkg:{ecosystem}/{encoded_name}@{quote(version, safe='')}"


def _component(
    *,
    ecosystem: str,
    name: str,
    version: str,
    scope: str | None = None,
    license_name: str | None = None,
) -> dict[str, Any]:
    purl = _purl(ecosystem, name, version)
    component: dict[str, Any] = {
        "type": "library",
        "bom-ref": purl,
        "name": name,
        "version": version,
        "purl": purl,
    }
    if scope:
        component["scope"] = scope
    if license_name:
        component["licenses"] = [{"license": {"name": license_name}}]
    return component


def _npm_components(path: Path) -> list[dict[str, Any]]:
    lock = _read_json(path)
    components: list[dict[str, Any]] = []
    for package_path, package in lock.get("packages", {}).items():
        if not package_path or not isinstance(package, dict):
            continue
        version = package.get("version")
        if not version or "node_modules/" not in package_path:
            continue
        name = package_path.rsplit("node_modules/", 1)[-1]
        components.append(
            _component(
                ecosystem="npm",
                name=name,
                version=str(version),
                scope="optional" if package.get("dev") else "required",
                license_name=str(package["license"]) if package.get("license") else None,
            )
        )
    return components


def _toml_components(path: Path, ecosystem: str) -> list[dict[str, Any]]:
    lock = tomllib.loads(path.read_text(encoding="utf-8"))
    components: list[dict[str, Any]] = []
    for package in lock.get("package", []):
        if not isinstance(package, dict):
            continue
        name = package.get("name")
        version = package.get("version")
        if name and version:
            components.append(
                _component(
                    ecosystem=ecosystem,
                    name=str(name),
                    version=str(version),
                )
            )
    return components


def _runtime_wheel_components(path: Path) -> list[dict[str, Any]]:
    manifest = _read_json(path)
    components: list[dict[str, Any]] = []
    for package in manifest.get("packages", []):
        if not isinstance(package, dict):
            continue
        name = str(package.get("name") or "").strip()
        version = str(package.get("version") or "").strip()
        sha256 = str(package.get("sha256") or "").strip().lower()
        if not name or not version or not sha256:
            raise ValueError(f"invalid bundled runtime wheel entry: {package!r}")
        component = _component(ecosystem="pypi", name=name, version=version)
        component["hashes"] = [{"alg": "SHA-256", "content": sha256}]
        components.append(component)
    return components


def build_sbom(root: Path = ROOT) -> dict[str, Any]:
    root = root.resolve()
    lock_hashes: list[tuple[str, str]] = []
    for relative_path in LOCKFILES:
        path = root / relative_path
        if not path.exists():
            raise FileNotFoundError(path)
        lock_hashes.append((relative_path.as_posix(), _sha256(path)))
    runtime_wheel_manifest = root / RUNTIME_WHEEL_MANIFEST
    if not runtime_wheel_manifest.is_file():
        raise FileNotFoundError(runtime_wheel_manifest)
    runtime_wheel_manifest_hash = _sha256(runtime_wheel_manifest)

    version_manifest = _read_json(root / "version.json")
    components = [
        *_npm_components(root / LOCKFILES[0]),
        *_toml_components(root / LOCKFILES[1], "pypi"),
        *_toml_components(root / LOCKFILES[2], "cargo"),
        *_runtime_wheel_components(runtime_wheel_manifest),
    ]
    unique_components = {component["purl"]: component for component in components}
    sorted_components = [
        unique_components[purl]
        for purl in sorted(unique_components, key=lambda value: value.casefold())
    ]

    identity = "|".join(
        [
            str(version_manifest.get("identifier") or "com.inkforge.supeiyin"),
            str(version_manifest["version"]),
            *(f"{path}:{digest}" for path, digest in lock_hashes),
            f"{RUNTIME_WHEEL_MANIFEST.as_posix()}:{runtime_wheel_manifest_hash}",
        ]
    )
    serial = uuid.uuid5(uuid.NAMESPACE_URL, identity)
    properties = [
        {"name": "supeiyin:lockfile", "value": path}
        for path, _digest in lock_hashes
    ] + [
        {"name": f"supeiyin:lockfile-sha256:{path}", "value": digest}
        for path, digest in lock_hashes
    ] + [
        {
            "name": "supeiyin:runtime-wheel-manifest",
            "value": RUNTIME_WHEEL_MANIFEST.as_posix(),
        },
        {
            "name": "supeiyin:runtime-wheel-manifest-sha256",
            "value": runtime_wheel_manifest_hash,
        },
    ]

    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{serial}",
        "version": 1,
        "metadata": {
            "component": {
                "type": "application",
                "name": str(version_manifest.get("name") or "速配音"),
                "version": str(version_manifest["version"]),
                "bom-ref": (
                    f"pkg:generic/{quote(str(version_manifest.get('identifier') or 'supeiyin'), safe='')}"
                    f"@{quote(str(version_manifest['version']), safe='')}"
                ),
            },
            "properties": sorted(
                properties,
                key=lambda property_: (property_["name"], property_["value"]),
            ),
        },
        "components": sorted_components,
    }


def write_sbom(root: Path, output: Path) -> Path:
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        build_sbom(root),
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )
    output.write_text(payload + "\n", encoding="utf-8", newline="\n")
    return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write a deterministic CycloneDX SBOM.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)

    root = args.root.resolve()
    version = str(_read_json(root / "version.json")["version"])
    output = args.output or root / "docs" / "releases" / version / "sbom.cdx.json"
    result = write_sbom(root, output)
    print(f"SBOM_WRITTEN {result}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
