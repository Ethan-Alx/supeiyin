from __future__ import annotations

import asyncio
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from supeiyin.alignment.process import (
    external_python_dll_context,
    external_python_environment,
)
from supeiyin.alignment.runtime import AlignmentRuntimeManager
from supeiyin.domain.models import Chunk, Job
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline
from supeiyin.text.ingest import read_document

AlignmentProgressCallback = Callable[[dict[str, object]], None]


class AlignmentProcessCancelled(RuntimeError):
    """Raised inside the worker thread after its subprocess tree is terminated."""


@dataclass(frozen=True, slots=True)
class AlignmentResult:
    timings: tuple[RawTiming, ...]
    source: str
    message: str
    details: tuple[dict[str, object], ...] = ()
    runtime: dict[str, object] | None = None


class AlignmentRunner(Protocol):
    async def align_job(
        self,
        *,
        job: Job,
        chunks: list[Chunk],
        merged_path: Path,
        clear_cache: bool = False,
        low_confidence_only: bool = False,
        retry_sequences: set[int] | None = None,
        repair_windows: Sequence[Mapping[str, int]] = (),
        baseline_timings: Sequence[RawTiming] | None = None,
        whole_document: bool = False,
        progress_callback: AlignmentProgressCallback | None = None,
    ) -> AlignmentResult: ...


