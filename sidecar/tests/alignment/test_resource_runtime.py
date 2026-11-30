from __future__ import annotations

import base64
import hashlib
import io
import json
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import local_subtitle_aligner.runtime as resource_runtime


def _write_signed_runtime_manifest(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    payload = {
        "schema_version": 2,
        "manifest_id": "runtime-test",
        "runtime_schema": 1,
        "packs": [
            {
                "id": "cpu-pack",
                "version": "1",
                "profile": "cpu_optimized",
                "backend": "stable_ts_cpu",
                "install_policy": "signed_archive",
                "fallback_profile": "cpu_optimized",
                "cuda_enabled": False,
                "download_url": "https://downloads.example.test/cpu-pack.zip",
                "mirrors": ["https://mirror.example.test/cpu-pack.zip"],
                "size_bytes": 12345,
                "unpacked_size_bytes": 54321,
                "sha256": "a" * 64,
                "python_version": "3.11.15",
                "torch_version": "2.13.0+cpu",
                "app_version_min": "3.0.0",
                "app_version_max": "3.0.x",
                "runtime_schema_min": 1,
                "runtime_schema_max": 1,
                "rollback_version": "cpu-pack-v0",
            }
        ],
    }
    path = tmp_path / "runtime-pack-manifest.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    signature = private_key.sign(resource_runtime.canonical_manifest_bytes(payload))
    path.with_name(path.name + ".sig").write_text(
        json.dumps(
            {
                "algorithm": "ed25519",
                "key_id": "test-key",
                "signature": base64.b64encode(signature).decode("ascii"),
            }
        ),
        encoding="utf-8",
    )
    return path, {"test-key": base64.b64encode(public_key).decode("ascii")}


def test_runtime_pack_manifest_requires_and_verifies_ed25519_signature(tmp_path) -> None:
    path, trusted_keys = _write_signed_runtime_manifest(tmp_path)

    packs = resource_runtime.load_runtime_packs(
        path,
        require_signature=True,
        trusted_keys=trusted_keys,
        strict_delivery=True,
    )

    assert packs["cpu_optimized"]["id"] == "cpu-pack"


def test_stable_build_identity_requires_runtime_manifest_signature(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.delenv("INKFORGE_RUNTIME_REQUIRE_SIGNATURE", raising=False)
    monkeypatch.delenv("SUPEIYIN_BUILD_CHANNEL", raising=False)
    monkeypatch.setattr(
        "supeiyin.build_identity.current_build_identity",
        lambda: SimpleNamespace(build_channel="stable"),
    )

    manifest = tmp_path / "unsigned-runtime.json"
    manifest.write_text(
        json.dumps({"schema_version": 2, "runtime_schema": 1, "packs": []}),
        encoding="utf-8",
    )

    with pytest.raises(resource_runtime.RuntimePackManifestError, match="signature is missing"):
        resource_runtime.load_runtime_packs(manifest)


def test_runtime_pack_rejects_incompatible_app_schema_and_driver() -> None:
    base = {
        "profile": "modern_cuda",
        "cuda_enabled": True,
        "app_version_min": "3.0.0",
        "app_version_max": "3.0.x",
        "runtime_schema_min": 1,
        "runtime_schema_max": 1,
        "minimum_driver_version": "570.00",
    }

    resource_runtime.ensure_runtime_pack_compatible(
        base,
        app_version="3.0.7",
        runtime_schema=1,
        driver_version="571.12",
    )
    with pytest.raises(resource_runtime.RuntimePackManifestError, match="app version"):
        resource_runtime.ensure_runtime_pack_compatible(
            base,
            app_version="3.1.0",
            runtime_schema=1,
            driver_version="571.12",
        )
    with pytest.raises(resource_runtime.RuntimePackManifestError, match="runtime schema"):
        resource_runtime.ensure_runtime_pack_compatible(
            base,
            app_version="3.0.7",
            runtime_schema=2,
            driver_version="571.12",
        )
    with pytest.raises(resource_runtime.RuntimePackManifestError, match="NVIDIA driver"):
        resource_runtime.ensure_runtime_pack_compatible(
            base,
            app_version="3.0.7",
            runtime_schema=1,
            driver_version="566.36",
        )


def test_internal_managed_runtime_manifest_has_reproducible_sources_and_no_empty_pack_url() -> None:
    packs = resource_runtime.load_runtime_packs(
        resource_runtime.DEFAULT_RUNTIME_PACK_MANIFEST_PATH,
        require_signature=False,
        strict_delivery=False,
    )

    assert set(packs) >= {
        "cpu_optimized",
        "legacy_pascal_cpu",
        "modern_cuda",
        "cuda_ada",
        "cuda_blackwell",
    }
    assert len({str(pack["id"]) for pack in packs.values()}) == len(packs)
    for profile, pack in packs.items():
        assert pack["install_policy"] == "managed_local", profile
        assert pack["dependency_lock"] == "requirements-local-subtitle-runtime.txt", profile
        assert pack["dependency_lock_sha256"] == resource_runtime.RUNTIME_DEPENDENCY_LOCK_SHA256
        assert pack["cache_policy"] == "resumable_uv_cache", profile
        assert pack["managed_sources"], profile
        assert all(str(url).startswith("https://") for url in pack["managed_sources"]), profile
        assert "download_url" not in pack, profile


def test_managed_runtime_manifest_rejects_duplicate_pack_ids(tmp_path) -> None:
    manifest = tmp_path / "runtime-packs.json"
    cpu = dict(resource_runtime._BUILTIN_RUNTIME_PACKS["cpu_optimized"])
    legacy = dict(resource_runtime._BUILTIN_RUNTIME_PACKS["legacy_pascal_cpu"])
    legacy["id"] = cpu["id"]
    manifest.write_text(
        json.dumps({"schema_version": 2, "packs": [cpu, legacy]}),
        encoding="utf-8",
    )

    with pytest.raises(
        resource_runtime.RuntimePackManifestError,
        match="duplicate runtime pack id",
    ):
        resource_runtime.load_runtime_packs(
            manifest,
            require_signature=False,
            strict_delivery=False,
        )


def test_managed_runtime_dependency_lock_rejects_tampering(tmp_path) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("torch==0\n", encoding="utf-8")

    with pytest.raises(resource_runtime.RuntimePackManifestError, match="integrity"):
        resource_runtime.verify_runtime_dependency_lock(
            requirements,
            resource_runtime._BUILTIN_RUNTIME_PACKS["cpu_optimized"],
        )


def test_managed_runtime_manifest_rejects_empty_download_url_placeholder(tmp_path) -> None:
    manifest = tmp_path / "runtime-packs.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 2,
                "packs": [
                    {
                        **resource_runtime._BUILTIN_RUNTIME_PACKS["cpu_optimized"],
                        "download_url": "",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(resource_runtime.RuntimePackManifestError, match="empty download_url"):
        resource_runtime.load_runtime_packs(
            manifest,
            require_signature=False,
            strict_delivery=False,
        )


def test_runtime_pack_manifest_rejects_tampering_after_signature(tmp_path) -> None:
    path, trusted_keys = _write_signed_runtime_manifest(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["packs"][0]["torch_version"] = "tampered"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(resource_runtime.RuntimePackManifestError, match="signature"):
        resource_runtime.load_runtime_packs(
            path,
            require_signature=True,
            trusted_keys=trusted_keys,
            strict_delivery=True,
        )


def test_strict_runtime_pack_manifest_rejects_empty_download_identity(tmp_path) -> None:
    path, trusted_keys = _write_signed_runtime_manifest(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["packs"][0]["download_url"] = ""
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    signature = private_key.sign(resource_runtime.canonical_manifest_bytes(payload))
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.with_name(path.name + ".sig").write_text(
        json.dumps(
            {
                "algorithm": "ed25519",
                "key_id": "replacement-key",
                "signature": base64.b64encode(signature).decode("ascii"),
            }
        ),
        encoding="utf-8",
    )
    trusted_keys = {
        "replacement-key": base64.b64encode(public_key).decode("ascii")
    }

    with pytest.raises(resource_runtime.RuntimePackManifestError, match="download_url"):
        resource_runtime.load_runtime_packs(
            path,
            require_signature=True,
            trusted_keys=trusted_keys,
            strict_delivery=True,
        )


def test_strict_cuda_runtime_pack_requires_driver_compatibility(tmp_path) -> None:
    path, trusted_keys = _write_signed_runtime_manifest(tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["packs"][0]["cuda_enabled"] = True
    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    signature = private_key.sign(resource_runtime.canonical_manifest_bytes(payload))
    path.write_text(json.dumps(payload), encoding="utf-8")
    path.with_name(path.name + ".sig").write_text(
        json.dumps(
            {
                "algorithm": "ed25519",
                "key_id": "cuda-key",
                "signature": base64.b64encode(signature).decode("ascii"),
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(resource_runtime.RuntimePackManifestError, match="minimum_driver"):
        resource_runtime.load_runtime_packs(
            path,
            require_signature=True,
            trusted_keys={
                "cuda-key": base64.b64encode(public_key).decode("ascii")
            },
            strict_delivery=True,
        )


def test_signed_runtime_archive_is_health_checked_and_atomically_activated(
    tmp_path,
    monkeypatch,
) -> None:
    archive_path = tmp_path / "runtime-pack.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("python_env/Scripts/python.exe", b"portable-runtime")
    pack = {
        "id": "cpu-pack",
        "version": "1",
        "profile": "cpu_optimized",
        "backend": "stable_ts_cpu",
        "install_policy": "signed_archive",
        "download_url": "https://downloads.example.test/cpu-pack.zip",
        "mirrors": [],
        "sha256": hashlib.sha256(archive_path.read_bytes()).hexdigest(),
        "size_bytes": archive_path.stat().st_size,
        "unpacked_size_bytes": 1024,
        "cuda_enabled": False,
        "_manifest_signature_verified": True,
    }
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("stable-ts\n", encoding="utf-8")
    manager = resource_runtime.ResourceManager(runtime_dir=tmp_path / "runtime")
    monkeypatch.setattr(manager, "runtime_pack", lambda _profile: dict(pack))
    monkeypatch.setattr(
        manager,
        "download_runtime_pack",
        lambda _pack, _progress=None: archive_path,
    )
    monkeypatch.setattr(
        resource_runtime,
        "_prepare_runtime_python",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("managed installer must not run for a signed archive")
        ),
    )
    monkeypatch.setattr(
        resource_runtime.ResourceManager,
        "alignment_runtime_health",
        lambda current, **_kwargs: resource_runtime.RuntimeHealth(
            current.runtime_python_path().is_file(),
            "runtime ok" if current.runtime_python_path().is_file() else "missing",
        ),
    )

    result = manager.install_alignment_runtime(
        requirements_path=requirements,
        require_cuda=False,
    )

    assert result.read_bytes() == b"portable-runtime"
    marker = json.loads(
        (manager.runtime_dir / "active-runtime.json").read_text(encoding="utf-8")
    )
    assert marker["runtime_pack"]["id"] == "cpu-pack"


def test_runtime_archive_rejects_path_traversal(tmp_path) -> None:
    archive_path = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("../outside.txt", b"unsafe")

    with pytest.raises(resource_runtime.RuntimePackManifestError, match="unsafe path"):
        resource_runtime.ResourceManager.extract_runtime_pack(
            archive_path,
            tmp_path / "staging",
            maximum_unpacked_bytes=1024,
        )

    assert not (tmp_path / "outside.txt").exists()


def test_runtime_archive_rejects_symbolic_links(tmp_path) -> None:
    archive_path = tmp_path / "unsafe-link.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        link = zipfile.ZipInfo("python_env/Scripts/python.exe")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        archive.writestr(link, "../../outside.exe")

    with pytest.raises(resource_runtime.RuntimePackManifestError, match="symbolic link"):
        resource_runtime.ResourceManager.extract_runtime_pack(
            archive_path,
            tmp_path / "staging",
            maximum_unpacked_bytes=1024,
        )


def test_resource_download_resumes_a_verified_partial_file(tmp_path, monkeypatch) -> None:
    content = (b"signed-runtime-pack-" * 128) + b"end"
    digest = hashlib.sha256(content).hexdigest()
    manifest = tmp_path / "resources.json"
    manifest.write_text(
        json.dumps(
            {
                "resources": [
                    {
                        "id": "runtime-pack",
                        "label": "Runtime pack",
                        "version": "1",
                        "url": "https://primary.invalid/runtime-pack.bin",
                        "mirrors": ["https://mirror.invalid/runtime-pack.bin"],
                        "sha256": digest,
                        "size_bytes": len(content),
                        "relative_path": "packs/runtime-pack.bin",
                        "required": True,
                        "allow_mutable_mirrors": False,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    manager = resource_runtime.ResourceManager(
        manifest_path=manifest,
        runtime_dir=tmp_path / "runtime",
    )
    target = manager.runtime_dir / "packs" / "runtime-pack.bin"
    partial = target.with_suffix(".bin.part")
    partial.parent.mkdir(parents=True)
    partial.write_bytes(content[:731])
    seen_ranges: list[str | None] = []

    class Response(io.BytesIO):
        status = 206
        headers = {
            "Content-Length": str(len(content) - 731),
            "Content-Range": f"bytes 731-{len(content) - 1}/{len(content)}",
        }

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    def fake_urlopen(request, timeout):
        assert timeout == 30
        seen_ranges.append(request.get_header("Range"))
        return Response(content[731:])

    monkeypatch.setattr(resource_runtime.urllib.request, "urlopen", fake_urlopen)

    status = manager.download_resource("runtime-pack")

    assert seen_ranges == ["bytes=731-"]
    assert status.state == "available"
    assert target.read_bytes() == content
    assert not partial.exists()


def test_resource_download_restarts_when_server_ignores_range(tmp_path, monkeypatch) -> None:
    content = b"complete-pack" * 256
    manifest = tmp_path / "resources.json"
    manifest.write_text(
        json.dumps(
            {
                "resources": [
                    {
                        "id": "runtime-pack",
                        "label": "Runtime pack",
                        "version": "1",
                        "url": "https://primary.invalid/runtime-pack.bin",
                        "sha256": hashlib.sha256(content).hexdigest(),
                        "size_bytes": len(content),
                        "relative_path": "packs/runtime-pack.bin",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    manager = resource_runtime.ResourceManager(
        manifest_path=manifest,
        runtime_dir=tmp_path / "runtime",
    )
    target = manager.runtime_dir / "packs" / "runtime-pack.bin"
    partial = target.with_suffix(".bin.part")
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"obsolete-partial")

    class Response(io.BytesIO):
        status = 200
        headers = {"Content-Length": str(len(content))}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    monkeypatch.setattr(
        resource_runtime.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: Response(content),
    )

    manager.download_resource("runtime-pack")

    assert target.read_bytes() == content


def test_concurrent_runtime_installers_share_one_atomic_install(
    tmp_path,
    monkeypatch,
) -> None:
    runtime_dir = tmp_path / "runtime"
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("stable-ts\n", encoding="utf-8")
    active_installs = 0
    max_active_installs = 0
    install_count = 0
    counter_lock = threading.Lock()

    def fake_health(manager, **_kwargs):
        ready = manager.runtime_python_path().is_file()
        return resource_runtime.RuntimeHealth(ready, "runtime ok" if ready else "missing")

    def fake_install(manager, *_args, **_kwargs):
        nonlocal active_installs, max_active_installs, install_count
        with counter_lock:
            active_installs += 1
            install_count += 1
            max_active_installs = max(max_active_installs, active_installs)
        time.sleep(0.1)
        python = manager.runtime_python_path()
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text("ready", encoding="utf-8")
        with counter_lock:
            active_installs -= 1
        return python

    monkeypatch.setattr(
        resource_runtime,
        "_prepare_runtime_python",
        lambda *_args, **_kwargs: tmp_path / "managed-python.exe",
    )
    monkeypatch.setattr(
        resource_runtime.ResourceManager,
        "alignment_runtime_health",
        fake_health,
    )
    monkeypatch.setattr(
        resource_runtime.ResourceManager,
        "_install_alignment_runtime_in_place",
        fake_install,
    )
    manager = resource_runtime.ResourceManager(runtime_dir=runtime_dir)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(
                lambda _index: manager.install_alignment_runtime(requirements),
                range(2),
            )
        )

    assert results == [manager.runtime_python_path(), manager.runtime_python_path()]
    assert install_count == 1
    assert max_active_installs == 1


def test_install_alignment_runtime_rebuilds_broken_existing_python(tmp_path, monkeypatch) -> None:
    runtime_dir = tmp_path / "runtime"
    venv_dir = runtime_dir / "python_env"
    scripts_dir = venv_dir / "Scripts"
    runtime_python = scripts_dir / "python.exe"
    marker = venv_dir / "old-cache-marker.txt"
    scripts_dir.mkdir(parents=True)
    runtime_python.write_text("broken", encoding="utf-8")
    marker.write_text("old", encoding="utf-8")
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("stable-ts\n", encoding="utf-8")
    install_labels: list[str] = []

    def fake_run_install_step(command, _progress, label, **_kwargs):
        install_labels.append(label)
        if label == "创建运行环境":
            staged_python = Path(command[-1]) / "Scripts" / "python.exe"
            staged_python.parent.mkdir(parents=True, exist_ok=True)
            staged_python.write_text("rebuilt", encoding="utf-8")

    monkeypatch.setattr(resource_runtime, "_uv_command", lambda: None, raising=False)
    monkeypatch.setattr(resource_runtime, "_nvidia_compute_capability", lambda: None)
    monkeypatch.setattr(resource_runtime, "_host_python_command", lambda: ["host-python"])
    monkeypatch.setattr(resource_runtime, "_python_can_start", lambda _path: False)
    monkeypatch.setattr(
        resource_runtime,
        "_runtime_pip_available",
        lambda _path: True,
        raising=False,
    )
    monkeypatch.setattr(resource_runtime, "_run_install_step", fake_run_install_step)
    health_calls = 0

    def fake_health(_self, **_kwargs):
        nonlocal health_calls
        health_calls += 1
        return resource_runtime.RuntimeHealth(health_calls > 1, "runtime ok")

    monkeypatch.setattr(resource_runtime.ResourceManager, "alignment_runtime_health", fake_health)
    manager = resource_runtime.ResourceManager(runtime_dir=runtime_dir)

    manager.install_alignment_runtime(requirements_path=requirements)

    assert install_labels[:5] == [
        "创建运行环境",
        "更新 pip",
        "固定基础依赖",
        "安装内置字幕对齐组件",
        "安装字幕依赖",
    ]
    assert runtime_python.read_text(encoding="utf-8") == "rebuilt"
    backups = list((runtime_dir / "backups").glob("python_env-*"))
    assert backups
    assert (backups[0] / "old-cache-marker.txt").read_text(encoding="utf-8") == "old"


def test_runtime_install_falls_back_to_cpu_when_preferred_cuda_fails(
    tmp_path,
    monkeypatch,
) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("stable-ts\n", encoding="utf-8")
    manager = resource_runtime.ResourceManager(runtime_dir=tmp_path / "runtime")
    calls: list[tuple[bool, str, str | None]] = []

    monkeypatch.setattr(resource_runtime, "runtime_profile", lambda: "modern_cuda")

    def fake_install(
        _requirements,
        _progress,
        *,
        cuda_requested,
        selected_profile,
        fallback_reason=None,
    ):
        calls.append((cuda_requested, selected_profile, fallback_reason))
        if cuda_requested:
            raise RuntimeError("OSError: [WinError 1114] c10.dll")
        result = manager.runtime_python_path()
        result.parent.mkdir(parents=True, exist_ok=True)
        result.write_text("cpu-runtime", encoding="utf-8")
        return result

    monkeypatch.setattr(manager, "_install_alignment_runtime_exclusive", fake_install)

    result = manager.install_alignment_runtime(
        requirements,
        prefer_cuda=True,
        allow_cpu_fallback=True,
    )

    assert result.read_text(encoding="utf-8") == "cpu-runtime"
    assert calls[0] == (True, "modern_cuda", None)
    assert calls[1][0:2] == (False, "cpu_optimized")
    assert "WinError 1114" in str(calls[1][2])


def test_runtime_install_does_not_fallback_when_cpu_fallback_is_disabled(
    tmp_path,
    monkeypatch,
) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("stable-ts\n", encoding="utf-8")
    manager = resource_runtime.ResourceManager(runtime_dir=tmp_path / "runtime")
    calls: list[tuple[bool, str]] = []

    monkeypatch.setattr(resource_runtime, "runtime_profile", lambda: "modern_cuda")

    def fake_install(
        _requirements,
        _progress,
        *,
        cuda_requested,
        selected_profile,
        fallback_reason=None,
    ):
        calls.append((cuda_requested, selected_profile))
        raise RuntimeError("CUDA runtime failed")

    monkeypatch.setattr(manager, "_install_alignment_runtime_exclusive", fake_install)

    with pytest.raises(RuntimeError, match="CUDA runtime failed"):
        manager.install_alignment_runtime(
            requirements,
            prefer_cuda=True,
            allow_cpu_fallback=False,
        )

    assert calls == [(True, "modern_cuda")]


def test_explicit_cpu_install_records_actual_cpu_profile_on_modern_gpu(
    tmp_path, monkeypatch
) -> None:
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("stable-ts==2.19.1\n", encoding="utf-8")
    manager = resource_runtime.ResourceManager(runtime_dir=tmp_path / "runtime")
    calls: list[tuple[bool, str]] = []

    def fake_install(
        _requirements,
        _progress,
        *,
        cuda_requested,
        selected_profile,
        fallback_reason=None,
    ):
        calls.append((cuda_requested, selected_profile))
        return manager.runtime_python_path()

    monkeypatch.setattr(resource_runtime, "runtime_profile", lambda: "cuda_ada")
    monkeypatch.setattr(manager, "_install_alignment_runtime_exclusive", fake_install)

    manager.install_alignment_runtime(requirements, prefer_cuda=False)

    assert calls == [(False, "cpu_optimized")]


def test_create_runtime_venv_falls_back_when_ensurepip_is_blocked(tmp_path, monkeypatch) -> None:
    commands: list[list[str]] = []

    def fake_run(command, _progress, _label, **_kwargs):
        commands.append(command)
        if "--without-pip" not in command:
            raise RuntimeError("ensurepip blocked by security software")
        Path(command[-1], "Scripts").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(resource_runtime, "_run_install_step", fake_run)
    venv = tmp_path / "python_env"
    resource_runtime._create_runtime_venv(
        venv,
        tmp_path / "python.exe",
        None,
        tmp_path / "install.log",
    )

    assert commands[0][-3:] == ["venv", "--copies", str(venv)]
    assert "--without-pip" in commands[1]


def test_managed_uv_environment_uses_resumable_cache_and_bounded_network_retries(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.delenv("UV_HTTP_CONNECT_TIMEOUT", raising=False)
    monkeypatch.delenv("UV_HTTP_TIMEOUT", raising=False)
    monkeypatch.delenv("UV_HTTP_RETRIES", raising=False)

    environment = resource_runtime._uv_runtime_environment(tmp_path / "runtime")

    assert environment["UV_CACHE_DIR"].endswith("uv-cache")
    assert environment["UV_HTTP_CONNECT_TIMEOUT"] == "20"
    assert environment["UV_HTTP_TIMEOUT"] == "120"
    assert environment["UV_HTTP_RETRIES"] == "5"


def test_failed_staged_install_keeps_active_runtime_intact(tmp_path, monkeypatch) -> None:
    runtime_dir = tmp_path / "runtime"
    active_python = runtime_dir / "python_env" / "Scripts" / "python.exe"
    active_python.parent.mkdir(parents=True)
    active_python.write_text("healthy-old", encoding="utf-8")
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("stable-ts\n", encoding="utf-8")

    monkeypatch.setattr(
        resource_runtime.ResourceManager,
        "alignment_runtime_health",
        lambda _self, **_kwargs: resource_runtime.RuntimeHealth(False, "needs install"),
    )
    monkeypatch.setattr(
        resource_runtime,
        "_run_install_step",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("network failed")),
    )
    monkeypatch.setattr(resource_runtime, "_uv_command", lambda: None)
    monkeypatch.setattr(resource_runtime, "_host_python_command", lambda: ["python"])

    manager = resource_runtime.ResourceManager(runtime_dir=runtime_dir)
    with pytest.raises(RuntimeError, match="network failed"):
        manager.install_alignment_runtime(requirements_path=requirements)

    assert active_python.read_text(encoding="utf-8") == "healthy-old"
    assert not (runtime_dir / "active-runtime.json").exists()


def test_retry_keeps_dependency_cache_outside_discarded_staging(tmp_path, monkeypatch):
    root = tmp_path / 'runtime'
    requirements = tmp_path / 'requirements.txt'
    requirements.write_text('test', encoding='utf-8')
    manager = resource_runtime.ResourceManager(runtime_dir=root)
    caches = []
    monkeypatch.setattr(resource_runtime, 'runtime_profile', lambda: 'modern_cuda')
    monkeypatch.setattr(resource_runtime.ResourceManager, 'alignment_runtime_health',
                        lambda *a, **k: resource_runtime.RuntimeHealth(False, 'missing'))
    monkeypatch.setattr(resource_runtime, '_prepare_runtime_python', lambda *a: tmp_path / 'python.exe')
    monkeypatch.setattr(resource_runtime, '_create_runtime_venv', lambda *a: None)

    def interrupted_download(_python, runtime_dir, *args):
        cache = runtime_dir / 'uv-cache'
        cache.mkdir(parents=True, exist_ok=True)
        (cache / 'cached-artifact').write_text('verified download', encoding='utf-8')
        caches.append(cache)
        raise RuntimeError('network interrupted')

    monkeypatch.setattr(resource_runtime, '_install_cuda_torch', interrupted_download)
    for _ in range(2):
        with pytest.raises(RuntimeError, match='network interrupted'):
            manager.install_alignment_runtime(requirements, prefer_cuda=True, allow_cpu_fallback=False)
    assert caches == [root / 'uv-cache'] * 2
    assert (caches[0] / 'cached-artifact').is_file()


def test_alignment_runtime_can_roll_back_last_active_environment(tmp_path) -> None:
    runtime_dir = tmp_path / "runtime"
    active = runtime_dir / "python_env"
    active.mkdir(parents=True)
    (active / "version.txt").write_text("new", encoding="utf-8")
    previous = runtime_dir / "backups" / "python_env-old"
    previous.mkdir(parents=True)
    (previous / "version.txt").write_text("old", encoding="utf-8")
    (runtime_dir / "active-runtime.json").write_text(
        '{"runtime_id":"new","previous_runtime":"'
        + str(previous).replace("\\", "\\\\")
        + '"}',
        encoding="utf-8",
    )

    manager = resource_runtime.ResourceManager(runtime_dir=runtime_dir)
    result = manager.rollback_alignment_runtime()

    assert result == manager.runtime_python_path()
    assert (active / "version.txt").read_text(encoding="utf-8") == "old"
    marker = json.loads(
        (runtime_dir / "active-runtime.json").read_text(encoding="utf-8")
    )
    assert marker["runtime_id"].startswith("rollback-")


@pytest.mark.parametrize('previous', [None, '', '.', 'outside'])
def test_runtime_rollback_rejects_missing_or_external_backup_before_moving(tmp_path, monkeypatch, previous):
    root = tmp_path / 'runtime'
    active = root / 'python_env'
    active.mkdir(parents=True)
    (active / 'preserved.txt').write_text('active', encoding='utf-8')
    outside = tmp_path / 'outside'
    outside.mkdir()
    raw = str(outside) if previous == 'outside' else previous
    (root / 'active-runtime.json').write_text(json.dumps({'previous_runtime': raw}), encoding='utf-8')

    def unexpected_move(*args, **kwargs):
        raise AssertionError('invalid rollback must not move any directory')

    monkeypatch.setattr(resource_runtime.shutil, 'move', unexpected_move)
    with pytest.raises(RuntimeError, match='备份|回滚|上一版'):
        resource_runtime.ResourceManager(runtime_dir=root).rollback_alignment_runtime()
    assert (active / 'preserved.txt').read_text(encoding='utf-8') == 'active'


def test_install_alignment_runtime_prefers_managed_uv_when_host_python_is_missing(
    tmp_path, monkeypatch
) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_python = runtime_dir / "python_env" / "Scripts" / "python.exe"
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("stable-ts\n", encoding="utf-8")
    commands: list[list[str]] = []
    labels: list[str] = []

    def fake_run_install_step(command, _progress, label, **kwargs):
        commands.append(command)
        labels.append(label)
        if command[:2] == ["uv", "venv"]:
            managed_python = (
                Path(kwargs["env"]["UV_PYTHON_INSTALL_DIR"])
                / "cpython-3.11.15-windows-x86_64-none"
                / "python.exe"
            )
            managed_python.parent.mkdir(parents=True, exist_ok=True)
            managed_python.write_text("managed", encoding="utf-8")
            staged_python = Path(command[-1]) / "Scripts" / "python.exe"
            staged_python.parent.mkdir(parents=True, exist_ok=True)
            staged_python.write_text(f"trampoline={managed_python}", encoding="utf-8")
        elif command[:3] == ["uv", "python", "install"]:
            managed_python = (
                runtime_dir
                / "managed-python"
                / "cpython-3.11.15-windows-x86_64-none"
                / "python.exe"
            )
            managed_python.parent.mkdir(parents=True, exist_ok=True)
            managed_python.write_text("managed", encoding="utf-8")
        elif command[1:5] == ["-m", "venv", "--copies", str(Path(command[-1]))]:
            staged_python = Path(command[-1]) / "Scripts" / "python.exe"
            staged_python.parent.mkdir(parents=True, exist_ok=True)
            staged_python.write_text("standalone-copy", encoding="utf-8")

    def simulated_python_can_start(path: Path) -> bool:
        if not path.is_file():
            return False
        content = path.read_text(encoding="utf-8")
        if content.startswith("trampoline="):
            return Path(content.removeprefix("trampoline=")).is_file()
        return content in {"managed", "standalone-copy"}

    monkeypatch.setattr(resource_runtime, "_uv_command", lambda: ["uv"], raising=False)
    monkeypatch.setattr(resource_runtime, "_nvidia_compute_capability", lambda: None)
    monkeypatch.setattr(resource_runtime, "_python_can_start", simulated_python_can_start)
    monkeypatch.setattr(resource_runtime, "_run_install_step", fake_run_install_step)

    def fake_health(manager, **_kwargs):
        ready = simulated_python_can_start(manager.runtime_python_path())
        return resource_runtime.RuntimeHealth(ready, "runtime ok" if ready else "runtime broken")

    monkeypatch.setattr(resource_runtime.ResourceManager, "alignment_runtime_health", fake_health)
    manager = resource_runtime.ResourceManager(runtime_dir=runtime_dir)

    manager.install_alignment_runtime(requirements_path=requirements)

    assert labels[:2] == ["安装托管 Python", "创建托管 Python 环境"]
    assert commands[0][:3] == ["uv", "python", "install"]
    assert commands[1][0].startswith(str(runtime_dir / "managed-python"))
    assert commands[1][1:4] == ["-m", "venv", "--copies"]
    assert any(command[:3] == ["uv", "pip", "install"] for command in commands)
    assert simulated_python_can_start(runtime_python)
    assert not list((runtime_dir / "staging").glob("alignment-*"))


def test_install_alignment_runtime_uses_bundled_wheels_when_source_builds_unavailable(
    tmp_path, monkeypatch
) -> None:
    runtime_dir = tmp_path / "runtime"
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("stable-ts==2.19.1\npython-docx==1.2.0\n", encoding="utf-8")
    wheelhouse = tmp_path / "runtime-wheels"
    wheelhouse.mkdir()
    stable_wheel = wheelhouse / "stable_ts-2.19.1-py3-none-any.whl"
    stable_wheel.write_bytes(b"bundled-wheel")
    whisper_wheel = wheelhouse / "openai_whisper-20250625-py3-none-any.whl"
    whisper_wheel.write_bytes(b"bundled-wheel")
    bundled_wheels = {str(stable_wheel), str(whisper_wheel)}
    installed_wheels: set[str] = set()

    def fake_run_install_step(command, _progress, _label, **_kwargs):
        if command[:3] == ["uv", "python", "install"]:
            managed_root = Path(command[command.index("--install-dir") + 1])
            managed_python = managed_root / "cpython-3.11.15-windows-x86_64-none" / "python.exe"
            managed_python.parent.mkdir(parents=True, exist_ok=True)
            managed_python.write_text("managed", encoding="utf-8")
            return
        if command[1:4] == ["-m", "venv", "--copies"]:
            staged_python = Path(command[-1]) / "Scripts" / "python.exe"
            staged_python.parent.mkdir(parents=True, exist_ok=True)
            staged_python.write_text("managed", encoding="utf-8")
            return
        if "--no-deps" in command:
            installed_wheels.update(bundled_wheels.intersection(command))
            return
        if "-r" in command:
            assert "--require-hashes" in command
            assert "--no-deps" in command
            only_binary = command.index("--only-binary")
            assert command[only_binary + 1] == ":all:"
            if installed_wheels != bundled_wheels:
                raise RuntimeError("runtime source builds are unavailable")

    monkeypatch.setattr(resource_runtime, "DEFAULT_RUNTIME_WHEELHOUSE", wheelhouse)
    monkeypatch.setattr(resource_runtime, "_uv_command", lambda: ["uv"])
    monkeypatch.setattr(resource_runtime, "_python_can_start", lambda path: path.exists())
    monkeypatch.setattr(resource_runtime, "_run_install_step", fake_run_install_step)
    health_calls = 0

    def fake_health(_self, **_kwargs):
        nonlocal health_calls
        health_calls += 1
        return resource_runtime.RuntimeHealth(health_calls > 1, "runtime ok")

    monkeypatch.setattr(resource_runtime.ResourceManager, "alignment_runtime_health", fake_health)
    manager = resource_runtime.ResourceManager(runtime_dir=runtime_dir)

    installed_python = manager.install_alignment_runtime(requirements_path=requirements)

    assert installed_python == manager.runtime_python_path()
    assert installed_wheels == bundled_wheels


def test_cuda_torch_install_is_opt_in_by_default(monkeypatch) -> None:
    monkeypatch.delenv("INKFORGE_SUBTITLE_ENABLE_CUDA", raising=False)

    assert resource_runtime._cuda_torch_install_enabled() is False


@pytest.mark.parametrize(
    ("capability", "expected"),
    [
        (None, "cpu_optimized"),
        ((6, 1), "legacy_pascal_cpu"),
        ((7, 5), "modern_cuda"),
        ((8, 9), "cuda_ada"),
        ((12, 0), "cuda_blackwell"),
    ],
)
def test_runtime_profile_is_explicit_for_supported_hardware(
    capability, expected, monkeypatch
) -> None:
    if capability is None:
        monkeypatch.setattr(resource_runtime, "_nvidia_compute_capability", lambda: None)
    assert resource_runtime.runtime_profile(capability) == expected


def test_runtime_pack_selection_never_enables_cuda_for_pascal(tmp_path) -> None:
    manifest = tmp_path / "runtime-packs.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "packs": [
                    {
                        "id": "modern",
                        "version": "1",
                        "profile": "modern_cuda",
                        "backend": "stable_ts_cuda",
                        "cuda_enabled": True,
                    },
                    {
                        "id": "legacy",
                        "version": "1",
                        "profile": "legacy_pascal_cpu",
                        "backend": "stable_ts_cpu",
                        "cuda_enabled": False,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    legacy = resource_runtime.runtime_pack_for_profile(
        "legacy_pascal_cpu", manifest_path=manifest
    )
    modern = resource_runtime.runtime_pack_for_profile(
        "modern_cuda", manifest_path=manifest
    )

    assert legacy["backend"] == "stable_ts_cpu"
    assert legacy["cuda_enabled"] is False
    assert modern["backend"] == "stable_ts_cuda"
    assert modern["cuda_enabled"] is True


def test_cuda_runtime_installs_pinned_gpu_torch_before_subtitle_dependencies(
    tmp_path, monkeypatch
) -> None:
    runtime_dir = tmp_path / "runtime"
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("stable-ts==2.19.1\n", encoding="utf-8")
    labels: list[str] = []
    health_calls = 0

    def fake_health(_self, **_kwargs):
        nonlocal health_calls
        health_calls += 1
        return resource_runtime.RuntimeHealth(health_calls > 1, "runtime ok")

    def fake_step(command, _progress, label, **_kwargs):
        labels.append(label)
        if label == "安装托管 Python":
            managed_root = Path(command[command.index("--install-dir") + 1])
            managed_python = managed_root / "cpython-3.11.15-windows-x86_64-none" / "python.exe"
            managed_python.parent.mkdir(parents=True, exist_ok=True)
            managed_python.write_bytes(b"python")
        elif label == "创建托管 Python 环境":
            staged_python = Path(command[-1]) / "Scripts" / "python.exe"
            staged_python.parent.mkdir(parents=True, exist_ok=True)
            staged_python.write_bytes(b"python")

    monkeypatch.setattr(resource_runtime, "_uv_command", lambda: ["uv"])
    monkeypatch.setattr(resource_runtime, "_python_can_start", lambda path: path.exists())
    monkeypatch.setattr(resource_runtime, "_run_install_step", fake_step)
    monkeypatch.setattr(resource_runtime.ResourceManager, "alignment_runtime_health", fake_health)
    manager = resource_runtime.ResourceManager(runtime_dir=runtime_dir)

    manager.install_alignment_runtime(requirements, require_cuda=True)

    assert labels.index("安装 CUDA 字幕加速依赖") < labels.index("安装字幕依赖")


def test_unsupported_gpu_profile_cannot_be_forced_into_cuda_install(
    tmp_path, monkeypatch
) -> None:
    runtime_dir = tmp_path / "runtime"
    requirements = tmp_path / "requirements.txt"
    requirements.write_text("stable-ts==2.19.1\n", encoding="utf-8")
    labels: list[str] = []
    health_calls = 0

    monkeypatch.setattr(resource_runtime, "_nvidia_compute_capability", lambda: (6, 1))
    monkeypatch.setattr(resource_runtime, "_uv_command", lambda: ["uv"])

    def fake_health(_self, **_kwargs):
        nonlocal health_calls
        health_calls += 1
        return resource_runtime.RuntimeHealth(health_calls > 1, "runtime ok")

    def fake_step(command, _progress, label, **_kwargs):
        labels.append(label)
        if label == "安装托管 Python":
            managed_root = Path(command[command.index("--install-dir") + 1])
            managed_python = managed_root / "cpython-3.11.15-windows-x86_64-none" / "python.exe"
            managed_python.parent.mkdir(parents=True, exist_ok=True)
            managed_python.write_bytes(b"python")
        elif label == "创建托管 Python 环境":
            staged_python = Path(command[-1]) / "Scripts" / "python.exe"
            staged_python.parent.mkdir(parents=True, exist_ok=True)
            staged_python.write_bytes(b"python")

    monkeypatch.setattr(resource_runtime, "_run_install_step", fake_step)
    monkeypatch.setattr(resource_runtime, "_python_can_start", lambda path: path.exists())
    monkeypatch.setattr(resource_runtime.ResourceManager, "alignment_runtime_health", fake_health)
    manager = resource_runtime.ResourceManager(runtime_dir=runtime_dir)

    manager.install_alignment_runtime(requirements, require_cuda=True)

    assert "安装 CUDA 字幕加速依赖" not in labels


def test_uv_command_finds_bundled_uv_inside_pyinstaller_bundle(tmp_path, monkeypatch) -> None:
    bundled_uv = tmp_path / "tools" / "uv.exe"
    bundled_uv.parent.mkdir(parents=True)
    bundled_uv.write_text("uv", encoding="utf-8")

    monkeypatch.setattr(resource_runtime.sys, "frozen", True, raising=False)
    monkeypatch.setattr(resource_runtime.sys, "_MEIPASS", str(tmp_path), raising=False)
    monkeypatch.setattr(resource_runtime.shutil, "which", lambda _name: None)

    assert resource_runtime._uv_command() == [str(bundled_uv)]


def test_resource_manager_reuses_ffmpeg_supplied_by_desktop_installer(
    tmp_path, monkeypatch
) -> None:
    bundled_ffmpeg = tmp_path / "installed-app" / "resources" / "bin" / "ffmpeg.exe"
    bundled_ffmpeg.parent.mkdir(parents=True)
    bundled_ffmpeg.write_bytes(b"ffmpeg")
    monkeypatch.setenv("SUPEIYIN_FFMPEG_PATH", str(bundled_ffmpeg))
    manager = resource_runtime.ResourceManager(runtime_dir=tmp_path / "runtime")

    status = manager.scan()["ffmpeg"]

    assert status.state == "available"
    assert status.path == bundled_ffmpeg


def test_preload_alignment_model_uses_managed_runtime_and_runtime_model_cache(
    tmp_path, monkeypatch
) -> None:
    from supeiyin.alignment.worker import MODEL_WEIGHT_SHA256

    monkeypatch.setitem(MODEL_WEIGHT_SHA256, "base", hashlib.sha256(b"model" * 300_000).hexdigest())
    runtime_dir = tmp_path / "runtime"
    runtime_python = runtime_dir / "python_env" / "Scripts" / "python.exe"
    runtime_python.parent.mkdir(parents=True)
    runtime_python.write_bytes(b"python")
    commands: list[list[str]] = []

    def fake_run_install_step(command, _progress, label, **_kwargs):
        assert label == "预下载字幕模型"
        commands.append(command)
        model_path = runtime_dir / "models" / "base.pt"
        model_path.parent.mkdir(parents=True, exist_ok=True)
        model_path.write_bytes(b"model" * 300_000)

    empty_home = tmp_path / "empty-home"
    monkeypatch.setattr(resource_runtime.Path, "home", lambda: empty_home)
    monkeypatch.setattr(resource_runtime, "_run_install_step", fake_run_install_step)
    manager = resource_runtime.ResourceManager(runtime_dir=runtime_dir)

    model_path = manager.preload_alignment_model("base")

    assert model_path == runtime_dir / "models" / "base.pt"
    assert commands[0][0] == str(runtime_python)
    assert "download_root=" in commands[0][-1]
    assert "models" in commands[0][-1]


def test_preload_alignment_model_reuses_existing_whisper_cache(tmp_path, monkeypatch) -> None:
    from supeiyin.alignment.worker import MODEL_WEIGHT_SHA256

    monkeypatch.setitem(MODEL_WEIGHT_SHA256, "base", hashlib.sha256(b"model" * 300_000).hexdigest())
    home = tmp_path / "home"
    cached_model = home / ".cache" / "whisper" / "base.pt"
    cached_model.parent.mkdir(parents=True)
    cached_model.write_bytes(b"model" * 300_000)
    monkeypatch.setattr(resource_runtime.Path, "home", lambda: home)
    monkeypatch.setattr(
        resource_runtime,
        "_run_install_step",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not install")),
    )
    manager = resource_runtime.ResourceManager(runtime_dir=tmp_path / "runtime")

    assert manager.preload_alignment_model("base") == cached_model


@pytest.mark.parametrize("valid_download", [False, True])
def test_preload_rejects_corrupt_named_weights_and_checks_download(
    tmp_path, monkeypatch, valid_download
):
    from supeiyin.alignment.worker import MODEL_WEIGHT_SHA256

    expected = b"verified model" * 100_000
    monkeypatch.setitem(MODEL_WEIGHT_SHA256, "base", hashlib.sha256(expected).hexdigest())
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "empty-home")
    manager = resource_runtime.ResourceManager(runtime_dir=tmp_path / "runtime")
    python = manager.runtime_python_path()
    python.parent.mkdir(parents=True)
    python.touch()
    model = manager.runtime_dir / "models" / "base.pt"
    model.parent.mkdir()
    model.write_bytes(b"corrupt model" * 100_000)
    calls = []

    def install(*_args, **_kwargs):
        calls.append(1)
        model.write_bytes(expected if valid_download else b"still invalid" * 100_000)

    monkeypatch.setattr(resource_runtime, "_run_install_step", install)
    if valid_download:
        assert manager.preload_alignment_model("base") == model
    else:
        with pytest.raises(RuntimeError, match="权重校验失败"):
            manager.preload_alignment_model("base")
    assert calls == [1]


def test_alignment_runtime_health_uses_clean_external_python_environment(
    tmp_path, monkeypatch
) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_python = runtime_dir / "python_env" / "Scripts" / "python.exe"
    runtime_python.parent.mkdir(parents=True)
    runtime_python.write_text("fake", encoding="utf-8")
    seen_env: dict[str, str] = {}
    seen_options: dict[str, object] = {}

    def fake_run(_command, **kwargs):
        seen_env.update(kwargs["env"])
        seen_options.update(kwargs)
        return subprocess.CompletedProcess([], 0, stdout="runtime ok", stderr="")

    monkeypatch.setenv("PYTHONHOME", "C:/bad-home")
    monkeypatch.setenv("PYTHONPATH", "C:/bad-path")
    monkeypatch.setenv("_MEIPASS2", "C:/bundle")
    monkeypatch.setenv("_PYI_APPLICATION_HOME_DIR", "C:/bundle")
    manager = resource_runtime.ResourceManager(runtime_dir=runtime_dir)

    status = manager.alignment_runtime_health(runner=fake_run)

    assert status.ready is True
    assert "PYTHONHOME" not in seen_env
    assert "PYTHONPATH" not in seen_env
    assert "_MEIPASS2" not in seen_env
    assert "_PYI_APPLICATION_HOME_DIR" not in seen_env
    assert seen_env["PYTHONUTF8"] == "1"
    assert seen_env["PYTHONIOENCODING"] == "utf-8"
    assert seen_options["encoding"] == "utf-8"
    assert seen_options["errors"] == "replace"


def test_install_step_decodes_utf8_japanese_output_on_windows_locale(
    tmp_path,
    monkeypatch,
) -> None:
    seen_options: dict[str, object] = {}

    real_popen = subprocess.Popen

    def observed_popen(command, **kwargs):
        seen_options.update(kwargs)
        return real_popen(command, **kwargs)

    messages: list[str] = []
    monkeypatch.setattr(resource_runtime.subprocess, "Popen", observed_popen)

    resource_runtime._run_install_step(
        [sys.executable, "-c", "print('日本語字幕を準備中')"],
        messages.append,
        "预下载字幕模型",
        log_path=tmp_path / "install.log",
    )

    assert seen_options["encoding"] == "utf-8"
    assert seen_options["errors"] == "replace"
    assert any("日本語字幕を準備中" in message for message in messages)


def test_alignment_runtime_health_allows_cpu_fallback_when_cuda_requested(
    tmp_path,
) -> None:
    runtime_dir = tmp_path / "runtime"
    runtime_python = runtime_dir / "python_env" / "Scripts" / "python.exe"
    runtime_python.parent.mkdir(parents=True)
    runtime_python.write_text("fake", encoding="utf-8")

    def fake_run(_command, **_kwargs):
        return subprocess.CompletedProcess(
            [],
            0,
            stdout=(
                "runtime ok; torch=2.11.0+cu128; cuda=yes; cuda_usable=no; "
                "device=cpu; gpu=NVIDIA GeForce GTX 1060 5GB; capability=6.1; "
                "torch_cuda=12.8; GPU compute capability 6.1 unsupported by this "
                "torch build; CPU fallback"
            ),
            stderr="",
        )

    manager = resource_runtime.ResourceManager(runtime_dir=runtime_dir)

    status = manager.alignment_runtime_health(require_cuda=True, runner=fake_run)

    assert status.ready is True
    assert "CPU fallback" in status.message
