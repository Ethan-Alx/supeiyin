from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from urllib.parse import urlparse

from local_subtitle_aligner.operation import (
    RuntimeOperationStopped,
    check_operation,
    current_operation,
    dll_launch_lock,
    run_controlled,
    run_probe,
)

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_MANIFEST_PATH = PACKAGE_DIR / "resources" / "resource_manifest.json"
DEFAULT_RUNTIME_PACK_MANIFEST_PATH = PACKAGE_DIR / "resources" / "runtime_pack_manifest.json"
DEFAULT_RUNTIME_MANIFEST_KEYS_PATH = PACKAGE_DIR / "resources" / "runtime_manifest_keys.json"
DEFAULT_RUNTIME_REQUIREMENTS = PACKAGE_DIR.parent / "requirements-local-subtitle-runtime.txt"
RUNTIME_DEPENDENCY_LOCK_SHA256 = (
    "4294ec919314fb71195ed0470e339eb2ae056bd852022aed8f001e89351e8044"
)
DEFAULT_RUNTIME_WHEELHOUSE = PACKAGE_DIR.parent / "runtime-wheels"
BUNDLED_RUNTIME_WHEELS = (
    "openai_whisper-20250625-*.whl",
    "stable_ts-2.19.1-*.whl",
)
PYTORCH_CUDA_INDEX_URL = os.getenv(
    "INKFORGE_SUBTITLE_TORCH_INDEX_URL", "https://download.pytorch.org/whl/cu128"
)
PYTORCH_CUDA_PACKAGES = ["torch==2.11.0+cu128", "torchaudio==2.11.0+cu128"]
_INSTALL_LOCKS = tuple(threading.RLock() for _ in range(64))
RUNTIME_SCHEMA_VERSION = 1


class RuntimePackManifestError(RuntimeError):
    """A runtime pack manifest is invalid, incomplete, or untrusted."""


def _verified_runtime_backup(runtime_dir: Path, marker: Mapping) -> Path | None:
    raw = marker.get('previous_runtime')
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        previous = Path(raw).resolve()
        expected_parent = runtime_dir.resolve() / 'backups'
        if (previous.parent == expected_parent and previous.name.startswith('python_env-')
                and previous.is_dir()):
            return previous
    except (OSError, RuntimeError, ValueError):
        pass
    return None


@contextmanager
def _runtime_install_lock(
    runtime_dir: Path,
    *,
    timeout_seconds: float = 30 * 60,
    lock_name: str = "install.lock",
) -> Iterator[None]:
    runtime_dir = Path(runtime_dir)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    lock_path = runtime_dir / lock_name
    lock_key = str(lock_path.resolve()).casefold()
    thread_lock = _INSTALL_LOCKS[hash(lock_key) % len(_INSTALL_LOCKS)]
    deadline = time.monotonic() + timeout_seconds
    while not thread_lock.acquire(timeout=0.05):
        check_operation()
        if time.monotonic() >= deadline:
            raise TimeoutError("等待另一个字幕运行环境安装任务超时")
    handle = None
    acquired_os_lock = False
    try:
        check_operation()
        handle = lock_path.open("a+b")
        # Windows locks may extend beyond EOF. Competing initializers must
        # never write byte zero before winning the byte-range lock.
        while True:
            check_operation()
            try:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired_os_lock = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("等待另一个字幕运行环境安装进程超时") from None
                time.sleep(0.2)
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        yield
    finally:
        if acquired_os_lock and handle is not None:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                with suppress(OSError):
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                with suppress(OSError):
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        if handle is not None:
            handle.close()
        thread_lock.release()


def app_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "InkForgeSubtitleAligner"
    return Path.home() / ".inkforge_subtitle_aligner"


def default_runtime_dir() -> Path:
    return app_data_dir() / "runtime"


@dataclass(frozen=True)
class ResourceDefinition:
    id: str
    label: str
    version: str
    url: str
    sha256: str
    size_bytes: int
    relative_path: str
    required: bool = True
    description: str = ""
    archive_member: str = ""
    mirrors: list[str] | None = None
    allow_mutable_mirrors: bool = True
    hash_scope: str = "target"
    verification: str = "sha256"

    @property
    def filename(self) -> str:
        return Path(self.relative_path).name


@dataclass(frozen=True)
class ResourceStatus:
    definition: ResourceDefinition
    path: Path
    state: str
    required: bool
    size_bytes: int = 0
    message: str = ""

    @property
    def id(self) -> str:
        return self.definition.id

    @property
    def label(self) -> str:
        return self.definition.label


@dataclass(frozen=True)
class GpuStatus:
    available: bool
    message: str
    cached: bool = False


@dataclass(frozen=True)
class RuntimeHealth:
    ready: bool
    message: str


ProgressCallback = Callable[[str, int, int], None]


class ResourceDownloadError(RuntimeError):
    """Raised when a first-run runtime resource cannot be downloaded or extracted."""


