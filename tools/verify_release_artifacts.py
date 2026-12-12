from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import struct
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class ArtifactRecord:
    label: str
    path: str
    exists: bool
    size_bytes: int | None = None
    sha256: str | None = None
    signature_status: str | None = None
    signature_subject: str | None = None
    signature_message: str | None = None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def default_installer_path(root: Path, version: str) -> Path:
    return (
        root
        / "src-tauri"
        / "target"
        / "release"
        / "bundle"
        / "nsis"
        / f"速配音_{version}_x64-setup.exe"
    )


def default_sidecar_path(root: Path) -> Path:
    return root / "src-tauri" / "binaries" / "supeiyin-sidecar-x86_64-pc-windows-msvc.exe"


def default_guardian_path(root: Path) -> Path:
    return root / "src-tauri" / "target" / "release" / "supeiyin-update-guardian.exe"


def default_app_path(root: Path) -> Path:
    return root / "src-tauri" / "target" / "release" / "supeiyin.exe"


def default_updater_bundle_path(installer_path: Path) -> Path:
    # Tauri v2 `createUpdaterArtifacts = true` signs the NSIS installer
    # directly. The `.nsis.zip` shape is only produced by `v1Compatible`.
    return installer_path


def default_updater_signature_path(updater_bundle_path: Path) -> Path:
    return updater_bundle_path.with_name(updater_bundle_path.name + ".sig")


def _decode_minisign_public_key(public_key: str) -> tuple[bytes, bytes]:
    lines = [line.strip() for line in public_key.splitlines() if line.strip()]
    encoded = lines[-1] if lines else ""
    try:
        packet = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("updater public key is not valid minisign base64") from exc
    if len(packet) != 42 or packet[:2] not in {b"Ed", b"ED"}:
        # Tauri's signer writes `<key>.pub` as Base64 around the complete
        # two-line minisign public-key text. Tauri config consumes that outer
        # value, so the release verifier must accept the same representation.
        try:
            wrapped_text = packet.decode("utf-8")
            wrapped_lines = [
                line.strip() for line in wrapped_text.splitlines() if line.strip()
            ]
            packet = base64.b64decode(wrapped_lines[-1], validate=True)
        except (UnicodeDecodeError, IndexError, binascii.Error, ValueError) as exc:
            raise ValueError("updater public key is not a supported minisign key") from exc
    if len(packet) != 42 or packet[:2] not in {b"Ed", b"ED"}:
        raise ValueError("updater public key is not a supported minisign key")
    return packet[2:10], packet[10:42]


