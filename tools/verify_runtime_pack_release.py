from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Mapping
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parents[1]
SIDECAR_ROOT = ROOT / "sidecar"
if str(SIDECAR_ROOT) not in sys.path:
    sys.path.insert(0, str(SIDECAR_ROOT))

from local_subtitle_aligner.runtime import (  # noqa: E402
    RuntimePackManifestError,
    load_runtime_packs,
)

from build_runtime_pack import REQUIRED_RELEASE_PROFILES  # noqa: E402


class RuntimePackReleaseError(RuntimeError):
    """A signed runtime release set is incomplete, unsafe, or internally inconsistent."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_object(path: Path, *, label: str) -> dict[str, Any]:
    try:
        payload: Any = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        raise RuntimePackReleaseError(f"{label} could not be loaded: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimePackReleaseError(f"{label} root must be an object")
    return dict(payload)


def _trusted_keys(path: Path) -> dict[str, str]:
    payload = _read_object(path, label="runtime trusted keys")
    raw_keys = payload.get("keys")
    if not isinstance(raw_keys, dict) or not raw_keys:
        raise RuntimePackReleaseError("runtime trusted keys contains no keys")
    keys = {
        str(key_id): str(public_key)
        for key_id, public_key in raw_keys.items()
        if str(key_id).strip() and str(public_key).strip()
    }
    if not keys:
        raise RuntimePackReleaseError("runtime trusted keys contains no usable keys")
    return keys


def _archive_name(pack: Mapping[str, object]) -> str:
    url = str(pack.get("download_url") or "")
    name = PurePosixPath(unquote(urlparse(url).path)).name
    if not name or name in {".", ".."}:
        raise RuntimePackReleaseError(
            f"runtime profile {pack.get('profile') or '-'} has no archive filename"
        )
    return name


def _safe_archive_members(
    archive: zipfile.ZipFile,
    *,
    profile: str,
) -> dict[str, zipfile.ZipInfo]:
    members: dict[str, zipfile.ZipInfo] = {}
    for info in archive.infolist():
        normalized = info.filename.replace("\\", "/")
        relative = PurePosixPath(normalized)
        if (
            not normalized
            or normalized.startswith("/")
            or relative.is_absolute()
            or ".." in relative.parts
            or (relative.parts and ":" in relative.parts[0])
        ):
            raise RuntimePackReleaseError(
                f"runtime profile {profile} archive contains an unsafe path: {info.filename}"
            )
        file_mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(file_mode):
            raise RuntimePackReleaseError(
                f"runtime profile {profile} archive contains a symbolic link: {info.filename}"
            )
        if normalized in members:
            raise RuntimePackReleaseError(
                f"runtime profile {profile} archive contains a duplicate path: {normalized}"
            )
        members[normalized] = info
    return members


def _verify_archive(
    *,
    profile: str,
    pack: Mapping[str, object],
    archives_dir: Path,
) -> dict[str, object]:
    archive_name = _archive_name(pack)
    archive_path = archives_dir / archive_name
    if not archive_path.is_file():
        raise RuntimePackReleaseError(
            f"runtime profile {profile} archive is missing: {archive_path}"
        )
    expected_size = int(pack.get("size_bytes") or 0)
    actual_size = archive_path.stat().st_size
    expected_sha256 = str(pack.get("sha256") or "").lower()
    actual_sha256 = _sha256(archive_path)
    if actual_sha256 != expected_sha256:
        raise RuntimePackReleaseError(
            f"runtime profile {profile} archive sha256 {actual_sha256} != {expected_sha256}"
        )
    if actual_size != expected_size:
        raise RuntimePackReleaseError(
            f"runtime profile {profile} archive size {actual_size} != {expected_size}"
        )
    if not zipfile.is_zipfile(archive_path):
        raise RuntimePackReleaseError(
            f"runtime profile {profile} archive is not a readable ZIP"
        )
    try:
        with zipfile.ZipFile(archive_path) as archive:
            members = _safe_archive_members(archive, profile=profile)
            metadata_info = members.get("runtime-pack.json")
            if metadata_info is None or metadata_info.is_dir():
                raise RuntimePackReleaseError(
                    f"runtime profile {profile} archive has no runtime-pack.json"
                )
            if "python_env/Scripts/python.exe" not in members:
                raise RuntimePackReleaseError(
                    f"runtime profile {profile} archive has no runtime Python"
                )
            try:
                metadata: Any = json.loads(
                    archive.read(metadata_info).decode("utf-8-sig")
                )
            except (UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
                raise RuntimePackReleaseError(
                    f"runtime profile {profile} metadata is invalid: {exc}"
                ) from exc
    except zipfile.BadZipFile as exc:
        raise RuntimePackReleaseError(
            f"runtime profile {profile} archive is invalid: {exc}"
        ) from exc
    if not isinstance(metadata, dict):
        raise RuntimePackReleaseError(
            f"runtime profile {profile} metadata root must be an object"
        )
    if str(metadata.get("profile") or "") != profile:
        raise RuntimePackReleaseError(
            f"runtime profile {profile} archive metadata profile does not match"
        )
    version = str(pack.get("version") or "")
    if str(metadata.get("version") or "") != version:
        raise RuntimePackReleaseError(
            f"runtime profile {profile} archive metadata version does not match {version}"
        )
    return {
        "profile": profile,
        "version": version,
        "path": str(archive_path),
        "size_bytes": actual_size,
        "sha256": actual_sha256,
        "sha256_verified": True,
        "metadata_verified": True,
    }


def verify_runtime_pack_release(
    *,
    manifest_path: Path,
    signature_path: Path,
    trusted_keys_path: Path,
    archives_dir: Path,
) -> dict[str, object]:
    """Verify one complete signed runtime release set through its delivery seam."""

    manifest_path = Path(manifest_path).resolve()
    signature_path = Path(signature_path).resolve()
    trusted_keys_path = Path(trusted_keys_path).resolve()
    archives_dir = Path(archives_dir).resolve()
    if not archives_dir.is_dir():
        raise RuntimePackReleaseError(
            f"runtime archive directory is missing: {archives_dir}"
        )
    keys = _trusted_keys(trusted_keys_path)
    try:
        packs = load_runtime_packs(
            manifest_path,
            signature_path=signature_path,
            trusted_keys=keys,
            require_signature=True,
            strict_delivery=True,
        )
    except RuntimePackManifestError as exc:
        raise RuntimePackReleaseError(str(exc)) from exc
    release_packs = {
        profile: pack
        for profile, pack in packs.items()
        if str(pack.get("install_policy") or "") == "signed_archive"
        and pack.get("_manifest_signature_verified") is True
    }
    missing = sorted(REQUIRED_RELEASE_PROFILES - release_packs.keys())
    if missing:
        raise RuntimePackReleaseError(
            f"signed runtime release is missing profile: {missing[0]}"
        )
    unexpected = sorted(release_packs.keys() - REQUIRED_RELEASE_PROFILES)
    if unexpected:
        raise RuntimePackReleaseError(
            f"signed runtime release contains unsupported profile: {unexpected[0]}"
        )
    archives = [
        _verify_archive(
            profile=profile,
            pack=release_packs[profile],
            archives_dir=archives_dir,
        )
        for profile in sorted(REQUIRED_RELEASE_PROFILES)
    ]
    return {
        "schema_version": 1,
        "passed": True,
        "manifest": str(manifest_path),
        "signature": str(signature_path),
        "trusted_keys": str(trusted_keys_path),
        "profiles": sorted(REQUIRED_RELEASE_PROFILES),
        "archives": archives,
    }


def _atomic_copy(source: Path, destination: Path) -> None:
    temporary = destination.with_name(destination.name + ".part")
    try:
        temporary.write_bytes(source.read_bytes())
        with temporary.open("rb+") as stream:
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def promote_runtime_pack_release(
    *,
    manifest_path: Path,
    signature_path: Path,
    trusted_keys_path: Path,
    archives_dir: Path,
    destination: Path,
) -> dict[str, object]:
    """Verify against an existing product trust root, then commit the release."""

    destination = Path(destination).resolve()
    installed_trust_root = destination / "runtime_manifest_keys.json"
    if not installed_trust_root.is_file():
        raise RuntimePackReleaseError(
            "product has no preinstalled runtime trust root; enroll the release "
            "public key through a separately reviewed source change before promotion"
        )
    candidate_keys = _trusted_keys(Path(trusted_keys_path).resolve())
    installed_keys = _trusted_keys(installed_trust_root)
    if candidate_keys != installed_keys:
        raise RuntimePackReleaseError(
            "runtime release trusted key set does not match the preinstalled product "
            "trust root; promotion will not replace trust anchors"
        )

    report = verify_runtime_pack_release(
        manifest_path=manifest_path,
        signature_path=signature_path,
        trusted_keys_path=installed_trust_root,
        archives_dir=archives_dir,
    )
    destination.mkdir(parents=True, exist_ok=True)
    promotions = (
        (Path(signature_path), destination / "runtime_pack_manifest.json.sig"),
        (Path(manifest_path), destination / "runtime_pack_manifest.json"),
    )
    for source, target in promotions:
        _atomic_copy(source.resolve(), target)
    return {**report, "promoted_to": str(destination)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify and optionally promote a signed SuPeiYin runtime pack release."
    )
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--signature", type=Path, required=True)
    parser.add_argument("--trusted-keys", type=Path, required=True)
    parser.add_argument("--archives-dir", type=Path, required=True)
    parser.add_argument("--promote-to", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.promote_to is None:
            report = verify_runtime_pack_release(
                manifest_path=args.manifest,
                signature_path=args.signature,
                trusted_keys_path=args.trusted_keys,
                archives_dir=args.archives_dir,
            )
        else:
            report = promote_runtime_pack_release(
                manifest_path=args.manifest,
                signature_path=args.signature,
                trusted_keys_path=args.trusted_keys,
                archives_dir=args.archives_dir,
                destination=args.promote_to,
            )
    except RuntimePackReleaseError as exc:
        print(f"RUNTIME_PACK_RELEASE_FAILED: {exc}", file=sys.stderr)
        return 1
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
