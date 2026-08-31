from __future__ import annotations

import importlib.util
import json
import zipfile
from pathlib import Path

import pytest


def _load_tool():
    root = Path(__file__).resolve().parents[3]
    path = root / "tools" / "build_runtime_pack.py"
    spec = importlib.util.spec_from_file_location("build_runtime_pack", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _relocatable_runtime(root: Path) -> Path:
    runtime = root / "runtime"
    scripts = runtime / "python_env" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_bytes(b"portable-python")
    (runtime / "python_env" / "pyvenv.cfg").write_text(
        "home = C:\\build\\python\nrelocatable = true\n",
        encoding="utf-8",
    )
    package = runtime / "python_env" / "Lib" / "site-packages" / "stable_whisper"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("__version__ = '2.19.1'\n", encoding="utf-8")
    cache = package / "__pycache__"
    cache.mkdir()
    (cache / "ignored.pyc").write_bytes(b"cache")
    return runtime


def test_runtime_pack_builder_emits_deterministic_manifest_entry(tmp_path: Path) -> None:
    tool = _load_tool()
    runtime = _relocatable_runtime(tmp_path)
    archive = tmp_path / "runtime-cpu.zip"

    entry = tool.build_runtime_pack(
        runtime_dir=runtime,
        archive_path=archive,
        profile="cpu_optimized",
        pack_version="3.0.0-r1",
        backend="stable_ts_cpu",
        cuda_enabled=False,
        download_url="https://downloads.example.test/runtime-cpu.zip",
        mirrors=("https://mirror.example.test/runtime-cpu.zip",),
        python_version="3.11.15",
        torch_version="2.11.0+cpu",
        validate_runtime=False,
    )

    assert entry["install_policy"] == "signed_archive"
    assert entry["size_bytes"] == archive.stat().st_size
    assert len(str(entry["sha256"])) == 64
    assert entry["runtime_schema_min"] == 1
    assert entry["runtime_schema_max"] == 1
    with zipfile.ZipFile(archive) as bundle:
        assert "python_env/Scripts/python.exe" in bundle.namelist()
        assert not any("__pycache__" in name for name in bundle.namelist())
        metadata = json.loads(bundle.read("runtime-pack.json").decode("utf-8"))
    assert metadata["profile"] == "cpu_optimized"
    assert metadata["archive_sha256"] is None


def test_runtime_pack_builder_rejects_non_relocatable_virtualenv(tmp_path: Path) -> None:
    tool = _load_tool()
    runtime = _relocatable_runtime(tmp_path)
    (runtime / "python_env" / "pyvenv.cfg").write_text(
        "home = C:\\build\\python\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="relocatable"):
        tool.build_runtime_pack(
            runtime_dir=runtime,
            archive_path=tmp_path / "broken.zip",
            profile="cpu_optimized",
            pack_version="3.0.0-r1",
            backend="stable_ts_cpu",
            cuda_enabled=False,
            download_url="https://downloads.example.test/broken.zip",
            mirrors=("https://mirror.example.test/broken.zip",),
            python_version="3.11.15",
            torch_version="2.11.0+cpu",
            validate_runtime=False,
        )


def test_runtime_pack_builder_requires_an_independent_https_mirror(
    tmp_path: Path,
) -> None:
    tool = _load_tool()
    runtime = _relocatable_runtime(tmp_path)

    with pytest.raises(ValueError, match="independent HTTPS mirror"):
        tool.build_runtime_pack(
            runtime_dir=runtime,
            archive_path=tmp_path / "no-mirror.zip",
            profile="cpu_optimized",
            pack_version="3.0.0-r1",
            backend="stable_ts_cpu",
            cuda_enabled=False,
            download_url="https://downloads.example.test/no-mirror.zip",
            mirrors=(),
            python_version="3.11.15",
            torch_version="2.11.0+cpu",
            validate_runtime=False,
        )

    with pytest.raises(ValueError, match="independent HTTPS mirror"):
        tool.build_runtime_pack(
            runtime_dir=runtime,
            archive_path=tmp_path / "same-origin.zip",
            profile="cpu_optimized",
            pack_version="3.0.0-r1",
            backend="stable_ts_cpu",
            cuda_enabled=False,
            download_url="https://downloads.example.test/same-origin.zip",
            mirrors=("https://downloads.example.test/mirror/same-origin.zip",),
            python_version="3.11.15",
            torch_version="2.11.0+cpu",
            validate_runtime=False,
        )


def test_runtime_pack_manifest_writer_requires_all_release_profiles(tmp_path: Path) -> None:
    tool = _load_tool()
    manifest = tmp_path / "runtime_pack_manifest.json"
    common = {
        "id": "pack",
        "version": "3.0.0-r1",
        "backend": "stable_ts_cpu",
        "install_policy": "signed_archive",
        "download_url": "https://downloads.example.test/pack.zip",
        "mirrors": [],
        "sha256": "a" * 64,
        "size_bytes": 10,
        "unpacked_size_bytes": 20,
        "python_version": "3.11.15",
        "torch_version": "2.11.0+cpu",
        "app_version_min": "3.0.0",
        "app_version_max": "3.0.x",
        "runtime_schema_min": 1,
        "runtime_schema_max": 1,
        "rollback_version": "3.0.0-r0",
        "cuda_enabled": False,
    }

    with pytest.raises(ValueError, match="missing release runtime profile"):
        tool.write_runtime_manifest(
            manifest,
            [{**common, "profile": "cpu_optimized"}],
        )


def test_runtime_pack_manifest_requires_turing_ampere_profile_too(
    tmp_path: Path,
) -> None:
    tool = _load_tool()
    manifest = tmp_path / "runtime_pack_manifest.json"
    common = {
        "id": "pack",
        "version": "3.0.0-r1",
        "backend": "stable_ts_cuda",
        "install_policy": "signed_archive",
        "download_url": "https://downloads.example.test/pack.zip",
        "mirrors": [],
        "sha256": "a" * 64,
        "size_bytes": 10,
        "unpacked_size_bytes": 20,
        "python_version": "3.11.15",
        "torch_version": "2.11.0+cu128",
        "app_version_min": "3.0.0",
        "app_version_max": "3.0.x",
        "runtime_schema_min": 1,
        "runtime_schema_max": 1,
        "rollback_version": "3.0.0-r0",
        "cuda_enabled": True,
    }
    entries = [
        {**common, "profile": "cpu_optimized", "cuda_enabled": False},
        {**common, "profile": "cuda_ada"},
        {**common, "profile": "cuda_blackwell"},
    ]

    with pytest.raises(ValueError, match="modern_cuda"):
        tool.write_runtime_manifest(manifest, entries)


def test_production_runtime_pack_script_cannot_emit_unsigned_ready_set() -> None:
    root = Path(__file__).resolve().parents[3]
    script = (root / "packaging" / "build_runtime_packs.ps1").read_text(
        encoding="utf-8"
    )

    assert "[Parameter(Mandatory = $true)]\n    [string]$SigningKey" in script
    assert "[Parameter(Mandatory = $true)]\n    [string]$SigningKeyId" in script
    assert "[Parameter(Mandatory = $true)]\n    [string]$TrustedKeys" in script
    assert 'if ($SigningKey -or $SigningKeyId)' not in script
    assert '"--signature-only"' in script
    assert '"--trusted-keys", $OutputTrustedKeys' in script


def test_production_runtime_pack_script_verifies_archives_before_ready() -> None:
    root = Path(__file__).resolve().parents[3]
    script = (root / "packaging" / "build_runtime_packs.ps1").read_text(
        encoding="utf-8"
    )

    verifier = 'tools\\verify_runtime_pack_release.py'
    assert verifier in script
    assert script.index(verifier) < script.index("RUNTIME_PACK_SET_READY")
    assert 'if ($LASTEXITCODE -ne 0)' in script[script.index(verifier) :]


def test_production_runtime_pack_script_does_not_return_progress_as_entry_paths() -> None:
    root = Path(__file__).resolve().parents[3]
    script = (root / "packaging" / "build_runtime_packs.ps1").read_text(
        encoding="utf-8"
    )

    assert (
        '& $Command[0] $Command[1..($Command.Length - 1)] | Out-Host'
        in script
    )
