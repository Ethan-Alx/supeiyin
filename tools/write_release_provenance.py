from __future__ import annotations

import argparse
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from verify_release_artifacts import ROOT, build_release_report, sha256_file


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _git_value(root: Path, *args: str) -> str | None:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()


def build_provenance(
    root: Path,
    *,
    require_signatures: bool = False,
    installer_path: Path | None = None,
    app_path: Path | None = None,
    sidecar_path: Path | None = None,
    guardian_path: Path | None = None,
    manifest_path: Path | None = None,
    sbom_path: Path | None = None,
    updater_bundle_path: Path | None = None,
    updater_signature_path: Path | None = None,
    updater_public_key: str | None = None,
) -> dict[str, Any]:
    report, _failures = build_release_report(
        root=root,
        installer_path=installer_path,
        app_path=app_path,
        sidecar_path=sidecar_path,
        guardian_path=guardian_path,
        manifest_path=manifest_path,
        sbom_path=sbom_path,
        updater_bundle_path=updater_bundle_path,
        updater_signature_path=updater_signature_path,
        updater_public_key=updater_public_key,
        require_signatures=require_signatures,
    )
    version = str(report["version"])
    package = _read_json(root / "package.json")
    tauri = _read_json(root / "src-tauri" / "tauri.conf.json")
    version_manifest = _read_json(root / "version.json")
    build_identity_path = root / "packaging" / "build-identity.json"
    build_identity = (
        _read_json(build_identity_path) if build_identity_path.is_file() else None
    )
    sbom_path = sbom_path or root / "docs" / "releases" / version / "sbom.cdx.json"
    try:
        sbom_display_path = sbom_path.relative_to(root).as_posix()
    except ValueError:
        sbom_display_path = str(sbom_path)
    sbom_record: dict[str, Any] = {
        "path": sbom_display_path,
        "exists": sbom_path.exists(),
    }
    if sbom_path.exists():
        sbom_record.update(
            {
                "size_bytes": sbom_path.stat().st_size,
                "sha256": sha256_file(sbom_path),
            }
        )

    return {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "product": version_manifest.get("name", "速配音"),
        "identifier": version_manifest.get("identifier"),
        "version": version,
        "build_identity": build_identity,
        "git": {
            "commit": _git_value(root, "rev-parse", "HEAD"),
            "status_short": _git_value(root, "status", "--short", "--", "."),
        },
        "build_inputs": {
            "package_version": package.get("version"),
            "tauri_version": tauri.get("version"),
            "bundle_targets": tauri.get("bundle", {}).get("targets"),
            "external_bin": tauri.get("bundle", {}).get("externalBin"),
            "resources": tauri.get("bundle", {}).get("resources"),
        },
        "software_bill_of_materials": sbom_record,
        "release_artifacts": report,
        "external_requirements": {
            "windows_code_signing": (
                "requires a trusted code signing certificate and signing configuration"
            ),
            "tauri_updater": "requires signed update manifests and a stable update endpoint",
            "clean_vm_matrix": "requires external Windows 10/11 VM coverage before public rollout",
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write SuPeiYin release provenance JSON.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--require-signatures", action="store_true")
    parser.add_argument("--installer", type=Path)
    parser.add_argument("--app", type=Path)
    parser.add_argument("--sidecar", type=Path)
    parser.add_argument("--guardian", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--sbom", type=Path)
    parser.add_argument("--updater-bundle", type=Path)
    parser.add_argument("--updater-signature", type=Path)
    parser.add_argument("--updater-public-key")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    provenance = build_provenance(
        root,
        require_signatures=args.require_signatures,
        installer_path=args.installer,
        app_path=args.app,
        sidecar_path=args.sidecar,
        guardian_path=args.guardian,
        manifest_path=args.manifest,
        sbom_path=args.sbom,
        updater_bundle_path=args.updater_bundle,
        updater_signature_path=args.updater_signature,
        updater_public_key=args.updater_public_key,
    )
    failures = provenance.get("release_artifacts", {}).get("failures", [])
    if args.require_signatures and failures:
        print("RELEASE_PROVENANCE_FAILED")
        for failure in failures:
            print(f"- {failure}")
        return 1
    output = (
        args.output
        or root / "docs" / "releases" / str(provenance["version"]) / "provenance.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(provenance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"RELEASE_PROVENANCE_WRITTEN {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
