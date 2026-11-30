import math
import struct
import subprocess
import tracemalloc
import wave
from pathlib import Path

import pytest
from mutagen.mp3 import MP3

from supeiyin.media.audio import (
    AudioInfo,
    AudioPart,
    AudioValidationError,
    FfmpegMerger,
    merge_audio,
    validate_audio,
)


def write_tone(path: Path, duration_seconds: float, frequency: float = 440) -> None:
    sample_rate = 24_000
    frame_count = int(sample_rate * duration_seconds)
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(sample_rate)
        frames = bytearray()
        for index in range(frame_count):
            sample = int(6_000 * math.sin(2 * math.pi * frequency * index / sample_rate))
            frames.extend(struct.pack("<h", sample))
        stream.writeframes(frames)


def test_validator_rejects_html_saved_as_mp3(tmp_path: Path) -> None:
    fake_audio = tmp_path / "bad.mp3"
    fake_audio.write_text("<html>Azure proxy error</html>", encoding="utf-8")

    with pytest.raises(AudioValidationError, match="HTML"):
        validate_audio(fake_audio)


@pytest.mark.parametrize("actual_data_bytes", [0, 101])
def test_wav_declared_duration_does_not_hide_missing_frames(tmp_path, actual_data_bytes):
    path = tmp_path / "incomplete.wav"
    declared = 60 * 24000 * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + declared,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        24000,
        48000,
        2,
        16,
        b"data",
        declared,
    )
    path.write_bytes(header + b"\0" * actual_data_bytes)
    with pytest.raises(AudioValidationError, match="truncated"):
        validate_audio(path)


def test_large_wav_validation_has_bounded_python_memory(tmp_path):
    path = tmp_path / "large.wav"
    byte_count = 8 * 1024 * 1024
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        for _ in range(byte_count // 65536):
            stream.writeframesraw(b"\0" * 65536)
    tracemalloc.start()
    try:
        info = validate_audio(path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert info.duration_seconds == pytest.approx(byte_count / 48000)
    assert peak < 2 * 1024 * 1024


def test_large_mp3_frame_validation_has_bounded_python_memory(tmp_path):
    path = tmp_path / "large.mp3"
    # MPEG-2 Layer III, 144 kbps / 24 kHz: 432 bytes per frame.
    frame = bytes.fromhex("fff3d4c0") + bytes(428)
    with path.open("wb") as stream:
        for _ in range(200):
            stream.write(frame * 100)
    assert MP3(path).info.length > 100
    tracemalloc.start()
    try:
        info = validate_audio(path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert info.duration_seconds > 100
    assert peak < 2 * 1024 * 1024


def test_validator_rejects_truncated_mp3_that_mutagen_still_parses(
    tmp_path: Path,
) -> None:
    ffmpeg = Path(__file__).parents[3] / "src-tauri" / "resources" / "ffmpeg.exe"
    if not ffmpeg.is_file():
        pytest.skip("bundled ffmpeg is unavailable")
    complete = tmp_path / "complete.mp3"
    subprocess.run(
        [
            str(ffmpeg),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-ar",
            "24000",
            "-ac",
            "1",
            "-b:a",
            "160k",
            "-y",
            str(complete),
        ],
        check=True,
    )
    truncated = tmp_path / "truncated.mp3"
    truncated.write_bytes(complete.read_bytes()[:-500])

    assert MP3(truncated).info.length > 1.5
    assert validate_audio(complete).duration_seconds > 1.5
    with pytest.raises(AudioValidationError, match="truncated"):
        validate_audio(truncated)


def test_merge_refuses_missing_sequence(tmp_path: Path) -> None:
    first = tmp_path / "001.wav"
    third = tmp_path / "003.wav"
    write_tone(first, 0.1)
    write_tone(third, 0.1)

    with pytest.raises(AudioValidationError, match="sequence"):
        merge_audio(
            [AudioPart(1, first), AudioPart(3, third)],
            tmp_path / "full.wav",
        )


def test_wav_merge_preserves_order_and_total_duration(tmp_path: Path) -> None:
    first = tmp_path / "001.wav"
    second = tmp_path / "002.wav"
    write_tone(first, 0.2, 330)
    write_tone(second, 0.3, 550)

    result = merge_audio(
        [AudioPart(2, second), AudioPart(1, first)],
        tmp_path / "full.wav",
    )

    assert result.part_count == 2
    assert result.duration_seconds == pytest.approx(0.5, abs=0.01)
    assert validate_audio(tmp_path / "full.wav").duration_seconds == pytest.approx(0.5, abs=0.01)


def test_ffmpeg_merger_orders_mp3_parts_and_cleans_manifest(tmp_path: Path) -> None:
    first = tmp_path / "001.mp3"
    second = tmp_path / "002.mp3"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    seen_manifest = ""

    def validator(path: Path) -> AudioInfo:
        durations = {"001.mp3": 0.2, "002.mp3": 0.3}
        duration = durations.get(path.name, 0.5)
        return AudioInfo(path, "mp3", path.stat().st_size, duration)

    def runner(command: list[str]) -> None:
        nonlocal seen_manifest
        manifest_path = Path(command[command.index("-i") + 1])
        seen_manifest = manifest_path.read_text(encoding="utf-8")
        Path(command[-1]).write_bytes(b"merged")

    merger = FfmpegMerger(
        ffmpeg_path=Path("C:/tools/ffmpeg.exe"),
        validator=validator,
        runner=runner,
    )

    result = merger.merge(
        [AudioPart(2, second), AudioPart(1, first)],
        tmp_path / "full.mp3",
    )

    assert seen_manifest.index("001.mp3") < seen_manifest.index("002.mp3")
    assert result.duration_seconds == pytest.approx(0.5)
    assert not list(tmp_path.glob("*.concat.txt"))
    assert not list(tmp_path.glob("*.part.mp3"))
