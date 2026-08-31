from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import urlparse


REQUIRED_RELEASE_PROFILES = frozenset(
    {"cpu_optimized", "modern_cuda", "cuda_ada", "cuda_blackwell"}
)
_EXCLUDED_PARTS = frozenset(
    {"__pycache__", ".pytest_cache", "logs", "downloads", "staging", "backups"}
)
_FIXED_ZIP_TIME = (2026, 1, 1, 0, 0, 0)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _runtime_files(runtime_dir: Path) -> list[Path]:
    files: list[Path] = []
    for path in runtime_dir.rglob("*"):
        relative = path.relative_to(runtime_dir)
        if any(part in _EXCLUDED_PARTS for part in relative.parts):
            continue
        if path.is_symlink():
            raise ValueError(f"runtime pack cannot contain a symbolic link: {relative}")
        if not path.is_file() or path.suffix.lower() in {".pyc", ".pyo"}:
            continue
        files.append(path)
    return sorted(files, key=lambda item: item.relative_to(runtime_dir).as_posix())


def _require_relocatable_venv(runtime_dir: Path) -> None:
    python = runtime_dir / "python_env" / "Scripts" / "python.exe"
    if not python.is_file():
        raise FileNotFoundError(f"runtime pack has no Windows runtime Python: {python}")
    configuration = runtime_dir / "python_env" / "pyvenv.cfg"
    if not configuration.is_file():
        raise ValueError("runtime pack has no pyvenv.cfg relocatability declaration")
    values: dict[str, str] = {}
    for line in configuration.read_text(encoding="utf-8-sig").splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key.strip().lower()] = value.strip().lower()
    if values.get("relocatable") not in {"1", "true", "yes"}:
        raise ValueError(
            "runtime virtualenv is not relocatable; create it with "
            "`uv venv --relocatable` before packaging"
        )


