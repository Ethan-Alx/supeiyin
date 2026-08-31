from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check SuPeiYin release consistency.")
    parser.add_argument(
        "--strict",
        action="store_true",
        help="apply stable-release gates (clean tree, provenance, updater manifest, build identity)",
    )
    parser.add_argument("--tauri-config", type=Path)
    parser.add_argument("--updater-manifest", type=Path)
    parser.add_argument("--evidence-dir", type=Path)
    parser.add_argument(
        "--source-commit",
        help="allow generated build outputs after a separately verified clean source checkout",
    )
    args = parser.parse_args(argv)
    version_manifest = json.loads((ROOT / "version.json").read_text(encoding="utf-8-sig"))
    version = str(version_manifest["version"])
    failures: list[str] = []

    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8-sig"))
    _expect("package.json", package.get("version"), version, failures)

    tauri = json.loads((ROOT / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8-sig"))
    _expect("src-tauri/tauri.conf.json", tauri.get("version"), version, failures)

    cargo = tomllib.loads((ROOT / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8"))
    _expect("src-tauri/Cargo.toml", cargo["package"].get("version"), version, failures)

    pyproject = tomllib.loads((ROOT / "sidecar" / "pyproject.toml").read_text(encoding="utf-8"))
    _expect("sidecar/pyproject.toml", pyproject["project"].get("version"), version, failures)
    _check_internal_runtime_contract(failures)

    init_text = (ROOT / "sidecar" / "supeiyin" / "__init__.py").read_text(encoding="utf-8")
    if f'__version__ = "{version}"' not in init_text:
        failures.append("sidecar/supeiyin/__init__.py version does not match version.json")

    manual_text = (ROOT / "public" / "速配音操作手册.txt").read_text(encoding="utf-8-sig")
    if version not in manual_text:
        failures.append("public/速配音操作手册.txt does not mention current version")

    user_guide = ROOT / "docs" / "product" / "user-guide.md"
    if user_guide.exists() and version not in user_guide.read_text(encoding="utf-8-sig"):
        failures.append("docs/product/user-guide.md does not mention current version")

    manifest_path = ROOT / "src-tauri" / "resources" / "resource-manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        build_identity = manifest.get("build_identity")
        if (
            isinstance(build_identity, dict)
            and str(build_identity.get("product_version")) != version
        ):
            failures.append(
                "resource-manifest.json build_identity version does not match version.json"
            )
        elif args.strict and not isinstance(build_identity, dict):
            failures.append("strict release resource manifest has no build_identity")
        resources = manifest.get("resources", [])
        if not isinstance(resources, list):
            failures.append("resource-manifest.json resources must be a list")
        else:
            names = {
                str(resource.get("name"))
                for resource in resources
                if isinstance(resource, dict)
            }
            for required in {"supeiyin-sidecar", "ffmpeg", "user-manual"}:
                if required not in names:
                    failures.append(f"resource-manifest.json misses required resource {required!r}")
            for index, resource in enumerate(resources, start=1):
                if not all(resource.get(field) for field in ("name", "bundle_path", "sha256")):
                    failures.append(
                        f"resource-manifest.json resource #{index} "
                        "misses name/bundle_path/sha256"
                    )

    if args.strict:
        _check_strict_release_identity(
            version,
            failures,
            tauri_config=args.tauri_config,
            update_manifest=args.updater_manifest,
            release_dir=args.evidence_dir,
            source_commit=args.source_commit,
        )

    if failures:
        print("RELEASE_CONSISTENCY_FAILED")
        for failure in failures:
            print(f"- {failure}")
        return 1
    print(f"RELEASE_CONSISTENCY_OK version={version}")
    return 0


def _check_internal_runtime_contract(failures: list[str]) -> None:
    sidecar_root = ROOT / "sidecar"
    sys.path.insert(0, str(sidecar_root))
    try:
        try:
            from local_subtitle_aligner.runtime import (
                DEFAULT_RUNTIME_PACK_MANIFEST_PATH,
                DEFAULT_RUNTIME_REQUIREMENTS,
                RuntimePackManifestError,
                load_runtime_packs,
                verify_runtime_dependency_lock,
            )
        except ImportError as exc:
            failures.append(f"cannot load managed runtime verifier: {exc}")
            return
        try:
            packs = load_runtime_packs(
                DEFAULT_RUNTIME_PACK_MANIFEST_PATH,
                require_signature=False,
                strict_delivery=False,
            )
            for pack in packs.values():
                verify_runtime_dependency_lock(DEFAULT_RUNTIME_REQUIREMENTS, pack)
        except (OSError, RuntimePackManifestError) as exc:
            failures.append(f"managed runtime dependency lock is inconsistent: {exc}")
    finally:
        if sys.path and sys.path[0] == str(sidecar_root):
            sys.path.pop(0)


def _check_strict_release_identity(
    version: str,
    failures: list[str],
    *,
    tauri_config: Path | None = None,
    update_manifest: Path | None = None,
    release_dir: Path | None = None,
    source_commit: str | None = None,
) -> None:
    """Enforce the gates that cannot be inferred from a developer build.

    The ordinary consistency check intentionally remains usable on a dirty
    working tree.  Stable packaging must opt in to this stricter check so a
    locally rebuilt binary cannot be mistaken for a reproducible release.
    """
    try:
        command = (
            ["git", "rev-parse", "HEAD"]
            if source_commit
            else ["git", "status", "--porcelain", "--untracked-files=all", "--", "."]
        )
        completed = subprocess.run(
            command,
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        failures.append(f"strict release cannot inspect Git status: {exc}")
    else:
        if completed.returncode != 0:
            failures.append("strict release cannot inspect Git status")
        elif source_commit and completed.stdout.strip() != source_commit.strip():
            failures.append("strict release source commit no longer matches the clean checkout")
        elif not source_commit and completed.stdout.strip():
            failures.append("strict release requires a clean Git worktree")

    identity_path = ROOT / "packaging" / "build-identity.json"
    if not identity_path.exists():
        failures.append(f"strict release build identity is missing: {identity_path}")
    else:
        try:
            identity = json.loads(identity_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            failures.append(f"strict release build identity is invalid: {exc}")
        else:
            if str(identity.get("product_version")) != version:
                failures.append("build identity product_version does not match version.json")
            if not identity.get("build_id"):
                failures.append("build identity build_id is empty")
            if identity.get("dirty") is True:
                failures.append("build identity is marked dirty")

    release_dir = release_dir or ROOT / "docs" / "releases" / version
    for name in ("release-notes.md", "sbom.cdx.json", "provenance.json"):
        if not (release_dir / name).exists():
            failures.append(f"strict release evidence is missing: {release_dir / name}")

    sidecar_root = ROOT / "sidecar"
    sys.path.insert(0, str(sidecar_root))
    try:
        try:
            from local_subtitle_aligner.runtime import (
                RuntimePackManifestError,
                load_runtime_packs,
            )
        except ImportError as exc:
            failures.append(f"strict release cannot load runtime verifier: {exc}")
        else:
            try:
                load_runtime_packs(
                    sidecar_root
                    / "local_subtitle_aligner"
                    / "resources"
                    / "runtime_pack_manifest.json",
                    require_signature=True,
                    strict_delivery=True,
                )
            except RuntimePackManifestError as exc:
                failures.append(
                    f"strict release runtime pack manifest is not trusted: {exc}"
                )
    finally:
        if sys.path and sys.path[0] == str(sidecar_root):
            sys.path.pop(0)

    update_manifest = update_manifest or ROOT / "docs" / f"latest-{version}.json"
    if not update_manifest.exists():
        failures.append(
            "strict release updater manifest is missing; generate it only after signing "
            "the updater bundle"
        )
    else:
        try:
            payload = json.loads(update_manifest.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            failures.append(f"strict release updater manifest is invalid: {exc}")
        else:
            if str(payload.get("version")) != version:
                failures.append("updater manifest version does not match version.json")
            platforms = payload.get("platforms")
            if not isinstance(platforms, dict) or not platforms:
                failures.append("updater manifest has no platform payload")
            else:
                for platform, details in platforms.items():
                    if not isinstance(details, dict) or not str(details.get("url", "")).startswith("https://"):
                        failures.append(f"updater manifest {platform} must use an https URL")
                    if not isinstance(details, dict) or not str(details.get("signature", "")).strip():
                        failures.append(f"updater manifest {platform} has no signature")

    tauri_config = tauri_config or ROOT / "src-tauri" / "tauri.conf.json"
    tauri = json.loads(tauri_config.read_text(encoding="utf-8-sig"))
    if tauri.get("bundle", {}).get("createUpdaterArtifacts") is not True:
        failures.append("strict release must enable Tauri createUpdaterArtifacts")
    updater = tauri.get("plugins", {}).get("updater")
    if not isinstance(updater, dict):
        failures.append("strict release has no Tauri updater configuration")
    else:
        if not str(updater.get("pubkey") or "").strip():
            failures.append("strict release Tauri updater public key is empty")
        endpoints = updater.get("endpoints")
        if not isinstance(endpoints, list) or not endpoints:
            failures.append("strict release Tauri updater endpoints are empty")
        elif any(not str(endpoint).startswith("https://") for endpoint in endpoints):
            failures.append("strict release Tauri updater endpoints must use HTTPS")


def _expect(label: str, actual: object, expected: str, failures: list[str]) -> None:
    if str(actual) != expected:
        failures.append(f"{label} version {actual!r} != {expected!r}")


if __name__ == "__main__":
    raise SystemExit(main())