class ResourceManager:
    """Manage first-run runtime resources without bundling large ML dependencies."""

    def __init__(
        self,
        manifest_path: Path | str = DEFAULT_MANIFEST_PATH,
        runtime_dir: Path | str | None = None,
        runtime_pack_manifest_path: Path | str = DEFAULT_RUNTIME_PACK_MANIFEST_PATH,
    ) -> None:
        self.manifest_path = Path(manifest_path)
        self.runtime_dir = Path(runtime_dir) if runtime_dir else default_runtime_dir()
        self.runtime_pack_manifest_path = Path(runtime_pack_manifest_path)

    def runtime_pack(self, profile: str | None = None) -> dict[str, object]:
        return runtime_pack_for_profile(
            profile,
            manifest_path=self.runtime_pack_manifest_path,
        )

    def load_definitions(self) -> list[ResourceDefinition]:
        data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        resources = data.get("resources", [])
        return [ResourceDefinition(**item) for item in resources]

    def manifest_warnings(self) -> list[str]:
        """Return actionable manifest warnings without hiding runtime state."""

        warnings: list[str] = []
        for definition in self.load_definitions():
            if definition.url and definition.verification == "sha256" and not definition.sha256:
                warnings.append(f"{definition.id}: missing SHA256 verification")
            if not definition.allow_mutable_mirrors and any(
                "latest" in str(url).lower() for url in (definition.mirrors or [])
            ):
                warnings.append(f"{definition.id}: mutable mirror is disabled by policy")
            if not definition.url and definition.verification not in {
                "runtime_health",
                "managed_cache",
            }:
                warnings.append(f"{definition.id}: no download URL or managed verification policy")
        return warnings

    def resource_path(self, definition: ResourceDefinition) -> Path:
        return self.runtime_dir / definition.relative_path

    def scan(self) -> dict[str, ResourceStatus]:
        statuses: dict[str, ResourceStatus] = {}
        for definition in self.load_definitions():
            path = self.resource_path(definition)
            statuses[definition.id] = self._status_for(definition, path)
        return statuses

    def missing_required(self) -> list[ResourceStatus]:
        return [
            status
            for status in self.scan().values()
            if status.required and status.state != "available"
        ]

    def _status_for(self, definition: ResourceDefinition, path: Path) -> ResourceStatus:
        if not path.exists():
            if definition.id == "ffmpeg":
                external_ffmpeg = self._external_ffmpeg_path()
                if external_ffmpeg:
                    return ResourceStatus(
                        definition=definition,
                        path=external_ffmpeg,
                        state="available",
                        required=definition.required,
                        size_bytes=external_ffmpeg.stat().st_size
                        if external_ffmpeg.exists()
                        else 0,
                        message=f"使用已有 FFmpeg: {external_ffmpeg}",
                    )
            if definition.id.startswith("whisper-model-"):
                external_model = self._external_whisper_model_path(definition)
                if external_model:
                    return ResourceStatus(
                        definition=definition,
                        path=external_model,
                        state="available",
                        required=definition.required,
                        size_bytes=external_model.stat().st_size if external_model.exists() else 0,
                        message=f"使用 Whisper 缓存: {external_model}",
                    )
            return ResourceStatus(
                definition=definition,
                path=path,
                state="missing",
                required=definition.required,
                message="文件不存在",
            )

        size = path.stat().st_size
        if definition.id == "alignment-runtime":
            health = self.alignment_runtime_health()
            return ResourceStatus(
                definition=definition,
                path=path,
                state="available" if health.ready else "corrupt",
                required=definition.required,
                size_bytes=size,
                message=health.message,
            )
        if definition.sha256:
            actual = sha256_file(path)
            if actual.lower() != definition.sha256.lower():
                return ResourceStatus(
                    definition=definition,
                    path=path,
                    state="corrupt",
                    required=definition.required,
                    size_bytes=size,
                    message=f"SHA256 不匹配: {actual}",
                )

        message = "可用"
        if definition.url and definition.verification == "sha256" and not definition.sha256:
            message = "可用，但清单未提供 SHA256；仅允许受控分发包使用"
        return ResourceStatus(
            definition=definition,
            path=path,
            state="available",
            required=definition.required,
            size_bytes=size,
            message=message,
        )

    def download_resource(
        self,
        resource_id: str,
        progress: ProgressCallback | None = None,
    ) -> ResourceStatus:
        definition = self._get_definition(resource_id)
        return self.download_definition(definition, progress)

    def download_definition(
        self,
        definition: ResourceDefinition,
        progress: ProgressCallback | None = None,
    ) -> ResourceStatus:
        """Download an immutable definition with mirror and Range recovery."""

        if not definition.url:
            raise ValueError(f"{definition.id} 没有配置下载地址")

        target = self.resource_path(definition)
        target.parent.mkdir(parents=True, exist_ok=True)
        download_target = self._download_target(definition, target)
        download_target.parent.mkdir(parents=True, exist_ok=True)
        partial = download_target.with_suffix(download_target.suffix + ".part")
        errors: list[str] = []

        for url in _candidate_urls(definition):
            for attempt in range(1, 3):
                check_operation()
                try:
                    self._download_to_file(definition, url, download_target, partial, progress)
                    if definition.archive_member:
                        if not zipfile.is_zipfile(download_target):
                            raise zipfile.BadZipFile(_bad_archive_detail(download_target, url))
                        self._extract_archive_member(
                            download_target, definition.archive_member, target
                        )
                        _unlink_if_exists(download_target)
                    status = self._status_for(definition, target)
                    if status.state != "available":
                        raise ResourceDownloadError(
                            f"{status.label} 下载后校验失败: {status.message}"
                        )
                    return status
                except RuntimeOperationStopped:
                    raise
                except (OSError, zipfile.BadZipFile, ResourceDownloadError) as exc:
                    errors.append(f"{url} attempt {attempt}: {exc}")
                    _unlink_if_exists(download_target)
                    if target.exists():
                        _unlink_if_exists(target)

        detail = " | ".join(errors[-4:])
        raise ResourceDownloadError(
            f"{definition.label} 下载或解压失败，已尝试所有下载源: {detail}"
        )

    def download_runtime_pack(
        self,
        pack: Mapping[str, object],
        progress: ProgressCallback | None = None,
    ) -> Path:
        if pack.get("_manifest_signature_verified") is not True:
            raise RuntimePackManifestError(
                "runtime archive installation requires a verified manifest signature"
            )
        definition = ResourceDefinition(
            id=f"runtime-pack-{pack['profile']}",
            label=f"字幕运行环境 {pack['profile']}",
            version=str(pack["version"]),
            url=str(pack["download_url"]),
            mirrors=[str(url) for url in (pack.get("mirrors") or [])],
            sha256=str(pack["sha256"]),
            size_bytes=int(pack["size_bytes"]),
            relative_path=(
                f"downloads/{pack['id']}-{pack['version']}.zip"
            ),
            required=True,
            allow_mutable_mirrors=False,
        )
        return self.download_definition(definition, progress).path

    @staticmethod
    def extract_runtime_pack(
        archive_path: Path,
        destination: Path,
        *,
        maximum_unpacked_bytes: int,
    ) -> None:
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive_path) as archive:
            members = archive.infolist()
            total = sum(max(0, int(member.file_size)) for member in members)
            if total <= 0 or total > max(1, int(maximum_unpacked_bytes)):
                raise RuntimePackManifestError(
                    f"runtime archive expanded size is invalid: {total}"
                )
            destination_root = destination.resolve()
            for member in members:
                unix_mode = int(member.external_attr) >> 16
                if member.create_system == 3 and stat.S_ISLNK(unix_mode):
                    raise RuntimePackManifestError(
                        f"runtime archive contains a symbolic link: {member.filename}"
                    )
                member_path = Path(member.filename.replace("\\", "/"))
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise RuntimePackManifestError(
                        f"runtime archive contains an unsafe path: {member.filename}"
                    )
                resolved = (destination / member_path).resolve()
                if destination_root not in resolved.parents and resolved != destination_root:
                    raise RuntimePackManifestError(
                        f"runtime archive escapes destination: {member.filename}"
                    )
            for member in members:
                check_operation()
                if member.is_dir():
                    (destination / member.filename).mkdir(parents=True, exist_ok=True)
                    continue
                target = destination / member.filename
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, target.open("wb") as output:
                    while chunk := source.read(512 * 1024):
                        check_operation()
                        output.write(chunk)

    def _download_to_file(
        self,
        definition: ResourceDefinition,
        url: str,
        download_target: Path,
        partial: Path,
        progress: ProgressCallback | None,
    ) -> None:
        resume_from = partial.stat().st_size if partial.is_file() else 0
        if definition.size_bytes and resume_from >= definition.size_bytes:
            if resume_from == definition.size_bytes and (
                not definition.sha256
                or sha256_file(partial).lower() == definition.sha256.lower()
            ):
                partial.replace(download_target)
                return
            _unlink_if_exists(partial)
            resume_from = 0
        headers = {
            "User-Agent": "Mozilla/5.0 InkForgeSubtitleAligner/1.0",
            "Accept": "application/zip,application/octet-stream,*/*",
        }
        if resume_from:
            headers["Range"] = f"bytes={resume_from}-"
        request = urllib.request.Request(
            url,
            headers=headers,
        )

        check_operation()
        operation = current_operation()
        socket_timeout = (
            min(5.0, max(0.01, operation.deadline - time.monotonic()))
            if operation else 30
        )
        with urllib.request.urlopen(request, timeout=socket_timeout) as response:
            response_status = int(
                getattr(response, "status", 0)
                or getattr(response, "getcode", lambda: 0)()
                or 0
            )
            content_range = str(response.headers.get("Content-Range") or "")
            resumed = bool(
                resume_from
                and response_status == 206
                and content_range.lower().startswith(f"bytes {resume_from}-")
            )
            if resume_from and not resumed:
                # Some mirrors ignore Range and return the full object. Replace
                # the stale partial instead of appending duplicate bytes.
                resume_from = 0
            total_header = response.headers.get("Content-Length")
            response_bytes = int(total_header) if total_header else 0
            total = (
                definition.size_bytes
                or (resume_from + response_bytes if response_bytes else 0)
            )
            downloaded = resume_from
            with partial.open("ab" if resumed else "wb") as handle:
                while True:
                    check_operation()
                    # HTTPResponse.read(size) can wait forever on a trickling peer
                    # because its per-socket timeout resets for every received byte.
                    chunk = getattr(response, "read1", response.read)(1024 * 512)
                    check_operation()
                    if not chunk:
                        break
                    handle.write(chunk)
                    downloaded += len(chunk)
                    if progress:
                        progress(definition.id, downloaded, total)
                handle.flush()
                os.fsync(handle.fileno())

        if definition.size_bytes and downloaded != definition.size_bytes:
            raise ResourceDownloadError(
                f"{definition.label} 下载未完成: {downloaded}/{definition.size_bytes} bytes"
            )

        check_operation()
        partial.replace(download_target)

    def _get_definition(self, resource_id: str) -> ResourceDefinition:
        for definition in self.load_definitions():
            if definition.id == resource_id:
                return definition
        raise KeyError(resource_id)

    def cache_size_bytes(self) -> int:
        if not self.runtime_dir.exists():
            return 0
        return sum(path.stat().st_size for path in self.runtime_dir.rglob("*") if path.is_file())

    def remove_resource(self, resource_id: str) -> None:
        definition = self._get_definition(resource_id)
        path = self.resource_path(definition)
        if path.exists():
            path.unlink()

    def runtime_python_path(self) -> Path:
        if os.name == "nt":
            return self.runtime_dir / "python_env" / "Scripts" / "python.exe"
        return self.runtime_dir / "python_env" / "bin" / "python"

    def install_alignment_runtime(
        self,
        requirements_path: Path | str = DEFAULT_RUNTIME_REQUIREMENTS,
        progress: Callable[[str], None] | None = None,
        *,
        require_cuda: bool | None = None,
        prefer_cuda: bool | None = None,
        allow_cpu_fallback: bool = True,
    ) -> Path:
        requirements = Path(requirements_path)
        if not requirements.exists():
            raise FileNotFoundError(requirements)
        selected_profile = runtime_profile()
        if (
            prefer_cuda is not None
            and require_cuda is not None
            and bool(prefer_cuda) != bool(require_cuda)
        ):
            raise ValueError("prefer_cuda and legacy require_cuda disagree")
        requested_preference = prefer_cuda if prefer_cuda is not None else require_cuda
        cuda_requested = (
            auto_cuda_requested()
            if requested_preference is None
            else bool(requested_preference)
        )
        if cuda_requested and not bool(
            _BUILTIN_RUNTIME_PACKS.get(selected_profile, {}).get("cuda_enabled")
        ):
            # Never let a stale environment variable force an unsupported CUDA
            # wheel onto Pascal or CPU-only machines.
            cuda_requested = False
            if progress:
                progress(f"当前硬件档位为 {selected_profile}，跳过 CUDA 依赖，使用 CPU 字幕环境")
        installation_profile = selected_profile
        if not cuda_requested and selected_profile not in {
            "cpu_optimized",
            "legacy_pascal_cpu",
        }:
            installation_profile = "cpu_optimized"
        with _runtime_install_lock(self.runtime_dir):
            try:
                return self._install_alignment_runtime_exclusive(
                    requirements,
                    progress,
                    cuda_requested=cuda_requested,
                    selected_profile=installation_profile,
                )
            except RuntimeOperationStopped:
                raise
            except Exception as exc:
                if not cuda_requested or not allow_cpu_fallback:
                    raise
                fallback_reason = f"{type(exc).__name__}: {exc}"[:1000]
                if progress:
                    progress(
                        "CUDA 字幕环境不可用，自动切换到 CPU 兼容档；"
                        f"原因: {fallback_reason}"
                    )
                return self._install_alignment_runtime_exclusive(
                    requirements,
                    progress,
                    cuda_requested=False,
                    selected_profile="cpu_optimized",
                    fallback_reason=fallback_reason,
                )

    def _install_alignment_runtime_exclusive(
        self,
        requirements: Path,
        progress: Callable[[str], None] | None,
        *,
        cuda_requested: bool,
        selected_profile: str,
        fallback_reason: str | None = None,
    ) -> Path:
        existing_health = self.alignment_runtime_health(require_cuda=cuda_requested)
        if existing_health.ready:
            if progress:
                progress(f"复用已有字幕运行环境: {existing_health.message}")
            return self.runtime_python_path()

        # Never destroy the active environment before the replacement has been
        # installed and independently health-checked. This is important on
        # colleague machines where pip, antivirus, or a network interruption
        # can fail halfway through first-run setup.
        # Include process and monotonic time so two first-run installers started
        # within the same second cannot target the same staging/backup path.
        stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{time.monotonic_ns()}"
        staging_root = self.runtime_dir / "staging" / f"alignment-{stamp}-{os.getpid()}"
        staging_manager = ResourceManager(
            manifest_path=self.manifest_path,
            runtime_dir=staging_root,
            runtime_pack_manifest_path=self.runtime_pack_manifest_path,
        )
        log_path = self.runtime_dir / "logs" / "install.log"
        activated = False
        try:
            selected_pack = self.runtime_pack(selected_profile)
            if requirements.resolve() == DEFAULT_RUNTIME_REQUIREMENTS.resolve():
                verify_runtime_dependency_lock(requirements, selected_pack)
            if str(selected_pack.get("install_policy") or "") == "signed_archive":
                if progress:
                    progress(f"下载签名字幕运行环境: {selected_pack['id']}")
                archive_path = self.download_runtime_pack(
                    selected_pack,
                    (
                        lambda _resource_id, downloaded, total: progress(
                            f"下载字幕运行环境: {downloaded}/{total or '-'} bytes"
                        )
                        if progress
                        else None
                    ),
                )
                staging_manager.extract_runtime_pack(
                    archive_path,
                    staging_manager.runtime_dir,
                    maximum_unpacked_bytes=int(
                        selected_pack.get("unpacked_size_bytes") or 0
                    ),
                )
                if not staging_manager.runtime_python_path().is_file():
                    raise RuntimePackManifestError(
                        "signed runtime archive has no python_env runtime"
                    )
            else:
                managed_python = _prepare_runtime_python(
                    self.runtime_dir,
                    progress,
                    log_path,
                )
                staging_manager._install_alignment_runtime_in_place(
                    requirements,
                    progress,
                    cuda_requested,
                    log_path,
                    managed_python,
                    cache_root=self.runtime_dir,
                )
            staged_health = staging_manager.alignment_runtime_health(require_cuda=cuda_requested)
            if not staged_health.ready:
                raise RuntimeError(f"字幕运行环境安装后仍不可用: {staged_health.message}")
            check_operation()
            self._activate_alignment_runtime(
                staging_manager.runtime_dir / "python_env",
                stamp,
                staged_health.message,
                progress,
                selected_pack,
                fallback_reason,
            )
            activated = True
            active_health = self.alignment_runtime_health(require_cuda=cuda_requested)
            if not active_health.ready:
                raise RuntimeError(f"字幕运行环境激活后检查失败: {active_health.message}")
            return self.runtime_python_path()
        except Exception:
            if activated:
                with suppress(Exception):
                    self.rollback_alignment_runtime()
            shutil.rmtree(staging_root, ignore_errors=True)
            raise
        finally:
            # A successful activation moves python_env out of staging; the
            # empty staging record is safe to remove as well.
            if staging_root.exists():
                shutil.rmtree(staging_root, ignore_errors=True)

    def _install_alignment_runtime_in_place(
        self,
        requirements: Path,
        progress: Callable[[str], None] | None,
        cuda_requested: bool,
        log_path: Path,
        managed_python: Path,
        *,
        cache_root: Path | None = None,
    ) -> Path:
        venv_dir = self.runtime_dir / "python_env"
        venv_dir.parent.mkdir(parents=True, exist_ok=True)
        runtime_python = self.runtime_python_path()
        if runtime_python.exists() and not _python_can_start(runtime_python):
            if progress:
                progress("检测到暂存字幕运行环境损坏，正在重建")
            shutil.rmtree(venv_dir, ignore_errors=True)
        if not runtime_python.exists():
            _create_runtime_venv(
                venv_dir,
                managed_python,
                progress,
                log_path,
            )
        runtime_python = self.runtime_python_path()
        dependency_root = cache_root or self.runtime_dir
        if cuda_requested:
            _install_cuda_torch(runtime_python, dependency_root, progress, log_path)
        _install_runtime_requirements(
            runtime_python,
            requirements,
            dependency_root,
            progress,
            log_path,
        )
        return runtime_python

    def _activate_alignment_runtime(
        self,
        staged_venv: Path,
        stamp: str,
        health_message: str,
        progress: Callable[[str], None] | None,
        selected_pack: Mapping[str, object],
        fallback_reason: str | None = None,
    ) -> None:
        active = self.runtime_dir / "python_env"
        if not staged_venv.is_dir():
            raise RuntimeError(f"暂存字幕运行环境缺失: {staged_venv}")
        backup: Path | None = None
        active.parent.mkdir(parents=True, exist_ok=True)
        try:
            if active.exists():
                backup = self.runtime_dir / "backups" / f"python_env-{stamp}"
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(active), str(backup))
            shutil.move(str(staged_venv), str(active))
        except Exception:
            if active.exists() and backup is not None:
                shutil.rmtree(active, ignore_errors=True)
            if backup is not None and backup.exists() and not active.exists():
                shutil.move(str(backup), str(active))
            raise
        _atomic_write_json(
            self.runtime_dir / "active-runtime.json",
            {
                "runtime_id": stamp,
                "activated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "python_path": str(self.runtime_python_path()),
                "health_message": health_message,
                "profile": str(selected_pack.get("profile") or runtime_profile()),
                "runtime_pack": dict(selected_pack),
                "previous_runtime": str(backup) if backup else None,
                "fallback_reason": fallback_reason,
                "requested_device": (
                    "cuda"
                    if fallback_reason or bool(selected_pack.get("cuda_enabled"))
                    else "cpu"
                ),
            },
        )
        if progress:
            progress("字幕运行环境已验证并原子激活")

    def rollback_alignment_runtime(self) -> Path:
        """Restore the last environment kept by atomic activation."""
        marker_path = self.runtime_dir / "active-runtime.json"
        if not marker_path.is_file():
            raise RuntimeError("没有可回滚的字幕运行环境记录")
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        previous = _verified_runtime_backup(self.runtime_dir, marker)
        active = self.runtime_dir / "python_env"
        if previous is None:
            raise RuntimeError('没有可回滚的字幕运行环境备份，未修改当前环境')
        stamp = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}-{time.monotonic_ns()}"
        current_backup = self.runtime_dir / "backups" / f"python_env-rollback-{stamp}"
        current_backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(active), str(current_backup))
        try:
            shutil.move(str(previous), str(active))
        except Exception:
            if active.exists():
                shutil.rmtree(active, ignore_errors=True)
            shutil.move(str(current_backup), str(active))
            raise
        _atomic_write_json(
            marker_path,
            {
                **marker,
                "runtime_id": f"rollback-{stamp}",
                "activated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "python_path": str(self.runtime_python_path()),
                "profile": runtime_profile(),
                "previous_runtime": str(current_backup),
            },
        )
        return self.runtime_python_path()

    def preload_alignment_model(
        self,
        model_name: str = "base",
        progress: Callable[[str], None] | None = None,
    ) -> Path:
        # Canonical revisions live in the self-contained worker shipped by this
        # application, so preparation and inference cannot pin different weights.
        from supeiyin.alignment.worker import MODEL_WEIGHT_SHA256, model_weight_filename

        model_name = str(model_name or "base").strip()
        expected_sha256 = MODEL_WEIGHT_SHA256.get(model_name)
        filename = model_weight_filename(model_name)
        model_path = self.runtime_dir / "models" / filename
        candidates = [model_path, Path.home() / ".cache" / "whisper" / filename]
        existing_model = next(
            (
                candidate
                for candidate in candidates
                if candidate.is_file() and candidate.stat().st_size > 1024 * 1024
                and (expected_sha256 is None or sha256_file(candidate) == expected_sha256)
            ),
            None,
        )
        if existing_model is not None:
            if progress:
                progress(f"复用已有字幕模型: {existing_model}")
            return existing_model
        model_path.parent.mkdir(parents=True, exist_ok=True)
        runtime_python = self.runtime_python_path()
        if not runtime_python.is_file():
            raise FileNotFoundError(f"缺少字幕运行环境 Python: {runtime_python}")
        script = (
            "import stable_whisper; "
            f"stable_whisper.load_model({model_name!r}, download_root={str(model_path.parent)!r}); "
            f"print({str(model_path)!r})"
        )
        _run_install_step(
            [str(runtime_python), "-c", script],
            progress,
            "预下载字幕模型",
            log_path=self.runtime_dir / "logs" / "install.log",
        )
        if not model_path.is_file():
            raise RuntimeError(f"字幕模型下载后仍不存在: {model_path}")
        if expected_sha256 is not None and sha256_file(model_path) != expected_sha256:
            raise RuntimeError(f"字幕模型下载后的权重校验失败: {model_path}")
        return model_path

    def alignment_runtime_health(
        self,
        *,
        require_cuda: bool = False,
        runner: Callable[..., subprocess.CompletedProcess] = run_probe,
    ) -> RuntimeHealth:
        runtime_python = self.runtime_python_path()
        if not runtime_python.exists():
            return RuntimeHealth(False, f"缺少运行环境 Python: {runtime_python}")
        check_code = (
            "import importlib.util\n"
            "missing=[name for name in ('stable_whisper','torch','faster_whisper','ctranslate2') "
            "if importlib.util.find_spec(name) is None]\n"
            "if missing:\n"
            "    raise SystemExit('missing packages: ' + ', '.join(missing))\n"
            "import torch\n"
            "cuda_available=False\n"
            "cuda_usable=False\n"
            "device='-'\n"
            "capability='-'\n"
            "warning=''\n"
            "try:\n"
            "    cuda_available=bool(torch.cuda.is_available())\n"
            "    if cuda_available:\n"
            "        device=torch.cuda.get_device_name(0)\n"
            "        cap=torch.cuda.get_device_capability(0)\n"
            "        capability=f'{int(cap[0])}.{int(cap[1])}'\n"
            "        arches=list(torch.cuda.get_arch_list() or [])\n"
            "        if (int(cap[0]), int(cap[1])) >= (7, 5):\n"
            "            left=torch.ones((16,16), device='cuda:0')\n"
            "            right=torch.ones((16,16), device='cuda:0')\n"
            "            probe_value=(left @ right).sum().item()\n"
            "            torch.cuda.synchronize()\n"
            "            if not probe_value:\n"
            "                raise RuntimeError('CUDA kernel returned an invalid probe value')\n"
            "            cuda_usable=True\n"
            "        else:\n"
            "            warning=(\n"
            "                f'gpu compute capability {capability} '\n"
            "                'not supported by modern CUDA runtime profile; CPU fallback'\n"
            "            )\n"
            "except Exception as exc:\n"
            "    warning=(\n"
            "        f'cuda probe failed: {type(exc).__name__}: {str(exc)[:180]}; '\n"
            "        'CPU fallback'\n"
            "    )\n"
            "torch_cuda=getattr(torch.version, 'cuda', None) or 'none'\n"
            "cuda='yes' if cuda_available else 'no'\n"
            "usable='yes' if cuda_usable else 'no'\n"
            "device_mode='cuda' if cuda_usable else 'cpu'\n"
            "print(\n"
            "    f'runtime ok; torch={torch.__version__}; cuda={cuda}; '\n"
            "    f'cuda_usable={usable}; device={device_mode}; gpu={device}; '\n"
            "    f'capability={capability}; torch_cuda={torch_cuda}; {warning}'\n"
            ")\n"
        )
        try:
            managed_probe = runner is run_probe
            probe_runner = (
                partial(run_probe, launch_context=_external_python_dll_context)
                if managed_probe else runner
            )
            with nullcontext() if managed_probe else _external_python_dll_context():
                completed = probe_runner(
                    [str(runtime_python), "-c", check_code],
                    env=_external_python_environment(),
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    timeout=45,
                    check=False,
                    **_hidden_subprocess_kwargs(),
                )
        except RuntimeOperationStopped:
            raise
        except subprocess.TimeoutExpired:
            return RuntimeHealth(False, "运行环境健康检查超时")
        except (OSError, subprocess.SubprocessError) as exc:
            return RuntimeHealth(False, f"运行环境健康检查失败: {exc}")
        if completed.returncode == 0:
            detail = (completed.stdout or "").strip()
            if (
                require_cuda
                and "cuda_usable=yes" not in detail
                and "CPU fallback" not in detail
            ):
                return RuntimeHealth(
                    False,
                    detail or "CUDA 运行环境不可用（cuda_usable=no）",
                )
            return RuntimeHealth(True, detail or "运行环境可用")
        detail = (completed.stderr or completed.stdout or "").strip()
        return RuntimeHealth(False, detail or f"健康检查退出码 {completed.returncode}")

    def _download_target(self, definition: ResourceDefinition, target: Path) -> Path:
        if definition.archive_member:
            suffix = Path(definition.url.split("?")[0]).suffix or ".zip"
            return self.runtime_dir / "downloads" / f"{definition.id}{suffix}"
        return target

    def _external_ffmpeg_path(self) -> Path | None:
        configured = os.environ.get("SUPEIYIN_FFMPEG_PATH") or os.environ.get(
            "INKFORGE_SUBTITLE_FFMPEG_PATH"
        )
        if configured:
            configured_path = Path(configured)
            if configured_path.is_file():
                return configured_path
        system_ffmpeg = shutil.which("ffmpeg")
        if system_ffmpeg:
            return Path(system_ffmpeg)
        legacy_ffmpeg = self.runtime_dir.parent / "bin" / "ffmpeg.exe"
        if legacy_ffmpeg.exists():
            return legacy_ffmpeg
        return None

    def _external_whisper_model_path(self, definition: ResourceDefinition) -> Path | None:
        name = (definition.version or definition.filename).strip()
        if not name:
            return None
        candidates = [
            Path.home() / ".cache" / "whisper" / f"{name}.pt",
            self.runtime_dir / "models" / f"{name}.pt",
        ]
        for candidate in candidates:
            if candidate.exists():
                return candidate
        return None

    def _extract_archive_member(self, archive_path: Path, pattern: str, target: Path) -> None:
        if archive_path.suffix.lower() != ".zip":
            raise ValueError(f"暂不支持的资源压缩格式: {archive_path.suffix}")
        with zipfile.ZipFile(archive_path, "r") as archive:
            member = _find_zip_member(archive.namelist(), pattern)
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, target.open("wb") as destination:
                while chunk := source.read(512 * 1024):
                    check_operation()
                    destination.write(chunk)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            check_operation()
            digest.update(chunk)
    return digest.hexdigest()


