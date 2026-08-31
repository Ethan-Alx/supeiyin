from __future__ import annotations

from pathlib import Path

import supeiyin.api.main as main_module


def test_bootstrap_cli_does_not_require_session_token(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[Path, Path | None, bool, str]] = []
    ffmpeg = tmp_path / "app" / "resources" / "bin" / "ffmpeg.exe"
    ffmpeg.parent.mkdir(parents=True)
    ffmpeg.write_bytes(b"ffmpeg")

    def fake_bootstrap(runtime_dir, *, ffmpeg_path, enable_cuda, model):
        calls.append((runtime_dir, ffmpeg_path, enable_cuda, model))

    monkeypatch.delenv("SUPEIYIN_SESSION_TOKEN", raising=False)
    monkeypatch.setattr(main_module, "bootstrap_subtitle_runtime", fake_bootstrap)

    code = main_module.main(
        [
            "--bootstrap-runtime",
            "--runtime-dir",
            str(tmp_path / "runtime"),
            "--ffmpeg-path",
            str(ffmpeg),
            "--enable-cuda",
            "--model",
            "base",
        ]
    )

    assert code == 0
    assert calls == [(tmp_path / "runtime", ffmpeg, True, "base")]


def test_bootstrap_cli_uses_auto_cuda_when_flag_is_omitted(tmp_path: Path, monkeypatch) -> None:
    calls: list[bool | None] = []

    def fake_bootstrap(runtime_dir, *, ffmpeg_path, enable_cuda, model):
        calls.append(enable_cuda)

    monkeypatch.delenv("SUPEIYIN_SESSION_TOKEN", raising=False)
    monkeypatch.setattr(main_module, "bootstrap_subtitle_runtime", fake_bootstrap)

    code = main_module.main(
        [
            "--bootstrap-runtime",
            "--runtime-dir",
            str(tmp_path / "runtime"),
        ]
    )

    assert code == 0
    assert calls == [None]


def test_bootstrap_cache_cleanup_keeps_runtime_and_model(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime"
    cache_file = runtime / "uv-cache" / "archive" / "torch.whl"
    python_file = runtime / "python_env" / "Scripts" / "python.exe"
    model_file = runtime / "models" / "base.pt"
    for path in (cache_file, python_file, model_file):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"data")

    removed = main_module.cleanup_bootstrap_cache(runtime)

    assert removed > 0
    assert not (runtime / "uv-cache").exists()
    assert python_file.exists()
    assert model_file.exists()
