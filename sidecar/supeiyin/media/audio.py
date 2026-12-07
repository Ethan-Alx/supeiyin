from __future__ import annotations

import os
import subprocess
import wave
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from mutagen import MutagenError
from mutagen.mp3 import MP3

from supeiyin.media.atomic import atomic_replace


class AudioValidationError(ValueError):
    """Raised when a chunk or merged audio file is incomplete or malformed."""


@dataclass(frozen=True, slots=True)
class AudioPart:
    sequence: int
    path: Path


@dataclass(frozen=True, slots=True)
class AudioInfo:
    path: Path
    format: str
    byte_size: int
    duration_seconds: float


@dataclass(frozen=True, slots=True)
class MergeResult:
    output_path: Path
    part_count: int
    duration_seconds: float


AudioValidator = Callable[[Path], AudioInfo]
CommandRunner = Callable[[list[str]], None]


def validate_audio(path: Path) -> AudioInfo:
    path = Path(path)
    if not path.is_file():
        raise AudioValidationError(f"audio file does not exist: {path}")
    byte_size = path.stat().st_size
    if byte_size == 0:
        raise AudioValidationError("audio file is empty")
    with path.open("rb") as source:
        prefix = source.read(256).lstrip().lower()
    if prefix.startswith((b"<html", b"<!doctype html")):
        raise AudioValidationError("audio response contains HTML instead of audio")
    suffix = path.suffix.lower()
    if suffix == ".part" and len(path.suffixes) >= 2:
        suffix = path.suffixes[-2].lower()
    try:
        if suffix == ".wav":
            with wave.open(str(path), "rb") as stream:
                frame_rate = stream.getframerate()
                if frame_rate <= 0:
                    raise AudioValidationError("WAV frame rate is invalid")
                frame_count = stream.getnframes()
                frame_size = stream.getnchannels() * stream.getsampwidth()
                decoded_bytes = 0
                while block := stream.readframes(65536):
                    decoded_bytes += len(block)
                if decoded_bytes != frame_count * frame_size:
                    raise AudioValidationError("WAV frame stream is truncated or malformed")
                duration = frame_count / frame_rate
            format_name = "wav"
        elif suffix == ".mp3":
            duration = float(MP3(path).info.length)
            _validate_mp3_frame_tail(path)
            format_name = "mp3"
        else:
            raise AudioValidationError(f"unsupported audio extension: {suffix}")
    except (MutagenError, wave.Error, EOFError) as exc:
        raise AudioValidationError(f"audio file cannot be decoded: {path.name}") from exc
    if duration <= 0:
        raise AudioValidationError("audio duration is zero")
    return AudioInfo(path, format_name, byte_size, duration)


def _validate_mp3_frame_tail(path: Path) -> None:
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        offset = _id3v2_payload_end(stream.read(10), file_size=size)
        stream.seek(offset)
        prefix = stream.read(8195)
        first = next(
            (
                index
                for index in range(min(8192, max(0, len(prefix) - 3)))
                if _mp3_frame_length(prefix, index) is not None
            ),
            None,
        )
        if first is None:
            raise AudioValidationError("MP3 frame stream cannot be validated")
        position = offset + first
        frame_count = 0
        chunk_size = 65_536
        buf_start = offset
        buf = prefix
        while position + 4 <= size:
            rel = position - buf_start
            if rel < 0 or rel + 4 > len(buf):
                stream.seek(position)
                buf_start = position
                buf = stream.read(chunk_size)
                rel = 0
                if len(buf) < 4:
                    break
            frame_length = _mp3_frame_length(buf, rel)
            if frame_length is None:
                break
            if position + frame_length > size:
                raise AudioValidationError("MP3 frame stream is truncated at the end")
            frame_count += 1
            position += frame_length
        if frame_count == 0:
            raise AudioValidationError("MP3 contains no complete audio frames")
        if not _is_supported_mp3_stream_trailer(stream, position, size):
            raise AudioValidationError("MP3 frame stream is truncated or malformed")


def _id3v2_payload_end(data: bytes, *, file_size: int | None = None) -> int:
    if len(data) < 10 or data[:3] != b"ID3":
        return 0
    size_bytes = data[6:10]
    if any(value & 0x80 for value in size_bytes):
        raise AudioValidationError("MP3 ID3 header is malformed")
    payload_size = (
        (size_bytes[0] << 21) | (size_bytes[1] << 14) | (size_bytes[2] << 7) | size_bytes[3]
    )
    footer_size = 10 if data[5] & 0x10 else 0
    end = 10 + payload_size + footer_size
    if end > (len(data) if file_size is None else file_size):
        raise AudioValidationError("MP3 ID3 tag is truncated")
    return end


def _mp3_frame_length(data: bytes, position: int) -> int | None:
    if position + 4 > len(data):
        return None
    header = int.from_bytes(data[position : position + 4], "big")
    if (header >> 21) & 0x7FF != 0x7FF:
        return None
    version_bits = (header >> 19) & 0x3
    layer_bits = (header >> 17) & 0x3
    bitrate_index = (header >> 12) & 0xF
    sample_rate_index = (header >> 10) & 0x3
    padding = (header >> 9) & 0x1
    if version_bits == 1 or layer_bits != 1:
        return None
    if bitrate_index in {0, 15} or sample_rate_index == 3:
        return None
    if version_bits == 3:
        bitrate_kbps = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)[
            bitrate_index
        ]
        sample_rate = (44_100, 48_000, 32_000)[sample_rate_index]
        coefficient = 144
    else:
        bitrate_kbps = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)[bitrate_index]
        base_rate = (44_100, 48_000, 32_000)[sample_rate_index]
        sample_rate = base_rate // (2 if version_bits == 2 else 4)
        coefficient = 72
    frame_length = (coefficient * bitrate_kbps * 1_000) // sample_rate + padding
    return frame_length if frame_length >= 24 else None