def verify_runtime_dependency_lock(
    requirements_path: Path,
    runtime_pack: Mapping[str, object],
) -> None:
    expected = str(runtime_pack.get("dependency_lock_sha256") or "").strip().lower()
    if len(expected) != 64 or any(character not in "0123456789abcdef" for character in expected):
        raise RuntimePackManifestError("managed runtime has no valid dependency lock SHA-256")
    actual = sha256_file(requirements_path)
    if actual != expected:
        raise RuntimePackManifestError(
            "managed runtime dependency lock integrity check failed: "
            f"expected {expected}, got {actual}"
        )


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".part")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)


def _find_zip_member(names: list[str], pattern: str) -> str:
    normalized = pattern.replace("\\", "/")
    if normalized.startswith("**/"):
        suffix = normalized[3:]
        for name in names:
            if name.replace("\\", "/").endswith(suffix):
                return name
    for name in names:
        if name.replace("\\", "/") == normalized:
            return name
    raise FileNotFoundError(f"Archive member not found: {pattern}")


def _candidate_urls(definition: ResourceDefinition) -> list[str]:
    mirrors = definition.mirrors or []
    if not definition.allow_mutable_mirrors:
        mirrors = [url for url in mirrors if "latest" not in str(url).lower()]
    urls = [definition.url, *mirrors]
    unique: list[str] = []
    for url in urls:
        if url and url not in unique:
            unique.append(url)
    return unique


