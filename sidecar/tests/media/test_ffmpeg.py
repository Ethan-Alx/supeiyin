from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from supeiyin.media.ffmpeg import ensure_ffmpeg_path


def test_ensure_ffmpeg_downloads_to_app_resource_directory(
    tmp_path: Path,
    monkeypatch,
) -> None:
    data_dir = tmp_path / "com.inkforge.supeiyin" / "sidecar"
    expected_runtime_dir = tmp_path / "com.inkforge.supeiyin" / "resources"
    expected_ffmpeg = expected_runtime_dir / "bin" / "ffmpeg.exe"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-local-app-data"))
    monkeypatch.setattr("supeiyin.media.ffmpeg.shutil.which", lambda _name: None)

    class FakeResourceManager:
        def __init__(self, *, runtime_dir: Path) -> None:
            self.runtime_dir = Path(runtime_dir)

        def scan(self):
            assert self.runtime_dir == expected_runtime_dir
            return {
                "ffmpeg": SimpleNamespace(
                    state="missing",
                    path=expected_ffmpeg,
                )
            }

        def download_resource(self, resource_id: str):
            assert resource_id == "ffmpeg"
            expected_ffmpeg.parent.mkdir(parents=True)
            expected_ffmpeg.write_bytes(b"fake ffmpeg")
            return SimpleNamespace(path=expected_ffmpeg)

    monkeypatch.setattr("supeiyin.media.ffmpeg.ResourceManager", FakeResourceManager)

    assert ensure_ffmpeg_path(data_dir) == expected_ffmpeg
