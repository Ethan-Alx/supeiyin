from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Protocol


class ResourceStatus(Protocol):
    state: str
    path: Path


class ResourceManagerProtocol(Protocol):
    def scan(self) -> dict[str, ResourceStatus]: ...

    def download_resource(self, resource_id: str) -> ResourceStatus: ...


try:
    from local_subtitle_aligner.runtime import ResourceManager
except Exception:  # pragma: no cover - exercised only in broken packaged runtimes
    ResourceManager = None  # type: ignore[assignment]


class FfmpegUnavailableError(RuntimeError):
    """Raised when MP3 merging cannot get a usable FFmpeg binary."""


def resolve_ffmpeg_path(data_dir: Path, *, explicit: Path | None = None) -> Path | None:
    data_dir = Path(data_dir)
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(Path(explicit))
    candidates.extend(
        [
            data_dir.parent / "resources" / "bin" / "ffmpeg.exe",
            data_dir.parent / "resources" / "ffmpeg" / "ffmpeg.exe",
            data_dir / "resources" / "bin" / "ffmpeg.exe",
            data_dir / "resources" / "ffmpeg" / "ffmpeg.exe",
        ]
    )
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.extend(
            [
                Path(local_app_data) / "InkForgeSubtitleAligner" / "bin" / "ffmpeg.exe",
                Path(local_app_data)
                / "InkForgeSubtitleAligner"
                / "runtime"
                / "bin"
                / "ffmpeg.exe",
            ]
        )
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        candidates.append(Path(system_ffmpeg))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def ensure_ffmpeg_path(data_dir: Path, *, explicit: Path | None = None) -> Path:
    existing = resolve_ffmpeg_path(data_dir, explicit=explicit)
    if existing is not None:
        return existing
    if ResourceManager is None:
        raise FfmpegUnavailableError(
            "FFmpeg is missing and the bundled resource manager is unavailable"
        )
    resources_dir = Path(data_dir).parent / "resources"
    manager: ResourceManagerProtocol = ResourceManager(runtime_dir=resources_dir)
    status = manager.scan().get("ffmpeg")
    if status is not None and status.state == "available" and Path(status.path).is_file():
        return Path(status.path)
    downloaded = manager.download_resource("ffmpeg")
    path = Path(downloaded.path)
    if not path.is_file():
        raise FfmpegUnavailableError(f"FFmpeg download did not create a usable file: {path}")
    return path