def _bad_archive_detail(path: Path, url: str) -> str:
    prefix = b""
    try:
        with path.open("rb") as handle:
            prefix = handle.read(96)
    except OSError:
        pass
    preview = prefix.decode("utf-8", errors="replace").replace("\r", " ").replace("\n", " ")
    size = path.stat().st_size if path.exists() else 0
    return f"下载到的资源不是有效 ZIP 文件: url={url}, size={size}, first_bytes={preview!r}"


def _unlink_if_exists(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return


def _host_python_command() -> list[str]:
    if not getattr(sys, "frozen", False):
        return [sys.executable]
    for command in _candidate_host_python_commands():
        if _can_create_venv(command):
            return command
    raise FileNotFoundError(
        "未找到可创建虚拟环境的系统 Python，无法创建字幕运行环境。"
        "请安装 Python 3.10+，或设置 INKFORGE_SUBTITLE_HOST_PYTHON。"
    )


def _candidate_host_python_commands() -> list[list[str]]:
    commands: list[list[str]] = []
    configured = os.environ.get("INKFORGE_SUBTITLE_HOST_PYTHON")
    if configured:
        commands.append([configured])

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        programs = Path(local_app_data) / "Programs" / "Python"
        for name in ("Python312", "Python311", "Python310", "Python314", "Python313"):
            python = programs / name / "python.exe"
            if _path_exists(python):
                commands.append([str(python)])

    app_data = os.environ.get("APPDATA")
    if app_data:
        uv_python_root = Path(app_data) / "uv" / "python"
        for pattern in (
            "cpython-3.12.*-windows-*-none",
            "cpython-3.11.*-windows-*-none",
            "cpython-3.10.*-windows-*-none",
            "cpython-3.14.*-windows-*-none",
        ):
            try:
                candidates = sorted(uv_python_root.glob(pattern), reverse=True)
            except OSError:
                candidates = []
            for candidate in candidates:
                python = candidate / "python.exe"
                if _path_exists(python):
                    commands.append([str(python)])

    py_launcher = shutil.which("py")
    if py_launcher:
        commands.extend(
            [
                [py_launcher, "-3.12"],
                [py_launcher, "-3.11"],
                [py_launcher, "-3.10"],
                [py_launcher, "-3"],
                [py_launcher, "-3.14"],
                [py_launcher, "-3.13"],
            ]
        )

    python = shutil.which("python")
    if python:
        commands.append([python])

    unique: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    for command in commands:
        key = tuple(command)
        if key not in seen:
            seen.add(key)
            unique.append(command)
    return unique


def _can_create_venv(command: list[str]) -> bool:
    try:
        completed = partial(run_probe, launch_context=_external_python_dll_context)(
            command + ["-c", "import sys, venv"],
            env=_external_python_environment(),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=15,
            check=False,
            **_hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _path_exists(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _uv_command() -> list[str] | None:
    configured = os.environ.get("SUPEIYIN_UV_PATH") or os.environ.get("INKFORGE_SUBTITLE_UV_PATH")
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured))
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        candidates.append(Path(bundle_root) / "tools" / "uv.exe")
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).with_name("uv.exe"))
        candidates.append(Path(sys.executable).parent / "tools" / "uv.exe")
    found = shutil.which("uv")
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        if _path_exists(candidate):
            return [str(candidate)]
    return None