def _probe_runtime(runtime_dir: Path) -> dict[str, str]:
    python = runtime_dir / "python_env" / "Scripts" / "python.exe"
    script = (
        "import json,sys,torch,stable_whisper;"
        "print(json.dumps({"
        "'python':sys.version.split()[0],"
        "'torch':torch.__version__,"
        "'stable_ts':getattr(stable_whisper,'__version__','unknown'),"
        "'torch_cuda':getattr(torch.version,'cuda',None)"
        "}))"
    )
    environment = os.environ.copy()
    environment.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})
    completed = subprocess.run(
        [str(python), "-I", "-c", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
        env=environment,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "runtime health probe failed: "
            f"{completed.stderr.strip() or completed.stdout.strip()}"
        )
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    if not isinstance(payload, dict):
        raise RuntimeError("runtime health probe returned no metadata")
    return {str(key): str(value) for key, value in payload.items() if value is not None}


def _validate_https_urls(download_url: str, mirrors: Iterable[str]) -> tuple[str, ...]:
    urls = (str(download_url), *(str(item) for item in mirrors))
    if any(not url.lower().startswith("https://") for url in urls):
        raise ValueError("runtime pack download URL and mirrors must use HTTPS")
    parsed = [urlparse(url) for url in urls]
    if any(not item.hostname for item in parsed):
        raise ValueError("runtime pack download URL and mirrors must have a host")
    mirror_urls = tuple(urls[1:])
    primary_host = str(parsed[0].hostname or "").lower()
    mirror_hosts = {
        str(item.hostname or "").lower()
        for item in parsed[1:]
        if str(item.hostname or "").lower() != primary_host
    }
    if not mirror_urls or not mirror_hosts:
        raise ValueError("runtime pack requires an independent HTTPS mirror")
    return mirror_urls


def build_runtime_pack(
    *,
    runtime_dir: Path,
    archive_path: Path,
    profile: str,
    pack_version: str,
    backend: str,
    cuda_enabled: bool,
    download_url: str,
    mirrors: Sequence[str],
    python_version: str,
    torch_version: str,
    validate_runtime: bool = True,
    minimum_driver_version: str | None = None,
    min_compute_capability: str | None = None,
    max_compute_capability: str | None = None,
    app_version_min: str = "3.0.0",
    app_version_max: str = "3.0.x",
    rollback_version: str = "3.0.0-r0",
) -> dict[str, object]:
    """Build one immutable, relocatable runtime archive and manifest entry."""

    runtime_dir = Path(runtime_dir).resolve()
    archive_path = Path(archive_path).resolve()
    mirrors = _validate_https_urls(download_url, mirrors)
    if profile not in REQUIRED_RELEASE_PROFILES:
        raise ValueError(f"unsupported release runtime profile: {profile}")
    if cuda_enabled and not str(minimum_driver_version or "").strip():
        raise ValueError("CUDA runtime packs require minimum_driver_version")
    _require_relocatable_venv(runtime_dir)
    probe = _probe_runtime(runtime_dir) if validate_runtime else {}
    if probe:
        if probe.get("python") != python_version:
            raise ValueError(
                f"runtime Python version {probe.get('python')} != declared {python_version}"
            )
        if probe.get("torch") != torch_version:
            raise ValueError(
                f"runtime torch version {probe.get('torch')} != declared {torch_version}"
            )
    files = _runtime_files(runtime_dir)
    if not files:
        raise ValueError("runtime pack contains no files")
    metadata: dict[str, object] = {
        "schema_version": 1,
        "profile": profile,
        "version": pack_version,
        "backend": backend,
        "python_version": python_version,
        "torch_version": torch_version,
        "stable_ts_version": probe.get("stable_ts", "2.19.1"),
        "cuda_enabled": bool(cuda_enabled),
        "minimum_driver_version": minimum_driver_version,
        "archive_sha256": None,
    }
    metadata_bytes = (
        json.dumps(metadata, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = archive_path.with_suffix(archive_path.suffix + ".part")
    with zipfile.ZipFile(
        temporary,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=6,
        allowZip64=True,
    ) as archive:
        for path in files:
            relative = path.relative_to(runtime_dir).as_posix()
            info = zipfile.ZipInfo(relative, date_time=_FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, path.read_bytes(), compresslevel=6)
        metadata_info = zipfile.ZipInfo("runtime-pack.json", date_time=_FIXED_ZIP_TIME)
        metadata_info.compress_type = zipfile.ZIP_DEFLATED
        metadata_info.external_attr = 0o100644 << 16
        archive.writestr(metadata_info, metadata_bytes, compresslevel=6)
    os.replace(temporary, archive_path)
    unpacked_size = sum(path.stat().st_size for path in files) + len(metadata_bytes)
    entry: dict[str, object] = {
        "id": f"supeiyin-{profile}-{pack_version}",
        "version": pack_version,
        "profile": profile,
        "backend": backend,
        "install_policy": "signed_archive",
        "download_url": download_url,
        "mirrors": list(mirrors),
        "sha256": _sha256(archive_path),
        "size_bytes": archive_path.stat().st_size,
        "unpacked_size_bytes": unpacked_size,
        "python_version": python_version,
        "torch_version": torch_version,
        "app_version_min": app_version_min,
        "app_version_max": app_version_max,
        "runtime_schema_min": 1,
        "runtime_schema_max": 1,
        "rollback_version": rollback_version,
        "cuda_enabled": bool(cuda_enabled),
        "fallback_profile": "cpu_optimized",
        "minimum_driver_version": minimum_driver_version or "",
        "min_compute_capability": min_compute_capability or "",
        "max_compute_capability": max_compute_capability or "",
        "verification": "runtime_health_and_archive_signature",
    }
    return entry


def write_runtime_manifest(
    path: Path,
    entries: Sequence[dict[str, object]],
) -> dict[str, object]:
    profiles = {str(entry.get("profile") or "") for entry in entries}
    missing = sorted(REQUIRED_RELEASE_PROFILES - profiles)
    if missing:
        raise ValueError(f"missing release runtime profile: {missing[0]}")
    duplicates = len(entries) != len(profiles)
    if duplicates:
        raise ValueError("runtime manifest contains duplicate profiles")
    payload: dict[str, object] = {
        "schema_version": 2,
        "runtime_schema": 1,
        "manifest_id": "supeiyin-alignment-runtime-packs",
        "generated_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
        "packs": sorted(entries, key=lambda item: str(item["profile"])),
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload


def _read_entries(paths: Sequence[Path]) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for path in paths:
        payload: Any = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(payload, dict):
            raise ValueError(f"runtime entry must be an object: {path}")
        entries.append(dict(payload))
    return entries


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build deterministic relocatable SuPeiYin subtitle runtime packs."
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    pack = subcommands.add_parser("pack")
    pack.add_argument("--runtime-dir", type=Path, required=True)
    pack.add_argument("--archive", type=Path, required=True)
    pack.add_argument("--entry", type=Path, required=True)
    pack.add_argument("--profile", choices=sorted(REQUIRED_RELEASE_PROFILES), required=True)
    pack.add_argument("--version", required=True)
    pack.add_argument("--backend", required=True)
    pack.add_argument("--download-url", required=True)
    pack.add_argument("--mirror", action="append", default=[])
    pack.add_argument("--python-version", required=True)
    pack.add_argument("--torch-version", required=True)
    pack.add_argument("--cuda", action="store_true")
    pack.add_argument("--minimum-driver-version")
    pack.add_argument("--min-compute-capability")
    pack.add_argument("--max-compute-capability")
    manifest = subcommands.add_parser("manifest")
    manifest.add_argument("--output", type=Path, required=True)
    manifest.add_argument("--entry", type=Path, action="append", required=True)
    args = parser.parse_args()
    if args.command == "pack":
        entry = build_runtime_pack(
            runtime_dir=args.runtime_dir,
            archive_path=args.archive,
            profile=args.profile,
            pack_version=args.version,
            backend=args.backend,
            cuda_enabled=args.cuda,
            download_url=args.download_url,
            mirrors=tuple(args.mirror),
            python_version=args.python_version,
            torch_version=args.torch_version,
            minimum_driver_version=args.minimum_driver_version,
            min_compute_capability=args.min_compute_capability,
            max_compute_capability=args.max_compute_capability,
        )
        args.entry.parent.mkdir(parents=True, exist_ok=True)
        args.entry.write_text(
            json.dumps(entry, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"RUNTIME_PACK_READY archive={args.archive} entry={args.entry}")
        return 0
    write_runtime_manifest(args.output, _read_entries(args.entry))
    print(f"RUNTIME_MANIFEST_READY path={args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