def _is_supported_mp3_stream_trailer(stream: BinaryIO, position: int, size: int) -> bool:
    if position == size:
        return True
    stream.seek(position)
    prefix = stream.read(min(128, size - position))
    if len(prefix) == 128 and size - position == 128 and prefix.startswith(b"TAG"):
        return True
    if prefix.startswith(b"APETAGEX"):
        return True
    if prefix.strip(b"\x00"):
        return False
    while block := stream.read(65536):
        if block.strip(b"\x00"):
            return False
    return True


def _ordered_parts(parts: list[AudioPart]) -> list[AudioPart]:
    if not parts:
        raise AudioValidationError("cannot merge an empty audio part list")
    ordered = sorted(parts, key=lambda item: item.sequence)
    expected = list(range(1, len(ordered) + 1))
    actual = [part.sequence for part in ordered]
    if actual != expected:
        message = f"audio sequence is incomplete: expected {expected}, got {actual}"
        raise AudioValidationError(message)
    return ordered


def merge_audio(
    parts: list[AudioPart],
    output_path: Path,
    *,
    ffmpeg_path: Path | None = None,
) -> MergeResult:
    ordered = _ordered_parts(parts)
    infos = [validate_audio(part.path) for part in ordered]
    formats = {info.format for info in infos}
    if formats == {"mp3"} and ffmpeg_path is not None:
        return FfmpegMerger(ffmpeg_path=ffmpeg_path).merge(ordered, output_path)
    if formats != {"wav"}:
        raise AudioValidationError("MP3 merge requires the bundled ffmpeg path")
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = output_path.with_suffix(f"{output_path.suffix}.part")
    part_path.unlink(missing_ok=True)
    try:
        with wave.open(str(ordered[0].path), "rb") as first:
            format_params = (
                first.getnchannels(),
                first.getsampwidth(),
                first.getframerate(),
                first.getcomptype(),
                first.getcompname(),
            )
        with wave.open(str(part_path), "wb") as destination:
            destination.setnchannels(format_params[0])
            destination.setsampwidth(format_params[1])
            destination.setframerate(format_params[2])
            destination.setcomptype(format_params[3], format_params[4])
            for part in ordered:
                with wave.open(str(part.path), "rb") as source:
                    source_format = (
                        source.getnchannels(),
                        source.getsampwidth(),
                        source.getframerate(),
                        source.getcomptype(),
                        source.getcompname(),
                    )
                    if source_format != format_params:
                        raise AudioValidationError("WAV parts use incompatible audio parameters")
                    while block := source.readframes(65536):
                        destination.writeframesraw(block)
        atomic_replace(part_path, output_path)
    except PermissionError:
        # Keep the validated part for a later publish-only retry when a media
        # player, Explorer preview, or antivirus briefly owns the destination.
        raise
    except BaseException:
        part_path.unlink(missing_ok=True)
        raise
    merged = validate_audio(output_path)
    expected_duration = sum(info.duration_seconds for info in infos)
    if abs(merged.duration_seconds - expected_duration) > max(0.05, expected_duration * 0.01):
        output_path.unlink(missing_ok=True)
        raise AudioValidationError("merged audio duration does not match its parts")
    return MergeResult(output_path, len(ordered), merged.duration_seconds)


def _default_command_runner(command: list[str]) -> None:
    creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=3_600,
            creationflags=creation_flags,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AudioValidationError("ffmpeg failed to merge the audio parts") from exc


class FfmpegMerger:
    def __init__(
        self,
        *,
        ffmpeg_path: Path,
        validator: AudioValidator = validate_audio,
        runner: CommandRunner = _default_command_runner,
    ) -> None:
        self.ffmpeg_path = Path(ffmpeg_path)
        self.validator = validator
        self.runner = runner

    def merge(self, parts: list[AudioPart], output_path: Path) -> MergeResult:
        ordered = _ordered_parts(parts)
        infos = [self.validator(part.path) for part in ordered]
        if {info.format for info in infos} != {"mp3"}:
            raise AudioValidationError("ffmpeg MP3 merger received non-MP3 input")
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path = output_path.with_name(f".{output_path.stem}.concat.txt")
        part_path = output_path.with_name(f".{output_path.stem}.part{output_path.suffix}")
        manifest_path.unlink(missing_ok=True)
        part_path.unlink(missing_ok=True)
        lines = []
        for part in ordered:
            escaped = part.path.resolve().as_posix().replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        publish_locked = False
        try:
            manifest_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.runner(
                [
                    str(self.ffmpeg_path),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    str(manifest_path),
                    "-c",
                    "copy",
                    "-y",
                    str(part_path),
                ]
            )
            if not part_path.is_file():
                raise AudioValidationError("ffmpeg did not create the merged audio file")
            merged = self.validator(part_path)
            expected_duration = sum(info.duration_seconds for info in infos)
            tolerance = max(0.5, expected_duration * 0.02)
            if abs(merged.duration_seconds - expected_duration) > tolerance:
                raise AudioValidationError("merged MP3 duration does not match its parts")
            try:
                atomic_replace(part_path, output_path)
            except PermissionError:
                publish_locked = True
                raise
            final_info = self.validator(output_path)
        finally:
            manifest_path.unlink(missing_ok=True)
            if not publish_locked:
                part_path.unlink(missing_ok=True)
        return MergeResult(output_path, len(ordered), final_info.duration_seconds)