def _uv_runtime_environment(runtime_dir: Path) -> dict[str, str]:
    environment = _external_python_environment()
    environment.setdefault("UV_PYTHON_INSTALL_DIR", str(runtime_dir / "managed-python"))
    environment.setdefault("UV_CACHE_DIR", str(runtime_dir / "uv-cache"))
    # Runtime payloads are large and colleague networks vary. uv's cache is
    # append-only/thread-safe and resumes already cached artifacts; a slightly
    # longer bounded timeout plus explicit retries avoids turning one transient
    # packet loss into another manual-repair session.
    environment.setdefault("UV_HTTP_CONNECT_TIMEOUT", "20")
    environment.setdefault("UV_HTTP_TIMEOUT", "120")
    environment.setdefault("UV_HTTP_RETRIES", "5")
    return environment


def _run_install_step(
    command: list[str],
    progress: Callable[[str], None] | None,
    label: str,
    *,
    env: dict[str, str] | None = None,
    log_path: Path | None = None,
) -> None:
    check_operation()
    if progress:
        progress(f"{label}...")
    _append_install_log(log_path, f"\n[{label}] {' '.join(command)}\n")
    recent: list[str] = []

    def on_output(raw_line: str) -> None:
        line = raw_line.strip()
        if not line:
            return
        line = line[:2048]
        _append_install_log(log_path, line + "\n")
        recent.append(line)
        del recent[:-8]
        if progress:
            progress(f"{label}: {line[:240]}")

    try:
        completed = run_controlled(
            command,
            env=env or _external_python_environment(),
            text=True, encoding="utf-8", errors="replace",
            stderr=subprocess.STDOUT,
            launch_context=_external_python_dll_context,
            on_stdout=on_output,
            **_hidden_subprocess_kwargs(),
        )
    except RuntimeOperationStopped:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"{label}失败: {exc}") from exc
    if completed.returncode != 0:
        detail = "\n".join(recent)
        raise RuntimeError(f"{label}失败: {detail}")
    _append_install_log(log_path, f"[{label}] 完成\n")
    if progress:
        progress(f"{label}完成")


def _append_install_log(log_path: Path | None, text: str) -> None:
    if log_path is None:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
    except OSError:
        return