def _decode_minisign_signature(signature_text: str) -> tuple[bytes, bytes, str, bytes]:
    lines = [line.strip() for line in signature_text.splitlines() if line.strip()]
    if len(lines) == 1:
        # Tauri's signer emits `.sig` as Base64 around the complete four-line
        # minisign signature, mirroring its updater public-key representation.
        try:
            decoded = base64.b64decode(lines[0], validate=True).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
            raise ValueError(
                "updater signature is not a four-line minisign signature"
            ) from exc
        lines = [line.strip() for line in decoded.splitlines() if line.strip()]
    if len(lines) != 4 or not lines[2].startswith("trusted comment: "):
        raise ValueError("updater signature is not a four-line minisign signature")
    try:
        signature_packet = base64.b64decode(lines[1], validate=True)
        global_signature = base64.b64decode(lines[3], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("updater signature contains invalid minisign base64") from exc
    if (
        len(signature_packet) != 74
        or signature_packet[:2] != b"ED"
        or len(global_signature) != 64
    ):
        raise ValueError("updater signature must use minisign prehashed Ed25519")
    return (
        signature_packet[2:10],
        signature_packet[10:74],
        lines[2][len("trusted comment: ") :],
        global_signature,
    )


def verify_updater_signature(
    bundle_path: Path,
    signature_path: Path,
    public_key: str,
) -> list[str]:
    """Verify the exact minisign contract used by the Tauri v2 updater."""
    if not bundle_path.is_file():
        return [f"updater bundle is missing: {bundle_path}"]
    if not signature_path.is_file():
        return [f"updater signature is missing: {signature_path}"]
    try:
        public_key_id, raw_public_key = _decode_minisign_public_key(public_key)
        signature_key_id, signature, trusted_comment, global_signature = (
            _decode_minisign_signature(signature_path.read_text(encoding="utf-8-sig"))
        )
    except (OSError, UnicodeError, ValueError) as exc:
        return [f"updater minisign signature is invalid: {exc}"]
    if public_key_id != signature_key_id:
        return ["updater minisign signature key id does not match the public key"]
    verifier = Ed25519PublicKey.from_public_bytes(raw_public_key)
    digest = hashlib.blake2b(bundle_path.read_bytes(), digest_size=64).digest()
    try:
        verifier.verify(signature, digest)
        verifier.verify(global_signature, signature + trusted_comment.encode("utf-8"))
    except InvalidSignature:
        return ["updater minisign signature verification failed"]
    return []


def _pe_has_certificate_table(path: Path) -> bool | None:
    """Return whether a PE file declares an Authenticode certificate table."""
    try:
        with path.open("rb") as handle:
            if handle.read(2) != b"MZ":
                return None
            handle.seek(0x3C)
            pe_offset_raw = handle.read(4)
            if len(pe_offset_raw) != 4:
                return None
            pe_offset = struct.unpack("<I", pe_offset_raw)[0]
            handle.seek(pe_offset)
            if handle.read(4) != b"PE\0\0":
                return None
            handle.seek(pe_offset + 24)
            magic_raw = handle.read(2)
            if len(magic_raw) != 2:
                return None
            magic = struct.unpack("<H", magic_raw)[0]
            data_directory_offset = {0x10B: 96, 0x20B: 112}.get(magic)
            if data_directory_offset is None:
                return None
            handle.seek(pe_offset + 24 + data_directory_offset + (4 * 8))
            security_entry = handle.read(8)
            if len(security_entry) != 8:
                return None
            certificate_offset, certificate_size = struct.unpack("<II", security_entry)
            return certificate_offset > 0 and certificate_size > 0
    except OSError:
        return None


def _signature_status(path: Path) -> dict[str, str | None]:
    if sys.platform != "win32" or not path.exists() or path.suffix.lower() != ".exe":
        return {"status": None, "subject": None, "message": None}

    has_certificate = _pe_has_certificate_table(path)
    if has_certificate is False:
        return {
            "status": "NotSigned",
            "subject": None,
            "message": "PE certificate table is empty.",
        }
    if has_certificate is None:
        return {
            "status": "CHECK_FAILED",
            "subject": None,
            "message": "Unable to inspect the PE certificate table.",
        }

    script = r"""
Import-Module Microsoft.PowerShell.Security -ErrorAction Stop
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$p = $env:SUPEIYIN_SIGNATURE_FILE
$s = Microsoft.PowerShell.Security\Get-AuthenticodeSignature -LiteralPath $p
$subject = $null
if ($s.SignerCertificate) { $subject = $s.SignerCertificate.Subject }
[pscustomobject]@{
  Status = $s.Status.ToString()
  Subject = $subject
  Message = $s.StatusMessage
} | ConvertTo-Json -Compress
"""
    try:
        powershell = (
            Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
            / "System32"
            / "WindowsPowerShell"
            / "v1.0"
            / "powershell.exe"
        )
        powershell_modules = powershell.parent / "Modules"
        signature_environment = {
            **os.environ,
            "PSModulePath": str(powershell_modules),
            # Windows preserves Unicode environment values across console code pages.
            "SUPEIYIN_SIGNATURE_FILE": str(path),
        }
        completed = subprocess.run(
            [str(powershell), "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            encoding="utf-8",
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=signature_environment,
        )
    except Exception as exc:  # pragma: no cover - defensive around host PowerShell
        return {"status": "CHECK_FAILED", "subject": None, "message": str(exc)}
    if completed.returncode != 0:
        return {
            "status": "CHECK_FAILED",
            "subject": None,
            "message": completed.stderr.strip() or completed.stdout.strip(),
        }
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return {"status": "CHECK_FAILED", "subject": None, "message": completed.stdout.strip()}
    return {
        "status": payload.get("Status"),
        "subject": payload.get("Subject"),
        "message": payload.get("Message"),
    }


def inspect_artifact(label: str, path: Path, *, include_signature: bool = True) -> ArtifactRecord:
    if not path.exists():
        return ArtifactRecord(label=label, path=str(path), exists=False)
    signature = _signature_status(path) if include_signature else {}
    return ArtifactRecord(
        label=label,
        path=str(path),
        exists=True,
        size_bytes=path.stat().st_size,
        sha256=sha256_file(path),
        signature_status=signature.get("status"),
        signature_subject=signature.get("subject"),
        signature_message=signature.get("message"),
    )


def verify_resource_manifest(
    root: Path,
    manifest_path: Path,
) -> tuple[list[ArtifactRecord], list[str]]:
    failures: list[str] = []
    artifacts: list[ArtifactRecord] = []
    if not manifest_path.exists():
        return artifacts, [f"resource manifest is missing: {manifest_path}"]

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        return artifacts, [f"resource manifest is invalid JSON: {exc}"]

    resources = manifest.get("resources")
    if not isinstance(resources, list):
        return artifacts, ["resource manifest field 'resources' must be a list"]

    for index, resource in enumerate(resources, start=1):
        if not isinstance(resource, dict):
            failures.append(f"resource #{index} must be an object")
            continue
        name = str(resource.get("name") or f"resource-{index}")
        source_path = resource.get("source_path")
        bundle_path = resource.get("bundle_path")
        if source_path:
            path = Path(str(source_path))
        elif bundle_path:
            path = root / "src-tauri" / str(bundle_path)
        else:
            failures.append(f"resource {name!r} misses source_path/bundle_path")
            continue

        artifact = inspect_artifact(f"resource:{name}", path)
        artifacts.append(artifact)
        if not artifact.exists:
            failures.append(f"resource {name!r} is missing: {path}")
            continue

        expected_size = resource.get("size_bytes")
        if expected_size is not None and artifact.size_bytes != int(expected_size):
            failures.append(
                f"resource {name!r} size {artifact.size_bytes} != manifest {expected_size}"
            )
        expected_hash = str(resource.get("sha256") or "").lower()
        if not expected_hash:
            failures.append(f"resource {name!r} misses sha256")
        elif artifact.sha256 != expected_hash:
            failures.append(
                f"resource {name!r} sha256 {artifact.sha256} != manifest {expected_hash}"
            )

    return artifacts, failures


def verify_sbom(path: Path, *, version: str) -> tuple[ArtifactRecord, list[str]]:
    artifact = inspect_artifact("sbom", path, include_signature=False)
    if not artifact.exists:
        return artifact, [f"SBOM is missing: {path}"]
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        return artifact, [f"SBOM is invalid JSON: {exc}"]

    failures: list[str] = []
    if payload.get("bomFormat") != "CycloneDX":
        failures.append(f"SBOM format {payload.get('bomFormat')!r} != 'CycloneDX'")
    if payload.get("specVersion") != "1.5":
        failures.append(f"SBOM spec version {payload.get('specVersion')!r} != '1.5'")
    component_version = (
        payload.get("metadata", {}).get("component", {}).get("version")
        if isinstance(payload.get("metadata"), dict)
        else None
    )
    if str(component_version) != version:
        failures.append(
            f"SBOM component version {component_version!r} != release version {version!r}"
        )
    if not isinstance(payload.get("components"), list):
        failures.append("SBOM components must be a list")
    return artifact, failures


def build_release_report(
    *,
    root: Path,
    installer_path: Path | None = None,
    app_path: Path | None = None,
    sidecar_path: Path | None = None,
    guardian_path: Path | None = None,
    manifest_path: Path | None = None,
    sbom_path: Path | None = None,
    updater_bundle_path: Path | None = None,
    updater_signature_path: Path | None = None,
    updater_public_key: str | None = None,
    require_signatures: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    version_manifest = json.loads((root / "version.json").read_text(encoding="utf-8-sig"))
    version = str(version_manifest["version"])
    manifest_path = manifest_path or root / "src-tauri" / "resources" / "resource-manifest.json"
    sbom_path = sbom_path or root / "docs" / "releases" / version / "sbom.cdx.json"
    installer_path = installer_path or default_installer_path(root, version)
    app_path = app_path or default_app_path(root)
    sidecar_path = sidecar_path or default_sidecar_path(root)
    guardian_path = guardian_path or default_guardian_path(root)
    updater_bundle_path = updater_bundle_path or default_updater_bundle_path(
        installer_path
    )
    updater_signature_path = (
        updater_signature_path
        or default_updater_signature_path(updater_bundle_path)
    )

    failures: list[str] = []
    warnings: list[str] = []
    artifacts: list[ArtifactRecord] = []

    installer = inspect_artifact("installer", installer_path)
    artifacts.append(installer)
    if not installer.exists:
        failures.append(f"installer is missing: {installer_path}")
    else:
        if version not in installer_path.name:
            failures.append(
                f"installer filename does not include version {version}: "
                f"{installer_path.name}"
            )
        if installer.size_bytes is not None and installer.size_bytes < 10_000_000:
            failures.append(f"installer is unexpectedly small: {installer.size_bytes} bytes")

    sidecar = inspect_artifact("sidecar", sidecar_path)
    artifacts.append(sidecar)
    if not sidecar.exists:
        failures.append(f"sidecar is missing: {sidecar_path}")
    elif sidecar.size_bytes is not None and sidecar.size_bytes < 10_000_000:
        failures.append(f"sidecar is unexpectedly small: {sidecar.size_bytes} bytes")

    app_executable = inspect_artifact("application", app_path)
    artifacts.append(app_executable)
    if not app_executable.exists:
        failures.append(f"application executable is missing: {app_path}")

    guardian = inspect_artifact("guardian", guardian_path)
    artifacts.append(guardian)
    if not guardian.exists:
        failures.append(f"update guardian is missing: {guardian_path}")

    updater_bundle = inspect_artifact(
        "updater-bundle",
        updater_bundle_path,
        include_signature=False,
    )
    artifacts.append(updater_bundle)
    if require_signatures and not updater_bundle.exists:
        failures.append(f"updater bundle is missing: {updater_bundle_path}")

    updater_signature = inspect_artifact(
        "updater-signature",
        updater_signature_path,
        include_signature=False,
    )
    artifacts.append(updater_signature)
    if require_signatures and (
        not updater_signature.exists
        or updater_signature.size_bytes is None
        or updater_signature.size_bytes <= 0
    ):
        failures.append(f"updater signature is missing or empty: {updater_signature_path}")
    elif require_signatures:
        if not updater_public_key or not updater_public_key.strip():
            failures.append(
                "updater public key is required for cryptographic verification"
            )
        else:
            failures.extend(
                verify_updater_signature(
                    updater_bundle_path,
                    updater_signature_path,
                    updater_public_key,
                )
            )

    manifest_artifacts, manifest_failures = verify_resource_manifest(root, manifest_path)
    artifacts.extend(manifest_artifacts)
    failures.extend(manifest_failures)
    sbom_artifact, sbom_failures = verify_sbom(sbom_path, version=version)
    artifacts.append(sbom_artifact)
    failures.extend(sbom_failures)

    for artifact in artifacts:
        if artifact.signature_status in {None, "Valid"}:
            continue
        message = f"{artifact.label} signature status is {artifact.signature_status}"
        if require_signatures:
            failures.append(message)
        else:
            warnings.append(message)

    report: dict[str, Any] = {
        "version": version,
        "root": str(root),
        "installer": str(installer_path),
        "guardian": str(guardian_path),
        "updater_bundle": str(updater_bundle_path),
        "updater_signature": str(updater_signature_path),
        "resource_manifest": str(manifest_path),
        "sbom": str(sbom_path),
        "require_signatures": require_signatures,
        "artifacts": [asdict(artifact) for artifact in artifacts],
        "warnings": warnings,
        "failures": failures,
    }
    return report, failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify SuPeiYin release artifacts.")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--installer", type=Path)
    parser.add_argument("--app", type=Path)
    parser.add_argument("--sidecar", type=Path)
    parser.add_argument("--guardian", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--sbom", type=Path)
    parser.add_argument("--updater-bundle", type=Path)
    parser.add_argument("--updater-signature", type=Path)
    parser.add_argument("--updater-public-key")
    parser.add_argument("--require-signatures", action="store_true")
    parser.add_argument("--json", action="store_true", dest="emit_json")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    report, failures = build_release_report(
        root=root,
        installer_path=args.installer,
        app_path=args.app,
        sidecar_path=args.sidecar,
        guardian_path=args.guardian,
        manifest_path=args.manifest,
        sbom_path=args.sbom,
        updater_bundle_path=args.updater_bundle,
        updater_signature_path=args.updater_signature,
        updater_public_key=args.updater_public_key,
        require_signatures=args.require_signatures,
    )

    if args.emit_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "RELEASE_ARTIFACTS_FAILED" if failures else "RELEASE_ARTIFACTS_OK"
        print(f"{status} version={report['version']}")
        for artifact in report["artifacts"]:
            exists = "exists" if artifact["exists"] else "missing"
            signature = artifact.get("signature_status") or "n/a"
            print(
                f"- {artifact['label']}: {exists}, size={artifact.get('size_bytes')}, "
                f"sha256={artifact.get('sha256')}, signature={signature}"
            )
        for warning in report["warnings"]:
            print(f"WARNING: {warning}")
        for failure in failures:
            print(f"ERROR: {failure}")

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