class LocalAlignmentRunner:
    def __init__(
        self,
        *,
        runtime_manager: AlignmentRuntimeManager | None = None,
        worker_path: Path | None = None,
        model: str = "base",
        command_timeout_seconds: int = 24 * 60 * 60,
    ) -> None:
        self.runtime_manager = runtime_manager or AlignmentRuntimeManager()
        self.worker_path = worker_path or _default_worker_path()
        self.model = model
        self.command_timeout_seconds = command_timeout_seconds

    async def align_job(
        self,
        *,
        job: Job,
        chunks: list[Chunk],
        merged_path: Path,
        clear_cache: bool = False,
        low_confidence_only: bool = False,
        retry_sequences: set[int] | None = None,
        repair_windows: Sequence[Mapping[str, int]] = (),
        baseline_timings: Sequence[RawTiming] | None = None,
        whole_document: bool = False,
        progress_callback: AlignmentProgressCallback | None = None,
    ) -> AlignmentResult:
        cancel_event = threading.Event()
        worker_task = asyncio.create_task(
            asyncio.to_thread(
                self._align_job_sync,
                job=job,
                chunks=chunks,
                merged_path=Path(merged_path),
                clear_cache=clear_cache,
                low_confidence_only=low_confidence_only,
                retry_sequences=retry_sequences,
                repair_windows=repair_windows,
                baseline_timings=baseline_timings,
                whole_document=whole_document,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
            )
        )
        try:
            return await asyncio.shield(worker_task)
        except asyncio.CancelledError:
            cancel_event.set()
            with suppress(TimeoutError, AlignmentProcessCancelled, RuntimeError):
                await asyncio.wait_for(asyncio.shield(worker_task), timeout=15)
            raise

    def _align_job_sync(
        self,
        *,
        job: Job,
        chunks: list[Chunk],
        merged_path: Path,
        clear_cache: bool = False,
        low_confidence_only: bool = False,
        retry_sequences: set[int] | None = None,
        repair_windows: Sequence[Mapping[str, int]] = (),
        baseline_timings: Sequence[RawTiming] | None = None,
        whole_document: bool = False,
        progress_callback: AlignmentProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> AlignmentResult:
        status = self.runtime_manager.prepare()
        if not merged_path.exists():
            raise FileNotFoundError(f"missing merged audio: {merged_path}")
        output_path = self._output_path(Path(status.runtime_dir), job)
        baseline = tuple(baseline_timings or ())
        if repair_windows and not baseline:
            baseline = self._read_unkeyed_timings(output_path)
        cache_key = self._cache_key(
            job=job,
            merged_path=merged_path,
            whole_document=whole_document,
            low_confidence_only=low_confidence_only,
            retry_sequences=retry_sequences,
            repair_windows=repair_windows,
        )
        shared_cache_path = self._shared_cache_path(Path(status.runtime_dir), cache_key)
        checkpoint_dir = self._checkpoint_dir(Path(status.runtime_dir), cache_key)
        if clear_cache:
            output_path.unlink(missing_ok=True)
            shared_cache_path.unlink(missing_ok=True)
            shutil.rmtree(checkpoint_dir, ignore_errors=True)
        if repair_windows and not baseline:
            raise RuntimeError(
                "scoped subtitle repair requires baseline timings; "
                "the previous timing candidate is unavailable"
            )
        cached = None
        if not low_confidence_only:
            cached = self._read_cached_output(output_path, cache_key)
            if cached is None:
                cached = self._read_cached_output(shared_cache_path, cache_key)
                if cached is not None:
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(shared_cache_path, output_path)
        if cached is not None:
            return cached
        if not self.worker_path.exists():
            raise FileNotFoundError(f"missing alignment worker: {self.worker_path}")
        command = self._command(
            python_path=status.python_path,
            runtime_dir=status.runtime_dir,
            job=job,
            chunks=chunks,
            merged_path=merged_path,
            cache_key=cache_key,
            checkpoint_dir=checkpoint_dir,
            low_confidence_only=low_confidence_only,
            retry_sequences=retry_sequences,
            repair_windows=repair_windows,
            whole_document=whole_document,
        )
        with external_python_dll_context():
            if progress_callback is None:
                completed = subprocess.run(
                    command,
                    env=self._worker_environment(Path(status.runtime_dir)),
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    timeout=self.command_timeout_seconds,
                    check=False,
                    **_hidden_subprocess_kwargs(),
                )
            else:
                completed = self._run_worker_with_progress(
                    command,
                    env=self._worker_environment(Path(status.runtime_dir)),
                    progress_callback=progress_callback,
                    cancel_event=cancel_event,
                )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise RuntimeError(detail or f"subtitle alignment failed: {completed.returncode}")
        output_path = Path(command[command.index("--out") + 1])
        if not output_path.exists():
            raise FileNotFoundError(f"alignment did not create timing output: {output_path}")
        result = self._read_output(output_path, cache_key=cache_key, message=completed.stdout)
        if repair_windows:
            result = self._merge_window_result(
                baseline=baseline,
                recovered=result,
                repair_windows=repair_windows,
            )
            output_path = self._output_path(Path(status.runtime_dir), job)
            self._write_result(output_path, result, cache_key=cache_key)
        shared_cache_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(output_path, shared_cache_path)
        return result

    @staticmethod
    def _read_unkeyed_timings(output_path: Path) -> tuple[RawTiming, ...]:
        if not output_path.is_file():
            return ()
        try:
            data = json.loads(output_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ()
        return tuple(
            RawTiming(
                text=str(item.get("text", "")),
                start_ms=int(item.get("start_ms", 0)),
                end_ms=int(item.get("end_ms", 0)),
            )
            for item in data.get("timings", [])
            if isinstance(item, dict)
            and str(item.get("text", "")).strip()
            and int(item.get("end_ms", 0)) > int(item.get("start_ms", 0))
        )

    @staticmethod
    def _merge_window_result(
        *,
        baseline: Sequence[RawTiming],
        recovered: AlignmentResult,
        repair_windows: Sequence[Mapping[str, int]],
    ) -> AlignmentResult:
        def overlaps_window(timing: RawTiming) -> bool:
            return any(
                timing.end_ms > int(window["audio_start_ms"])
                and timing.start_ms < int(window["audio_end_ms"])
                for window in repair_windows
            )

        timings = [timing for timing in baseline if not overlaps_window(timing)]
        timings.extend(recovered.timings)
        timings.sort(key=lambda timing: (timing.start_ms, timing.end_ms))
        if any(
            current.start_ms < previous.end_ms
            for previous, current in zip(timings, timings[1:], strict=False)
        ):
            raise RuntimeError("scoped subtitle repair produced overlapping timing anchors")
        details = (
            *recovered.details,
            {
                "scope": "repair_windows",
                "window_count": len(repair_windows),
                "baseline_anchor_count": len(baseline),
                "recovered_anchor_count": len(recovered.timings),
            },
        )
        return AlignmentResult(
            timings=tuple(timings),
            source=recovered.source,
            message="scoped subtitle timing windows aligned and merged",
            details=details,
            runtime=recovered.runtime,
        )

    @staticmethod
    def _write_result(
        output_path: Path,
        result: AlignmentResult,
        *,
        cache_key: str,
    ) -> None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(
                {
                    "timings": [
                        {
                            "text": timing.text,
                            "start_ms": timing.start_ms,
                            "end_ms": timing.end_ms,
                        }
                        for timing in result.timings
                    ],
                    "details": list(result.details),
                    "runtime": result.runtime,
                    "cache_key": cache_key,
                    "cache_version": 1,
                    "pipeline_version": SubtitlePipeline.version,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

    def _read_cached_output(
        self,
        output_path: Path,
        cache_key: str,
    ) -> AlignmentResult | None:
        if not output_path.is_file():
            return None
        try:
            data = json.loads(output_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if data.get("cache_key") != cache_key:
            return None
        return self._alignment_result_from_data(
            data,
            message="subtitle alignment reused cached timings",
        )

    def _read_output(
        self,
        output_path: Path,
        *,
        cache_key: str,
        message: str | None,
    ) -> AlignmentResult:
        data = json.loads(output_path.read_text(encoding="utf-8"))
        data["cache_key"] = cache_key
        data["cache_version"] = 1
        data["pipeline_version"] = SubtitlePipeline.version
        output_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return self._alignment_result_from_data(data, message=message)

    @staticmethod
    def _alignment_result_from_data(
        data: dict[str, object],
        *,
        message: str | None,
    ) -> AlignmentResult:
        timings = tuple(
            RawTiming(
                text=str(item.get("text", "")),
                start_ms=int(item.get("start_ms", 0)),
                end_ms=int(item.get("end_ms", 0)),
            )
            for item in data.get("timings", [])
            if str(item.get("text", "")).strip()
        )
        if not timings:
            raise RuntimeError("forced alignment returned no timing anchors")
        details = tuple(
            dict(item)
            for item in data.get("details", [])
            if isinstance(item, dict)
        )
        runtime = data.get("runtime") if isinstance(data.get("runtime"), dict) else None
        return AlignmentResult(
            timings=timings,
            source="local_forced_alignment",
            message=(message or "").strip() or "subtitle alignment completed",
            details=details,
            runtime=dict(runtime) if runtime is not None else None,
        )

    def _cache_key(
        self,
        *,
        job: Job,
        merged_path: Path,
        whole_document: bool = False,
        low_confidence_only: bool = False,
        retry_sequences: set[int] | None = None,
        repair_windows: Sequence[Mapping[str, int]] = (),
    ) -> str:
        payload = {
            "input_sha256": job.input_sha256 or self._optional_file_sha256(job.input_path),
            "subtitle_source_sha256": self._optional_file_sha256(
                self._alignment_text_path(job)
            ),
            "merged_audio_sha256": self._file_sha256(merged_path),
            "language": job.language or "auto",
            "model": self.model,
            "renderer": "fast_reliable",
            "renderer_version": SubtitlePipeline.version,
            "alignment_scope": "whole_document" if whole_document else "chunks",
            "retry_sequences": sorted(retry_sequences or set()),
            "repair_windows": [dict(window) for window in repair_windows],
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _optional_file_sha256(path: Path | None) -> str | None:
        if path is None or not Path(path).is_file():
            return None
        return LocalAlignmentRunner._file_sha256(Path(path))

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with Path(path).open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def _command(
        self,
        *,
        python_path: Path,
        runtime_dir: Path,
        job: Job,
        chunks: list[Chunk],
        merged_path: Path,
        cache_key: str = "adhoc",
        checkpoint_dir: Path | None = None,
        low_confidence_only: bool = False,
        retry_sequences: set[int] | None = None,
        repair_windows: Sequence[Mapping[str, int]] = (),
        whole_document: bool = False,
    ) -> list[str]:
        worker_path = self._runtime_worker_path(Path(runtime_dir))
        usable_chunks = [
            chunk
            for chunk in chunks
            if chunk.output_path is not None and Path(chunk.output_path).exists()
        ]
        manifest_items: list[dict[str, object]]
        if repair_windows:
            text_path = self._alignment_text_path(job)
            if text_path is None or not Path(text_path).exists():
                raise FileNotFoundError(f"missing text snapshot: {text_path}")
            source_text = read_document(Path(text_path))
            manifest_path = (
                runtime_dir
                / "tooling"
                / "manifests"
                / f"{job.id}.{cache_key[:12]}.windows.json"
            )
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            window_root = runtime_dir / "tooling" / "windows" / cache_key
            window_root.mkdir(parents=True, exist_ok=True)
            manifest_items = []
            for index, window in enumerate(repair_windows, start=1):
                source_start = int(window["source_start"])
                source_end = int(window["source_end"])
                if source_end > len(source_text):
                    raise ValueError("repair window exceeds subtitle source length")
                window_path = window_root / f"{index:04d}.wav"
                self._extract_audio_window(
                    merged_path,
                    window_path,
                    start_ms=int(window["audio_start_ms"]),
                    end_ms=int(window["audio_end_ms"]),
                    runtime_dir=runtime_dir,
                )
                manifest_items.append(
                    {
                        "sequence": int(window.get("sequence") or index),
                        "window_id": index,
                        "audio": str(window_path),
                        "text": source_text[source_start:source_end],
                        "duration_ms": int(window["audio_end_ms"])
                        - int(window["audio_start_ms"]),
                        "timeline_offset_ms": int(window["audio_start_ms"]),
                        "source_start": source_start,
                        "source_end": source_end,
                    }
                )
        elif whole_document:
            text_path = self._alignment_text_path(job)
            if text_path is None or not Path(text_path).exists():
                raise FileNotFoundError(f"missing text snapshot: {text_path}")
            manifest_path = runtime_dir / "tooling" / "manifests" / f"{job.id}.chunks.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_items = [
                {
                    "sequence": 1,
                    "audio": str(merged_path),
                    "text": read_document(Path(text_path)),
                    "duration_ms": 0,
                }
            ]
        elif usable_chunks:
            manifest_path = runtime_dir / "tooling" / "manifests" / f"{job.id}.chunks.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_items = [
                {
                    "sequence": chunk.sequence,
                    "audio": str(chunk.output_path),
                    "text": chunk.text,
                    "duration_ms": int(chunk.duration_ms or 0),
                }
                for chunk in usable_chunks
            ]
        else:
            text_path = self._alignment_text_path(job)
            if text_path is None or not Path(text_path).exists():
                raise FileNotFoundError(f"missing text snapshot: {text_path}")
            manifest_path = runtime_dir / "tooling" / "manifests" / f"{job.id}.chunks.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_items = [
                {
                    "sequence": 1,
                    "audio": str(merged_path),
                    "text": read_document(Path(text_path)),
                    "duration_ms": 0,
                }
            ]
        manifest_path.write_text(
            json.dumps(manifest_items, ensure_ascii=False),
            encoding="utf-8",
        )
        output_path = (
            runtime_dir / "tooling" / "results" / f"{job.id}.{cache_key[:12]}.windows.json"
            if repair_windows
            else self._output_path(runtime_dir, job)
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        checkpoint_path = checkpoint_dir or self._checkpoint_dir(runtime_dir, cache_key)
        command = [
            str(python_path),
            str(worker_path),
            "--manifest",
            str(manifest_path),
            "--out",
            str(output_path),
            "--model",
            self.model,
            "--language",
            job.language or "auto",
            "--checkpoint-dir",
            str(checkpoint_path),
            "--cache-key",
            cache_key,
        ]
        if low_confidence_only:
            command.append("--low-confidence-only")
        if retry_sequences:
            command.extend(
                [
                    "--retry-sequences",
                    ",".join(str(sequence) for sequence in sorted(retry_sequences)),
                ]
            )
        return command

    @staticmethod
    def _extract_audio_window(
        source_path: Path,
        output_path: Path,
        *,
        start_ms: int,
        end_ms: int,
        runtime_dir: Path,
    ) -> None:
        configured = os.environ.get("SUPEIYIN_FFMPEG_PATH", "")
        candidates = [
            Path(configured) if configured else None,
            runtime_dir / "bin" / "ffmpeg.exe",
            runtime_dir.parent / "bin" / "ffmpeg.exe",
        ]
        ffmpeg = next((path for path in candidates if path is not None and path.is_file()), None)
        if ffmpeg is None:
            discovered = shutil.which("ffmpeg")
            ffmpeg = Path(discovered) if discovered else None
        if ffmpeg is None:
            raise FileNotFoundError("FFmpeg is required for scoped subtitle repair")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        completed = subprocess.run(
            [
                str(ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{start_ms / 1000:.3f}",
                "-i",
                str(source_path),
                "-t",
                f"{(end_ms - start_ms) / 1000:.3f}",
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(output_path),
            ],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=300,
            check=False,
            **_hidden_subprocess_kwargs(),
        )
        if completed.returncode != 0 or not output_path.is_file():
            detail = (completed.stderr or completed.stdout or "").strip()
            raise RuntimeError(detail or "FFmpeg failed to extract subtitle repair window")

    def _run_worker_with_progress(
        self,
        command: list[str],
        *,
        env: dict[str, str],
        progress_callback: AlignmentProgressCallback,
        cancel_event: threading.Event | None = None,
    ) -> subprocess.CompletedProcess[str]:
        started = time.monotonic()
        stdout_lines: list[str] = []
        stderr_lines: list[str] = []
        stdout_queue: queue.Queue[str] = queue.Queue()
        process = subprocess.Popen(
            command,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **_hidden_subprocess_kwargs(),
        )
        assert process.stdout is not None
        assert process.stderr is not None
        stdout_thread = threading.Thread(
            target=_read_stream_lines,
            args=(process.stdout, stdout_queue.put),
            name="supeiyin-alignment-stdout",
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=_read_stream_lines,
            args=(process.stderr, stderr_lines.append),
            name="supeiyin-alignment-stderr",
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()
        try:
            while process.poll() is None or stdout_thread.is_alive() or not stdout_queue.empty():
                if cancel_event is not None and cancel_event.is_set():
                    _terminate_process_tree(process)
                    raise AlignmentProcessCancelled("subtitle alignment was cancelled")
                if time.monotonic() - started > self.command_timeout_seconds:
                    _terminate_process_tree(process)
                    raise subprocess.TimeoutExpired(command, self.command_timeout_seconds)
                try:
                    clean = stdout_queue.get(timeout=0.05).strip()
                except queue.Empty:
                    continue
                if clean:
                    _dispatch_progress_line(clean, stdout_lines, progress_callback)
            return_code = process.wait(timeout=10)
        except BaseException:
            _terminate_process_tree(process)
            raise
        finally:
            stdout_thread.join(timeout=2)
            stderr_thread.join(timeout=2)
        while not stdout_queue.empty():
            clean = stdout_queue.get_nowait().strip()
            if clean:
                _dispatch_progress_line(clean, stdout_lines, progress_callback)
        return subprocess.CompletedProcess(
            command,
            return_code,
            stdout="\n".join(stdout_lines),
            stderr="\n".join(stderr_lines),
        )

    @staticmethod
    def _alignment_text_path(job: Job) -> Path | None:
        if job.subtitle_source_path and Path(job.subtitle_source_path).exists():
            return Path(job.subtitle_source_path)
        if job.input_snapshot_path and Path(job.input_snapshot_path).exists():
            return Path(job.input_snapshot_path)
        return Path(job.input_path) if job.input_path else None

    @staticmethod
    def _output_path(runtime_dir: Path, job: Job) -> Path:
        return Path(runtime_dir) / "tooling" / "results" / f"{job.id}.timings.json"

    @staticmethod
    def _shared_cache_path(runtime_dir: Path, cache_key: str) -> Path:
        return Path(runtime_dir) / "tooling" / "cache" / f"{cache_key}.timings.json"

    @staticmethod
    def _checkpoint_dir(runtime_dir: Path, cache_key: str) -> Path:
        return Path(runtime_dir) / "tooling" / "checkpoints" / cache_key

    def _runtime_worker_path(self, runtime_dir: Path) -> Path:
        if not _looks_like_pyinstaller_bundle_path(self.worker_path):
            return self.worker_path
        staged_root = runtime_dir / "tooling"
        staged_worker = staged_root / "alignment_worker.py"
        staged_worker.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.worker_path, staged_worker)
        return staged_worker

    @staticmethod
    def _worker_environment(runtime_dir: Path) -> dict[str, str]:
        environment = external_python_environment()
        ffmpeg_dirs = [runtime_dir / "bin", runtime_dir.parent / "bin"]
        configured_ffmpeg = environment.get("SUPEIYIN_FFMPEG_PATH", "")
        if configured_ffmpeg:
            ffmpeg_dirs.insert(0, Path(configured_ffmpeg).parent)
        existing_dirs = [str(path) for path in ffmpeg_dirs if path.exists()]
        if existing_dirs:
            environment["PATH"] = os.pathsep.join(
                [*existing_dirs, environment.get("PATH", "")]
            )
        return environment


def _default_worker_path() -> Path:
    bundle_root = getattr(sys, "_MEIPASS", None)
    if bundle_root:
        return Path(bundle_root) / "supeiyin" / "alignment" / "worker.py"
    return Path(__file__).with_name("worker.py")


def _looks_like_pyinstaller_bundle_path(path: Path) -> bool:
    return any(part.startswith("_MEI") for part in path.parts)


def _hidden_subprocess_kwargs() -> dict[str, int]:
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}


def _read_stream_lines(
    stream,
    sink: Callable[[str], object],
) -> None:
    try:
        for line in iter(stream.readline, ""):
            sink(line.rstrip("\r\n"))
    finally:
        stream.close()


def _dispatch_progress_line(
    clean: str,
    stdout_lines: list[str],
    progress_callback: AlignmentProgressCallback,
) -> None:
    try:
        payload = json.loads(clean)
    except json.JSONDecodeError:
        stdout_lines.append(clean)
        return
    if isinstance(payload, dict) and payload.get("progress_event") == "alignment":
        progress_callback(payload)
    else:
        stdout_lines.append(clean)


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            **_hidden_subprocess_kwargs(),
        )
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