def _hidden_subprocess_kwargs() -> dict[str, int]:
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _python_can_start(python_path: Path) -> bool:
    try:
        completed = partial(run_probe, launch_context=_external_python_dll_context)(
            [str(python_path), "-c", "pass"],
            env=_external_python_environment(),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=15,
            check=False,
            **_hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _external_python_environment() -> dict[str, str]:
    environment = dict(os.environ)
    for key in (
        "PYTHONHOME",
        "PYTHONPATH",
        "_MEIPASS2",
        "_PYI_APPLICATION_HOME_DIR",
    ):
        environment.pop(key, None)
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    return environment


@contextmanager
def _external_python_dll_context(
    *,
    bundle_root: str | None = None,
    set_directory: Callable[[str | None], object] | None = None,
) -> Iterator[None]:
    if os.name != "nt":
        yield
        return
    root = bundle_root
    if root is None and getattr(sys, "frozen", False):
        root = getattr(sys, "_MEIPASS", None)
    if not root:
        yield
        return

    if set_directory is None:
        import ctypes

        set_directory = ctypes.windll.kernel32.SetDllDirectoryW
    with dll_launch_lock():
        set_directory(None)
        try:
            yield
        finally:
            set_directory(root)


def _cuda_torch_install_enabled() -> bool:
    return os.getenv("INKFORGE_SUBTITLE_ENABLE_CUDA", "0").strip().lower() in {"1", "true", "yes"}


def runtime_profile(capability: tuple[int, int] | None = None) -> str:
    """Return the install/execution profile selected for this machine.

    The current CUDA wheel is intentionally limited to modern architectures.
    Pascal is reported separately so the UI can explain the CPU fallback rather
    than presenting an older NVIDIA card as a silently working CUDA device.
    """
    capability = capability if capability is not None else _nvidia_compute_capability()
    if capability is None:
        return "cpu_optimized"
    if capability >= (12, 0):
        return "cuda_blackwell"
    if capability >= (8, 9):
        return "cuda_ada"
    return "modern_cuda" if capability >= (7, 5) else "legacy_pascal_cpu"


_BUILTIN_RUNTIME_PACKS: dict[str, dict[str, object]] = {
    "cuda_blackwell": {
        "id": "blackwell-cuda-managed",
        "version": "2",
        "profile": "cuda_blackwell",
        "backend": "stable_ts_cuda",
        "install_policy": "managed_local",
        "python_version": "3.11",
        "torch_version": "2.11.0+cu128",
        "dependency_lock": "requirements-local-subtitle-runtime.txt",
        "dependency_lock_sha256": RUNTIME_DEPENDENCY_LOCK_SHA256,
        "managed_sources": ["https://pypi.org/simple", PYTORCH_CUDA_INDEX_URL],
        "cache_policy": "resumable_uv_cache",
        "min_compute_capability": "12.0",
        "fallback_profile": "cpu_optimized",
        "cuda_enabled": True,
    },
    "cuda_ada": {
        "id": "ada-cuda-managed",
        "version": "2",
        "profile": "cuda_ada",
        "backend": "stable_ts_cuda",
        "install_policy": "managed_local",
        "python_version": "3.11",
        "torch_version": "2.11.0+cu128",
        "dependency_lock": "requirements-local-subtitle-runtime.txt",
        "dependency_lock_sha256": RUNTIME_DEPENDENCY_LOCK_SHA256,
        "managed_sources": ["https://pypi.org/simple", PYTORCH_CUDA_INDEX_URL],
        "cache_policy": "resumable_uv_cache",
        "min_compute_capability": "8.9",
        "max_compute_capability": "11.x",
        "fallback_profile": "cpu_optimized",
        "cuda_enabled": True,
    },
    "modern_cuda": {
        "id": "modern-cuda-managed",
        "version": "2",
        "profile": "modern_cuda",
        "backend": "stable_ts_cuda",
        "install_policy": "managed_local",
        "python_version": "3.11",
        "torch_version": "2.11.0+cu128",
        "dependency_lock": "requirements-local-subtitle-runtime.txt",
        "dependency_lock_sha256": RUNTIME_DEPENDENCY_LOCK_SHA256,
        "managed_sources": ["https://pypi.org/simple", PYTORCH_CUDA_INDEX_URL],
        "cache_policy": "resumable_uv_cache",
        "min_compute_capability": "7.5",
        "fallback_profile": "cpu_optimized",
        "cuda_enabled": True,
    },
    "legacy_pascal_cpu": {
        "id": "legacy-pascal-cpu-managed",
        "version": "2",
        "profile": "legacy_pascal_cpu",
        "backend": "stable_ts_cpu",
        "install_policy": "managed_local",
        "python_version": "3.11",
        "torch_version": "2.11.0",
        "dependency_lock": "requirements-local-subtitle-runtime.txt",
        "dependency_lock_sha256": RUNTIME_DEPENDENCY_LOCK_SHA256,
        "managed_sources": ["https://pypi.org/simple"],
        "cache_policy": "resumable_uv_cache",
        "min_compute_capability": "6.0",
        "fallback_profile": "cpu_optimized",
        "cuda_enabled": False,
        "reason": (
            "Pascal GPU is detected but the pinned CUDA wheel is not compatible; use CPU alignment."
        ),
    },
    "cpu_optimized": {
        "id": "cpu-optimized-managed",
        "version": "2",
        "profile": "cpu_optimized",
        "backend": "stable_ts_cpu",
        "install_policy": "managed_local",
        "python_version": "3.11",
        "torch_version": "2.11.0",
        "dependency_lock": "requirements-local-subtitle-runtime.txt",
        "dependency_lock_sha256": RUNTIME_DEPENDENCY_LOCK_SHA256,
        "managed_sources": ["https://pypi.org/simple"],
        "cache_policy": "resumable_uv_cache",
        "fallback_profile": "cpu_optimized",
        "cuda_enabled": False,
    },
}


def canonical_manifest_bytes(payload: Mapping[str, object]) -> bytes:
    """Return the exact stable byte representation covered by signatures."""

    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _runtime_signature_required() -> bool:
    explicit = os.getenv("INKFORGE_RUNTIME_REQUIRE_SIGNATURE", "").strip().lower()
    if explicit in {"1", "true", "yes"}:
        return True
    environment_channel = os.getenv("SUPEIYIN_BUILD_CHANNEL", "").strip().lower()
    if environment_channel == "stable":
        return True
    try:
        # Stable policy is a property of the signed/bundled application, not
        # of the shell that happened to launch it.  Reading BuildIdentity also
        # prevents an absent environment variable from silently weakening the
        # runtime supply-chain gate.
        from supeiyin.build_identity import current_build_identity

        return current_build_identity().build_channel.strip().lower() == "stable"
    except (ImportError, AttributeError, OSError, ValueError):
        return False


def _verify_runtime_manifest_signature(
    payload: Mapping[str, object],
    *,
    signature_path: Path,
    trusted_keys: Mapping[str, str],
) -> None:
    try:
        signature_payload = json.loads(signature_path.read_text(encoding="utf-8-sig"))
        algorithm = str(signature_payload.get("algorithm") or "").lower()
        key_id = str(signature_payload.get("key_id") or "")
        signature = base64.b64decode(
            str(signature_payload.get("signature") or ""),
            validate=True,
        )
        public_key = base64.b64decode(str(trusted_keys[key_id]), validate=True)
    except (OSError, KeyError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimePackManifestError(
            f"runtime manifest signature metadata is invalid: {exc}"
        ) from exc
    if algorithm != "ed25519":
        raise RuntimePackManifestError(
            f"runtime manifest signature algorithm is unsupported: {algorithm or '-'}"
        )
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise RuntimePackManifestError(
            f"runtime manifest signature verifier is unavailable: {exc}"
        ) from exc
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(
            signature,
            canonical_manifest_bytes(payload),
        )
    except InvalidSignature as exc:
        raise RuntimePackManifestError(
            "runtime manifest signature verification failed"
        ) from exc
    except ValueError as exc:
        raise RuntimePackManifestError(
            f"runtime manifest signature verifier is unavailable: {exc}"
        ) from exc


def _packaged_runtime_manifest_keys() -> dict[str, str]:
    try:
        payload = json.loads(
            DEFAULT_RUNTIME_MANIFEST_KEYS_PATH.read_text(encoding="utf-8-sig")
        )
    except (OSError, json.JSONDecodeError, TypeError):
        return {}
    keys = payload.get("keys") if isinstance(payload, dict) else None
    if not isinstance(keys, dict):
        return {}
    return {
        str(key_id): str(public_key)
        for key_id, public_key in keys.items()
        if str(key_id).strip() and str(public_key).strip()
    }


def _validate_runtime_pack_payload(
    payload: Mapping[str, object],
    *,
    strict_delivery: bool,
) -> list[dict[str, object]]:
    packs = payload.get("packs")
    if not isinstance(packs, list) or not packs:
        raise RuntimePackManifestError("runtime pack manifest contains no packs")
    if strict_delivery:
        if int(payload.get("schema_version") or 0) < 2:
            raise RuntimePackManifestError("runtime pack manifest schema_version must be >= 2")
        if int(payload.get("runtime_schema") or 0) < 1:
            raise RuntimePackManifestError("runtime pack manifest has no runtime_schema")
    result: list[dict[str, object]] = []
    seen_ids: set[str] = set()
    seen_profiles: set[str] = set()
    for raw in packs:
        if not isinstance(raw, dict):
            raise RuntimePackManifestError("runtime pack entry must be an object")
        item = dict(raw)
        profile = str(item.get("profile") or "").strip()
        if not profile:
            raise RuntimePackManifestError("runtime pack entry has no profile")
        if profile in seen_profiles:
            raise RuntimePackManifestError(f"duplicate runtime profile: {profile}")
        seen_profiles.add(profile)
        pack_id = str(item.get("id") or "").strip()
        if pack_id:
            if pack_id in seen_ids:
                raise RuntimePackManifestError(f"duplicate runtime pack id: {pack_id}")
            seen_ids.add(pack_id)
        install_policy = str(item.get("install_policy") or "").strip()
        if install_policy == "managed_local":
            required_managed_text = (
                "id",
                "version",
                "backend",
                "python_version",
                "torch_version",
                "dependency_lock",
                "dependency_lock_sha256",
                "cache_policy",
                "fallback_profile",
            )
            missing = [
                name
                for name in required_managed_text
                if not str(item.get(name) or "").strip()
            ]
            if missing:
                raise RuntimePackManifestError(
                    f"managed runtime profile {profile} has no {missing[0]}"
                )
            lock_sha256 = str(item["dependency_lock_sha256"]).lower()
            if len(lock_sha256) != 64 or any(
                character not in "0123456789abcdef" for character in lock_sha256
            ):
                raise RuntimePackManifestError(
                    f"managed runtime profile {profile} has invalid dependency_lock_sha256"
                )
            sources = item.get("managed_sources")
            if not isinstance(sources, list) or not sources:
                raise RuntimePackManifestError(
                    f"managed runtime profile {profile} has no managed_sources"
                )
            parsed_sources = [urlparse(str(source)) for source in sources]
            if any(
                parsed.scheme.lower() != "https" or not parsed.hostname
                for parsed in parsed_sources
            ):
                raise RuntimePackManifestError(
                    f"managed runtime profile {profile} sources must use HTTPS"
                )
            if "download_url" in item and not str(item.get("download_url") or "").strip():
                raise RuntimePackManifestError(
                    f"managed runtime profile {profile} contains an empty download_url placeholder"
                )
        if strict_delivery:
            required_text = (
                "id",
                "version",
                "backend",
                "install_policy",
                "download_url",
                "sha256",
                "python_version",
                "torch_version",
                "app_version_min",
                "app_version_max",
                "rollback_version",
            )
            missing = [name for name in required_text if not str(item.get(name) or "").strip()]
            if missing:
                raise RuntimePackManifestError(
                    f"runtime profile {profile} has no {missing[0]}"
                )
            urls = [
                str(item["download_url"]),
                *[str(url) for url in (item.get("mirrors") or [])],
            ]
            if any(not url.lower().startswith("https://") for url in urls):
                raise RuntimePackManifestError(
                    f"runtime profile {profile} download URLs must use HTTPS"
                )
            parsed_urls = [urlparse(url) for url in urls]
            if any(not parsed.hostname for parsed in parsed_urls):
                raise RuntimePackManifestError(
                    f"runtime profile {profile} download URLs have no host"
                )
            primary_host = str(parsed_urls[0].hostname or "").lower()
            if len(parsed_urls) < 2 or not any(
                str(parsed.hostname or "").lower() != primary_host
                for parsed in parsed_urls[1:]
            ):
                raise RuntimePackManifestError(
                    f"runtime profile {profile} has no independent HTTPS mirror"
                )
            sha256 = str(item["sha256"]).lower()
            if len(sha256) != 64 or any(char not in "0123456789abcdef" for char in sha256):
                raise RuntimePackManifestError(
                    f"runtime profile {profile} has invalid sha256"
                )
            if int(item.get("size_bytes") or 0) <= 0:
                raise RuntimePackManifestError(
                    f"runtime profile {profile} has invalid size_bytes"
                )
            if int(item.get("unpacked_size_bytes") or 0) <= 0:
                raise RuntimePackManifestError(
                    f"runtime profile {profile} has invalid unpacked_size_bytes"
                )
            runtime_schema_min = int(item.get("runtime_schema_min") or 0)
            runtime_schema_max = int(item.get("runtime_schema_max") or 0)
            if runtime_schema_min <= 0 or runtime_schema_max < runtime_schema_min:
                raise RuntimePackManifestError(
                    f"runtime profile {profile} has invalid runtime_schema compatibility"
                )
            if bool(item.get("cuda_enabled")) and not str(
                item.get("minimum_driver_version") or ""
            ).strip():
                raise RuntimePackManifestError(
                    f"runtime profile {profile} has no minimum_driver_version"
                )
        result.append(item)
    return result


def load_runtime_packs(
    manifest_path: Path | str = DEFAULT_RUNTIME_PACK_MANIFEST_PATH,
    *,
    signature_path: Path | str | None = None,
    trusted_keys: Mapping[str, str] | None = None,
    require_signature: bool | None = None,
    strict_delivery: bool | None = None,
) -> dict[str, dict[str, object]]:
    """Load runtime profiles and enforce signed immutable delivery in stable builds."""

    path = Path(manifest_path)
    require_signature = (
        _runtime_signature_required()
        if require_signature is None
        else bool(require_signature)
    )
    strict_delivery = require_signature if strict_delivery is None else bool(strict_delivery)
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, TypeError) as exc:
        if require_signature or strict_delivery:
            raise RuntimePackManifestError(
                f"runtime pack manifest could not be loaded: {exc}"
            ) from exc
        return {key: dict(value) for key, value in _BUILTIN_RUNTIME_PACKS.items()}
    if not isinstance(payload, dict):
        raise RuntimePackManifestError("runtime pack manifest root must be an object")
    resolved_signature_path = (
        Path(signature_path)
        if signature_path is not None
        else path.with_name(path.name + ".sig")
    )
    keys = _packaged_runtime_manifest_keys()
    if trusted_keys is not None:
        keys.update({str(key): str(value) for key, value in trusted_keys.items()})
    signature_verified = False
    if resolved_signature_path.is_file():
        _verify_runtime_manifest_signature(
            payload,
            signature_path=resolved_signature_path,
            trusted_keys=keys,
        )
        signature_verified = True
    elif require_signature:
        raise RuntimePackManifestError("runtime manifest signature is missing")
    validated_packs = _validate_runtime_pack_payload(
        payload,
        strict_delivery=strict_delivery,
    )
    result: dict[str, dict[str, object]] = {
        str(item["profile"]): {
            **item,
            "_manifest_signature_verified": signature_verified,
        }
        for item in validated_packs
    }
    for profile, fallback in _BUILTIN_RUNTIME_PACKS.items():
        result.setdefault(profile, dict(fallback))
    return result


def _comparable_version(value: str, *, wildcard_high: bool = False) -> tuple[int, ...]:
    parts: list[int] = []
    for raw in str(value).strip().split("."):
        lowered = raw.strip().lower()
        if lowered in {"x", "*"}:
            parts.append(1_000_000 if wildcard_high else 0)
            continue
        digits = "".join(character for character in lowered if character.isdigit())
        if not digits:
            raise RuntimePackManifestError(f"invalid compatibility version: {value}")
        parts.append(int(digits))
    return tuple((parts + [0, 0, 0, 0])[:4])


def _current_app_version() -> str:
    explicit = os.getenv("SUPEIYIN_PRODUCT_VERSION", "").strip()
    if explicit:
        return explicit
    try:
        from supeiyin import __version__

        return str(__version__)
    except (ImportError, AttributeError):
        return "0.0.0"


def ensure_runtime_pack_compatible(
    pack: Mapping[str, object],
    *,
    app_version: str | None = None,
    runtime_schema: int = RUNTIME_SCHEMA_VERSION,
    driver_version: str | None = None,
) -> None:
    """Reject an immutable runtime pack before any large download begins."""

    actual_app = app_version or _current_app_version()
    minimum_app = str(pack.get("app_version_min") or "").strip()
    maximum_app = str(pack.get("app_version_max") or "").strip()
    if minimum_app and _comparable_version(actual_app) < _comparable_version(minimum_app):
        raise RuntimePackManifestError(
            f"runtime pack app version is incompatible: {actual_app} < {minimum_app}"
        )
    if maximum_app and _comparable_version(actual_app) > _comparable_version(
        maximum_app,
        wildcard_high=True,
    ):
        raise RuntimePackManifestError(
            f"runtime pack app version is incompatible: {actual_app} > {maximum_app}"
        )

    minimum_schema = int(pack.get("runtime_schema_min") or 0)
    maximum_schema = int(pack.get("runtime_schema_max") or 0)
    if (minimum_schema or maximum_schema) and not (
        minimum_schema <= int(runtime_schema) <= maximum_schema
    ):
        raise RuntimePackManifestError(
            "runtime pack runtime schema is incompatible: "
            f"{runtime_schema} not in [{minimum_schema}, {maximum_schema}]"
        )

    minimum_driver = str(pack.get("minimum_driver_version") or "").strip()
    if bool(pack.get("cuda_enabled")) and minimum_driver:
        actual_driver = driver_version or _nvidia_driver_version()
        if not actual_driver or _comparable_version(actual_driver) < _comparable_version(
            minimum_driver
        ):
            raise RuntimePackManifestError(
                "runtime pack NVIDIA driver is incompatible: "
                f"{actual_driver or 'not detected'} < {minimum_driver}"
            )


def runtime_pack_for_profile(
    profile: str | None = None,
    *,
    manifest_path: Path | str = DEFAULT_RUNTIME_PACK_MANIFEST_PATH,
) -> dict[str, object]:
    selected = str(profile or runtime_profile())
    packs = load_runtime_packs(manifest_path)
    pack = dict(packs.get(selected, packs["cpu_optimized"]))
    ensure_runtime_pack_compatible(pack)
    return pack


def auto_cuda_requested() -> bool:
    """Choose CUDA only when the installed GPU is supported by the runtime wheels."""
    # Do not let a stale environment variable force an incompatible CUDA
    # install or make bootstrap health fail on Pascal/CPU-only machines.
    selected_profile = runtime_profile()
    if not bool(_BUILTIN_RUNTIME_PACKS[selected_profile].get("cuda_enabled")):
        return False
    if "INKFORGE_SUBTITLE_ENABLE_CUDA" in os.environ:
        return _cuda_torch_install_enabled()
    return bool(_BUILTIN_RUNTIME_PACKS[selected_profile].get("cuda_enabled"))


def _nvidia_gpu_available() -> bool:
    detector = CachedGpuDetector(ttl_seconds=0, timeout_seconds=3.0)
    return detector.detect(force=True).available


def prepare_alignment_environment(
    manager: ResourceManager,
    *,
    require_runtime_python: bool,
    progress: Callable[[str], None] | None = None,
) -> None:
    check_operation()
    missing_required = manager.missing_required()
    for status in missing_required:
        check_operation()
        if not status.definition.url:
            raise FileNotFoundError(f"缺少必需资源且没有下载地址: {status.label} -> {status.path}")
        if progress:
            progress(f"下载资源: {status.label}")
        manager.download_resource(status.id)

    if require_runtime_python and not manager.runtime_python_path().exists():
        if progress:
            progress("安装字幕运行环境")
        manager.install_alignment_runtime(progress=progress)
    elif require_runtime_python:
        health = manager.alignment_runtime_health()
        if not health.ready:
            if progress:
                progress(f"修复字幕运行环境: {health.message}")
            manager.install_alignment_runtime(progress=progress)


def _create_runtime_venv(
    venv_dir: Path,
    base_python: Path,
    progress: Callable[[str], None] | None,
    log_path: Path,
) -> None:
    label = (
        "创建托管 Python 环境"
        if _is_managed_runtime_python(base_python)
        else "创建运行环境"
    )
    command = [str(base_python), "-m", "venv", "--copies", str(venv_dir)]
    try:
        _run_install_step(command, progress, label, log_path=log_path)
    except RuntimeError as first_error:
        # Windows security products sometimes quarantine the temporary
        # ensurepip wheels created by venv. Recreate the environment without
        # pip so the bundled uv path can seed packages directly; the fallback
        # keeps the active runtime untouched and exposes the original cause in
        # the install log.
        _append_install_log(
            log_path,
            f"[{label}] standard venv failed; retrying --without-pip: {first_error}\n",
        )
        shutil.rmtree(venv_dir, ignore_errors=True)
        fallback = [
            str(base_python),
            "-m",
            "venv",
            "--without-pip",
            "--copies",
            str(venv_dir),
        ]
        try:
            _run_install_step(fallback, progress, f"{label}（不内置 pip 回退）", log_path=log_path)
        except RuntimeError as fallback_error:
            raise RuntimeError(
                f"{label}失败；标准 venv 与 --without-pip 回退均失败: {fallback_error}"
            ) from first_error


def _prepare_runtime_python(
    runtime_dir: Path,
    progress: Callable[[str], None] | None,
    log_path: Path,
) -> Path:
    uv_command = _uv_command()
    if not uv_command:
        return Path(_host_python_command()[0])

    managed_root = runtime_dir / "managed-python"
    existing = _find_managed_runtime_python(managed_root)
    if existing is not None and _python_can_start(existing):
        if progress:
            progress(f"复用托管 Python: {existing}")
        return existing

    managed_root.mkdir(parents=True, exist_ok=True)
    command = [
        *uv_command,
        "python",
        "install",
        "--install-dir",
        str(managed_root),
        "--no-bin",
    ]
    if os.name == "nt":
        command.append("--no-registry")
    command.append("3.11")
    _run_install_step(
        command,
        progress,
        "安装托管 Python",
        env=_uv_runtime_environment(runtime_dir),
        log_path=log_path,
    )
    installed = _find_managed_runtime_python(managed_root)
    if installed is None:
        raise RuntimeError(f"托管 Python 安装完成但找不到解释器: {managed_root}")
    if not _python_can_start(installed):
        raise RuntimeError(
            "托管 Python 已下载但无法启动；请确认 Windows 版本受支持、"
            "Microsoft Visual C++ x64 运行库可用，并检查安全软件拦截。"
        )
    return installed


def _find_managed_runtime_python(managed_root: Path) -> Path | None:
    names = ("python.exe",) if os.name == "nt" else ("python3.11", "python3", "python")
    for name in names:
        candidates = sorted(
            (
                path
                for path in managed_root.rglob(name)
                if path.is_file() and "install" not in path.parts[-2:]
            ),
            key=lambda path: (len(path.parts), str(path)),
        )
        if candidates:
            return candidates[0]
    return None


def _is_managed_runtime_python(python_path: Path) -> bool:
    return "managed-python" in {part.lower() for part in python_path.parts}


def _install_runtime_requirements(
    runtime_python: Path,
    requirements: Path,
    runtime_dir: Path,
    progress: Callable[[str], None] | None,
    log_path: Path,
) -> None:
    bundled_wheels = _bundled_runtime_wheels()
    uv_command = _uv_command()
    if uv_command:
        _run_install_step(
            [
                *uv_command,
                "pip",
                "install",
                "--python",
                str(runtime_python),
                "--no-deps",
                *(str(wheel) for wheel in bundled_wheels),
            ],
            progress,
            "安装内置字幕对齐组件",
            env=_uv_runtime_environment(runtime_dir),
            log_path=log_path,
        )
        _run_install_step(
            [
                *uv_command,
                "pip",
                "install",
                "--python",
                str(runtime_python),
                "-r",
                str(requirements),
                "--require-hashes",
                "--no-deps",
                "--only-binary",
                ":all:",
            ],
            progress,
            "安装字幕依赖",
            env=_uv_runtime_environment(runtime_dir),
            log_path=log_path,
        )
        return

    _ensure_runtime_pip(runtime_python, progress, log_path)
    _run_install_step(
        [str(runtime_python), "-m", "pip", "install", "--upgrade", "pip<27"],
        progress,
        "更新 pip",
        log_path=log_path,
    )
    _run_install_step(
        [
            str(runtime_python),
            "-m",
            "pip",
            "install",
            "setuptools<82",
            "wheel",
            "packaging",
        ],
        progress,
        "固定基础依赖",
        log_path=log_path,
    )
    _run_install_step(
        [
            str(runtime_python),
            "-m",
            "pip",
            "install",
            "--no-deps",
            *(str(wheel) for wheel in bundled_wheels),
        ],
        progress,
        "安装内置字幕对齐组件",
        log_path=log_path,
    )
    _run_install_step(
        [
            str(runtime_python),
            "-m",
            "pip",
            "install",
            "-r",
            str(requirements),
            "--require-hashes",
            "--no-deps",
            "--only-binary",
            ":all:",
        ],
        progress,
        "安装字幕依赖",
        log_path=log_path,
    )


def _bundled_runtime_wheels() -> tuple[Path, ...]:
    wheels: list[Path] = []
    for pattern in BUNDLED_RUNTIME_WHEELS:
        candidates = sorted(DEFAULT_RUNTIME_WHEELHOUSE.glob(pattern))
        if len(candidates) != 1:
            raise FileNotFoundError(
                "内置字幕组件缺失或版本不唯一: "
                f"{DEFAULT_RUNTIME_WHEELHOUSE / pattern}"
            )
        wheels.append(candidates[0])
    return tuple(wheels)


def _install_cuda_torch(
    runtime_python: Path,
    runtime_dir: Path,
    progress: Callable[[str], None] | None,
    log_path: Path,
) -> None:
    if progress:
        progress("安装固定版 CUDA 12.8 字幕加速依赖（首次安装下载体积较大）")
    uv_command = _uv_command()
    if uv_command:
        command = [
            *uv_command,
            "pip",
            "install",
            "--python",
            str(runtime_python),
            "--reinstall",
            "--no-deps",
            *PYTORCH_CUDA_PACKAGES,
            "--index-url",
            PYTORCH_CUDA_INDEX_URL,
        ]
        environment = _uv_runtime_environment(runtime_dir)
    else:
        _ensure_runtime_pip(runtime_python, progress, log_path)
        command = [
            str(runtime_python),
            "-m",
            "pip",
            "install",
            "--upgrade",
            "--force-reinstall",
            "--no-deps",
            *PYTORCH_CUDA_PACKAGES,
            "--index-url",
            PYTORCH_CUDA_INDEX_URL,
        ]
        environment = _external_python_environment()
    _run_install_step(
        command,
        progress,
        "安装 CUDA 字幕加速依赖",
        env=environment,
        log_path=log_path,
    )


def _ensure_runtime_pip(
    runtime_python: Path,
    progress: Callable[[str], None] | None,
    log_path: Path,
) -> None:
    if _runtime_pip_available(runtime_python):
        return
    _run_install_step(
        [str(runtime_python), "-m", "ensurepip", "--upgrade"],
        progress,
        "修复 pip",
        log_path=log_path,
    )
    if not _runtime_pip_available(runtime_python):
        raise RuntimeError(
            f"运行环境缺少 pip，且 ensurepip 修复失败。请打开安装日志排查: {log_path}"
        )


def _runtime_pip_available(runtime_python: Path) -> bool:
    try:
        completed = partial(run_probe, launch_context=_external_python_dll_context)(
            [str(runtime_python), "-m", "pip", "--version"],
            env=_external_python_environment(),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=15,
            check=False,
            **_hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f}{unit}" if unit != "B" else f"{int(value)}B"
        value /= 1024
    return f"{size}B"


class CachedGpuDetector:
    def __init__(
        self,
        *,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        ttl_seconds: float = 60.0,
        timeout_seconds: float = 2.0,
    ) -> None:
        self.runner = runner
        self.ttl_seconds = ttl_seconds
        self.timeout_seconds = timeout_seconds
        self._last_status: GpuStatus | None = None
        self._last_success: GpuStatus | None = None
        self._last_checked = 0.0

    def detect(self, *, force: bool = False) -> GpuStatus:
        now = time.monotonic()
        if (
            not force
            and self._last_status is not None
            and now - self._last_checked <= self.ttl_seconds
        ):
            return GpuStatus(self._last_status.available, self._last_status.message, cached=True)

        command = _nvidia_smi_command()
        if not command:
            status = GpuStatus(False, "未找到 nvidia-smi")
            self._store(status)
            return status

        try:
            completed = self.runner(
                [command, "--query-gpu=name", "--format=csv,noheader"],
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            if self._last_success is not None:
                return GpuStatus(
                    self._last_success.available,
                    f"{self._last_success.message}（沿用缓存，nvidia-smi 本次超时）",
                    cached=True,
                )
            status = GpuStatus(False, f"GPU 检测超时: {exc}")
            self._store(status)
            return status
        except (OSError, subprocess.SubprocessError) as exc:
            if self._last_success is not None:
                return GpuStatus(
                    self._last_success.available,
                    f"{self._last_success.message}（沿用缓存，本次检测失败）",
                    cached=True,
                )
            status = GpuStatus(False, f"GPU 检测失败: {exc}")
            self._store(status)
            return status

        name = completed.stdout.strip().splitlines()[0] if completed.stdout.strip() else ""
        if completed.returncode == 0 and name:
            status = GpuStatus(True, name)
        else:
            detail = completed.stderr.strip() or "未检测到 NVIDIA GPU"
            status = GpuStatus(False, detail)
        self._store(status)
        return status

    def _store(self, status: GpuStatus) -> None:
        self._last_status = status
        self._last_checked = time.monotonic()
        if status.available:
            self._last_success = status


_DEFAULT_GPU_DETECTOR = CachedGpuDetector()


def detect_cuda() -> tuple[bool, str]:
    status = _DEFAULT_GPU_DETECTOR.detect()
    return status.available, status.message


def _nvidia_smi_command() -> str:
    found = shutil.which("nvidia-smi")
    if found:
        return found
    if platform.system().lower() == "windows":
        candidates = [
            Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "nvidia-smi.exe",
            Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
            / "NVIDIA Corporation"
            / "NVSMI"
            / "nvidia-smi.exe",
        ]
        for candidate in candidates:
            if candidate.exists():
                return str(candidate)
    return ""


def _nvidia_compute_capability() -> tuple[int, int] | None:
    command = _nvidia_smi_command()
    if not command:
        return None
    try:
        completed = run_probe(
            [command, "--query-gpu=compute_cap", "--format=csv,noheader"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=3,
            check=False,
            **_hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    raw = next((line.strip() for line in completed.stdout.splitlines() if line.strip()), "")
    try:
        major, minor = raw.split(".", 1)
        return int(major), int(minor)
    except (ValueError, TypeError):
        return None


def _nvidia_driver_version() -> str | None:
    command = _nvidia_smi_command()
    if not command:
        return None
    try:
        completed = run_probe(
            [command, "--query-gpu=driver_version", "--format=csv,noheader"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=3,
            check=False,
            **_hidden_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return next(
        (line.strip() for line in completed.stdout.splitlines() if line.strip()),
        None,
    )


def summarize_statuses(statuses: Iterable[ResourceStatus]) -> str:
    parts = []
    for status in statuses:
        size = format_bytes(status.size_bytes) if status.size_bytes else "未安装"
        state = {
            "available": "已安装",
            "missing": "未安装",
            "corrupt": "需修复",
        }.get(status.state, status.state)
        description = status.definition.description.strip()
        line = f"{status.label}：{state}（{size}）"
        if description:
            line += f"\n  {description}"
        if status.message and status.message not in {"可用", "文件不存在"}:
            line += f"\n  当前状态：{status.message}"
        parts.append(line)
    return "\n".join(parts)
