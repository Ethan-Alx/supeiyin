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
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from local_subtitle_aligner.operation import (
    RuntimeOperation,
    RuntimePreparationCancelled,
    RuntimePreparationTimeout,
    run_controlled,
    runtime_operation,
    start_owned_process,
)
from local_subtitle_aligner.runtime import RUNTIME_DEPENDENCY_LOCK_SHA256
from supeiyin.alignment.process import (
    external_python_dll_context,
    external_python_environment,
)
from supeiyin.alignment.runtime import AlignmentRuntimeManager
from supeiyin.alignment.worker import model_weight_identity
from supeiyin.domain.models import Chunk, Job
from supeiyin.media.atomic import atomic_replace
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline, TimingMappingError
from supeiyin.subtitles.timing_store import write_atomic_json
from supeiyin.text.ingest import read_document
from supeiyin.text.source_document import read_saved_subtitle_source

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
        self._session: ContextVar[_AlignmentSession | None] = ContextVar(
            "alignment_task_session", default=None,
        )

    @asynccontextmanager
    async def task_session(self):
        """Own one lazy worker for this operation; other tasks get separate workers."""
        session = _AlignmentSession(self.command_timeout_seconds)
        token = self._session.set(session)
        try:
            yield session
        finally:
            self._session.reset(token)
            cleanup = asyncio.create_task(asyncio.to_thread(session.close))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                while not cleanup.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(cleanup)
                raise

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
            deadline = time.monotonic() + 15
            while not worker_task.done():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    await asyncio.wait_for(asyncio.shield(worker_task), timeout=remaining)
                except asyncio.CancelledError:
                    # A second cancel must not abandon the process cleanup.
                    continue
                except Exception:
                    break
            if worker_task.done():
                with suppress(Exception, asyncio.CancelledError):
                    worker_task.result()
            raise

    def _prepare_runtime(self, cancel_event: threading.Event | None):
        try:
            session = self._session.get()
            if session is not None and session.runtime is not None:
                return session.runtime
            status = self.runtime_manager.prepare(cancel_event=cancel_event)
            if session is not None:
                session.runtime = status
            return status
        except RuntimePreparationCancelled as exc:
            raise AlignmentProcessCancelled(str(exc)) from exc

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
        if not merged_path.exists():
            raise FileNotFoundError(f"missing merged audio: {merged_path}")
        status = None
        runtime_dir = getattr(self.runtime_manager, "runtime_dir", None)
        if runtime_dir is None:
            status = self._prepare_runtime(cancel_event)
            runtime_dir = status.runtime_dir
        runtime_dir = Path(runtime_dir)
        output_path = self._output_path(runtime_dir, job)
        baseline = tuple(baseline_timings or ())
        alignment_identity = self.candidate_identity()
        cache_key = self._cache_key(
            job=job,
            chunks=chunks,
            merged_path=merged_path,
            whole_document=whole_document,
            low_confidence_only=low_confidence_only,
            retry_sequences=retry_sequences,
            repair_windows=repair_windows,
            alignment_identity=alignment_identity,
        )
        shared_cache_path = self._shared_cache_path(runtime_dir, cache_key)
        checkpoint_dir = self._checkpoint_dir(runtime_dir, cache_key)
        if clear_cache:
            execution_id = (job.subtitle_quality or {}).get("recovery_execution_id")
            clear_marker = None
            if execution_id:
                marker_key = hashlib.sha256(
                    f"{job.id}:{execution_id}:{cache_key}".encode()
                ).hexdigest()
                clear_marker = runtime_dir / "tooling" / "cleared" / marker_key
            if clear_marker is None or not clear_marker.is_file():
                # Validate the absolute deletion target, including junctions,
                # before recursively removing this one timing scope.
                checkpoint_root = (runtime_dir / "tooling" / "checkpoints").resolve()
                if not checkpoint_dir.resolve().is_relative_to(checkpoint_root):
                    raise ValueError("checkpoint cleanup path escapes its root")
                output_path.unlink(missing_ok=True)
                shared_cache_path.unlink(missing_ok=True)
                if checkpoint_dir.exists():
                    shutil.rmtree(checkpoint_dir)
                if clear_marker is not None:
                    clear_marker.parent.mkdir(parents=True, exist_ok=True)
                    temporary = clear_marker.with_suffix(f".{uuid.uuid4().hex}.part")
                    try:
                        temporary.write_text("completed", encoding="utf-8")
                        atomic_replace(temporary, clear_marker)
                    finally:
                        temporary.unlink(missing_ok=True)
        if repair_windows and not baseline:
            raise RuntimeError(
                "scoped subtitle repair requires baseline timings; "
                "the previous timing candidate is unavailable"
            )
        cached = None
        if not low_confidence_only:
            # A scoped job output includes its caller's baseline. Only the
            # unmerged window cache is reusable with a different baseline.
            if not repair_windows:
                cached = self._read_cached_output(output_path, cache_key)
            if cached is None:
                cached = self._read_cached_output(shared_cache_path, cache_key)
                if cached is not None and not repair_windows:
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    self._copy_cache(shared_cache_path, output_path)
        if cached is not None:
            if repair_windows:
                cached = self._merge_window_result(
                    baseline=baseline, recovered=cached, repair_windows=repair_windows,
                )
                self._write_result(output_path, cached, cache_key=cache_key)
            return cached
        if cancel_event is not None and cancel_event.is_set():
            raise AlignmentProcessCancelled("subtitle alignment was cancelled")
        if status is None:
            status = self._prepare_runtime(cancel_event)
            if Path(status.runtime_dir).resolve() != runtime_dir.resolve():
                raise RuntimeError("alignment runtime location changed during preparation")
        if cancel_event is not None and cancel_event.is_set():
            raise AlignmentProcessCancelled("subtitle alignment was cancelled during preparation")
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
            cancel_event=cancel_event,
        )
        if cancel_event is not None and cancel_event.is_set():
            raise AlignmentProcessCancelled("subtitle alignment was cancelled before launch")
        if progress_callback is None and cancel_event is None:
            with external_python_dll_context():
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
                progress_callback=progress_callback or (lambda _event: None),
                cancel_event=cancel_event,
            )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise RuntimeError(detail or f"subtitle alignment failed: {completed.returncode}")
        output_path = Path(command[command.index("--out") + 1])
        if not output_path.exists():
            raise FileNotFoundError(f"alignment did not create timing output: {output_path}")
        current_identity = self.candidate_identity()
        if current_identity != alignment_identity:
            # A verified model download/repair may have replaced invalid weights.
            # Publish using the identity actually available after model loading.
            cache_key = self._cache_key(
                job=job, chunks=chunks, merged_path=merged_path,
                whole_document=whole_document, low_confidence_only=low_confidence_only,
                retry_sequences=retry_sequences, repair_windows=repair_windows,
                alignment_identity=current_identity,
            )
            shared_cache_path = self._shared_cache_path(runtime_dir, cache_key)
        result = self._read_output(
            output_path, cache_key=cache_key, message=completed.stdout,
            expected_weights=current_identity["model_weights"],
        )
        # Persist the raw recovered anchors before merging them into the
        # caller's current baseline. Never cache an earlier complete timeline
        # as though it were the result of this window alone.
        shared_cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._copy_cache(output_path, shared_cache_path)
        if repair_windows:
            result = self._merge_window_result(
                baseline=baseline,
                recovered=result,
                repair_windows=repair_windows,
            )
            output_path = self._output_path(Path(status.runtime_dir), job)
            self._write_result(output_path, result, cache_key=cache_key)
        return result

    @staticmethod
    def _copy_cache(source: Path, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_suffix(f".{uuid.uuid4().hex}.part")
        try:
            shutil.copyfile(source, temporary)
            atomic_replace(temporary, destination)
        finally:
            temporary.unlink(missing_ok=True)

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

        # Imported providers can have small overlaps unrelated to this repair.
        # Preserve only original adjacent pairs outside the requested windows;
        # newly introduced overlaps, including at a window boundary, still fail.
        unchanged_overlaps = {
            (previous, current)
            for previous, current in zip(baseline, baseline[1:], strict=False)
            if current.start_ms < previous.end_ms
            and not overlaps_window(previous)
            and not overlaps_window(current)
        }
        timings = [timing for timing in baseline if not overlaps_window(timing)]
        timings.extend(recovered.timings)
        timings.sort(key=lambda timing: (timing.start_ms, timing.end_ms))
        if any(
            current.start_ms < previous.end_ms
            and (previous, current) not in unchanged_overlaps
            for previous, current in zip(timings, timings[1:], strict=False)
        ):
            raise TimingMappingError(
                "scoped subtitle repair produced overlapping timing anchors",
                diagnostics={"failure_kind": "repair_boundary_conflict"},
            )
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
        data = {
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
            "cache_version": 2,
            "pipeline_version": SubtitlePipeline.version,
        }
        data["timings_sha256"] = LocalAlignmentRunner._timings_hash(data["timings"])
        write_atomic_json(output_path, data)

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
        if (
            not isinstance(data, dict)
            or data.get("cache_key") != cache_key
            or data.get("cache_version") != 2
        ):
            return None
        try:
            if data.get("timings_sha256") != self._timings_hash(data.get("timings")):
                return None
            result = self._alignment_result_from_data(
                data,
                message="subtitle alignment reused cached timings",
            )
        except (KeyError, TypeError, ValueError, RuntimeError):
            return None
        return AlignmentResult(
            timings=result.timings,
            source=result.source,
            message=result.message,
            details=result.details,
            runtime={
                "inference_executed": False,
                "timing_candidate_reused": True,
                "candidate_runtime": result.runtime,
            },
        )

    def _read_output(
        self,
        output_path: Path,
        *,
        cache_key: str,
        message: str | None,
        expected_weights: dict[str, object] | None = None,
    ) -> AlignmentResult:
        data = json.loads(output_path.read_text(encoding="utf-8"))
        result = self._alignment_result_from_data(data, message=message)
        reported_weights = (result.runtime or {}).get("model_weight_identity")
        if reported_weights is not None and reported_weights != expected_weights:
            raise RuntimeError(
                "model weights changed during alignment; timing cache was not published"
            )
        data["cache_key"] = cache_key
        data["cache_version"] = 2
        data["pipeline_version"] = SubtitlePipeline.version
        data["timings_sha256"] = self._timings_hash(data["timings"])
        write_atomic_json(output_path, data)
        return result

    @staticmethod
    def _timings_hash(timings: object) -> str:
        return hashlib.sha256(
            json.dumps(
                timings,
                ensure_ascii=False,
                sort_keys=True,
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _alignment_result_from_data(
        data: dict[str, object],
        *,
        message: str | None,
    ) -> AlignmentResult:
        if not isinstance(data, dict) or not isinstance(data.get("timings"), list):
            raise ValueError("alignment output has no timing list")
        values = []
        for item in data["timings"]:
            if not isinstance(item, dict):
                raise ValueError("alignment timing must be an object")
            text, start, end = item.get("text"), item.get("start_ms"), item.get("end_ms")
            if (
                not isinstance(text, str)
                or not text.strip()
                or type(start) is not int
                or type(end) is not int
                or start < 0
                or end <= start
            ):
                raise ValueError("alignment timing has invalid text or interval")
            values.append(RawTiming(text, start, end))
        timings = tuple(values)
        if not timings:
            raise RuntimeError("forced alignment returned no timing anchors")
        details = tuple(dict(item) for item in data.get("details", []) if isinstance(item, dict))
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
        chunks: Sequence[Chunk] = (),
        whole_document: bool = False,
        low_confidence_only: bool = False,
        retry_sequences: set[int] | None = None,
        repair_windows: Sequence[Mapping[str, int]] = (),
        alignment_identity: dict[str, object] | None = None,
    ) -> str:
        payload = {
            "alignment_profile": ((job.subtitle_quality or {}).get("recovery_plan") or {}).get(
                "alignment_profile", "fast",
            ),
            "input_sha256": job.input_sha256 or self._optional_file_sha256(job.input_path),
            "subtitle_source_sha256": hashlib.sha256(
                self._subtitle_source_text(job).encode("utf-8")
            ).hexdigest(),
            "merged_audio_sha256": self._file_sha256(merged_path),
            "language": job.language or "auto",
            "alignment_identity": alignment_identity or self.candidate_identity(),
            "chunks": [
                {
                    "sequence": chunk.sequence,
                    "text_sha256": hashlib.sha256(chunk.text.encode("utf-8")).hexdigest(),
                    "duration_ms": chunk.duration_ms,
                    "audio_sha256": self._optional_file_sha256(chunk.output_path),
                }
                for chunk in chunks
            ],
            "alignment_scope": "whole_document" if whole_document else "chunks",
            "retry_sequences": sorted(retry_sequences or set()),
            "repair_windows": [dict(window) for window in repair_windows],
        }
        if repair_windows:
            # Old scoped entries contained merged baselines and cannot be
            # interpreted as raw window results, even with identical inputs.
            payload["window_cache_payload"] = "raw_timing_v1"
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def candidate_identity(self) -> dict[str, object]:
        """Pure identity lookup: no runtime installation, probing or inference."""
        runtime_dir = getattr(self.runtime_manager, "runtime_dir", None)
        return {
            "schema": 4,
            "worker_sha256": self._optional_file_sha256(self.worker_path),
            "model": self.model,
            "dependency_lock_sha256": RUNTIME_DEPENDENCY_LOCK_SHA256,
            "model_weights": model_weight_identity(
                self.model, Path(runtime_dir) / "models" if runtime_dir is not None else None
            ),
        }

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
        cancel_event: threading.Event | None = None,
    ) -> list[str]:
        worker_path = self._runtime_worker_path(Path(runtime_dir))
        usable_chunks = [
            chunk
            for chunk in chunks
            if chunk.output_path is not None and Path(chunk.output_path).exists()
        ]
        merged_duration_ms = (sum(int(chunk.duration_ms) for chunk in chunks)
                              if chunks and all(chunk.duration_ms and chunk.duration_ms > 0
                                                for chunk in chunks) else 0)
        manifest_items: list[dict[str, object]]
        if repair_windows:
            source_text = self._subtitle_source_text(job)
            manifest_path = (
                runtime_dir / "tooling" / "manifests" / f"{job.id}.{cache_key[:12]}.windows.json"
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
                    cancel_event=cancel_event,
                    timeout_seconds=min(300, self.command_timeout_seconds),
                )
                manifest_items.append(
                    {
                        "sequence": int(window.get("sequence") or index),
                        "window_id": index,
                        "audio": str(window_path),
                        "text": source_text[source_start:source_end],
                        "duration_ms": int(window["audio_end_ms"]) - int(window["audio_start_ms"]),
                        "timeline_offset_ms": int(window["audio_start_ms"]),
                        "source_start": source_start,
                        "source_end": source_end,
                    }
                )
        elif whole_document:
            manifest_path = runtime_dir / "tooling" / "manifests" / f"{job.id}.chunks.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_items = [
                {
                    "sequence": 1,
                    "audio": str(merged_path),
                    "text": self._subtitle_source_text(job),
                    "duration_ms": merged_duration_ms,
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
            manifest_path = runtime_dir / "tooling" / "manifests" / f"{job.id}.chunks.json"
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_items = [
                {
                    "sequence": 1,
                    "audio": str(merged_path),
                    "text": self._subtitle_source_text(job),
                    "duration_ms": merged_duration_ms,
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
            "--profile",
            ((job.subtitle_quality or {}).get("recovery_plan") or {}).get(
                "alignment_profile", "fast",
            ),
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
        cancel_event: threading.Event | None = None,
        timeout_seconds: float = 300,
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
        command = [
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
            ]
        operation = RuntimeOperation(
            time.monotonic() + timeout_seconds, cancel_event or threading.Event(),
        )
        try:
            with runtime_operation(operation):
                completed = run_controlled(
                    command, timeout=timeout_seconds, **_hidden_subprocess_kwargs(),
                )
        except BaseException as error:
            output_path.unlink(missing_ok=True)
            if isinstance(error, RuntimePreparationCancelled):
                raise AlignmentProcessCancelled(
                    "subtitle window extraction was cancelled"
                ) from error
            if isinstance(error, RuntimePreparationTimeout):
                raise subprocess.TimeoutExpired(command, timeout_seconds) from error
            raise
        if completed.returncode != 0 or not output_path.is_file():
            output_path.unlink(missing_ok=True)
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
        session = self._session.get()
        if session is not None:
            return session.run(command, env=env, progress_callback=progress_callback,
                               cancel_event=cancel_event)
        started = time.monotonic()
        stdout_lines: deque[str] = deque(maxlen=16)
        stderr_lines: deque[str] = deque(maxlen=16)
        stdout_queue: queue.Queue[str] = queue.Queue(maxsize=128)
        readers_stopped = threading.Event()

        def enqueue_stdout(line: str) -> None:
            while not readers_stopped.is_set():
                try:
                    stdout_queue.put(line, timeout=0.05)
                    return
                except queue.Full:
                    continue
        with external_python_dll_context():
            if cancel_event is not None and cancel_event.is_set():
                raise AlignmentProcessCancelled("subtitle alignment was cancelled before launch")
            process, process_job = start_owned_process(
                command,
                env=env,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **_hidden_subprocess_kwargs(),
            )
        if process.stdout is None or process.stderr is None:
            raise RuntimeError("alignment subprocess pipes were not created")
        stdout_thread = threading.Thread(
            target=_read_stream_lines,
            args=(process.stdout, enqueue_stdout),
            name="supeiyin-alignment-stdout",
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=_read_stream_lines,
            args=(process.stderr, lambda line: stderr_lines.append(line[-2048:])),
            name="supeiyin-alignment-stderr",
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()
        try:
            while process.poll() is None or stdout_thread.is_alive() or not stdout_queue.empty():
                if cancel_event is not None and cancel_event.is_set():
                    _terminate_process_tree(process, process_job)
                    raise AlignmentProcessCancelled("subtitle alignment was cancelled")
                if time.monotonic() - started > self.command_timeout_seconds:
                    _terminate_process_tree(process, process_job)
                    raise subprocess.TimeoutExpired(command, self.command_timeout_seconds)
                try:
                    clean = stdout_queue.get(timeout=0.05).strip()
                except queue.Empty:
                    continue
                if clean:
                    _dispatch_progress_line(clean, stdout_lines, progress_callback)
            return_code = process.wait(timeout=10)
        except BaseException:
            _terminate_process_tree(process, process_job)
            raise
        finally:
            readers_stopped.set()
            if process_job is not None:
                process_job.close()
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
    def _subtitle_source_text(job: Job) -> str:
        text = read_saved_subtitle_source(job.input_snapshot_path, job.subtitle_source_path)
        if text is not None:
            return text
        if job.input_path and Path(job.input_path).is_file():
            return read_document(Path(job.input_path))
        missing = job.input_snapshot_path or job.input_path
        raise FileNotFoundError(f"missing text snapshot: {missing}")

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
        environment["SUPEIYIN_ALIGNMENT_MODELS_DIR"] = str(runtime_dir / "models")
        ffmpeg_dirs = [runtime_dir / "bin", runtime_dir.parent / "bin"]
        configured_ffmpeg = environment.get("SUPEIYIN_FFMPEG_PATH", "")
        if configured_ffmpeg:
            ffmpeg_dirs.insert(0, Path(configured_ffmpeg).parent)
        existing_dirs = [str(path) for path in ffmpeg_dirs if path.exists()]
        if existing_dirs:
            environment["PATH"] = os.pathsep.join([*existing_dirs, environment.get("PATH", "")])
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


class _AlignmentSession:
    """Task-scoped process ownership with bounded pipes and cancellation cleanup."""

    def __init__(self, timeout: int):
        self.timeout = timeout
        self.runtime = None
        self.process = None
        self.process_job = None
        self.command_prefix = None
        self.stdout: queue.Queue[str] = queue.Queue(maxsize=128)
        self.stderr: deque[str] = deque(maxlen=16)
        self.stopped = threading.Event()
        self.threads: list[threading.Thread] = []

    def _enqueue(self, line: str):
        while not self.stopped.is_set():
            try:
                self.stdout.put(line, timeout=0.05)
                return
            except queue.Full:
                continue

    def _start(self, command, env):
        with external_python_dll_context():
            self.process, self.process_job = start_owned_process(
                [*command[:2], "--session"], env=env, text=True, encoding="utf-8",
                errors="replace", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, **_hidden_subprocess_kwargs(),
            )
        self.command_prefix = command[:2]
        for name, stream, sink in (
            ("stdout", self.process.stdout, self._enqueue),
            ("stderr", self.process.stderr, lambda line: self.stderr.append(line[-2048:])),
        ):
            thread = threading.Thread(target=_read_stream_lines, args=(stream, sink),
                                      name=f"alignment-session-{name}", daemon=True)
            self.threads.append(thread)
            thread.start()

    def run(self, command, *, env, progress_callback, cancel_event):
        started = time.monotonic()
        if cancel_event is not None and cancel_event.is_set():
            raise AlignmentProcessCancelled("subtitle alignment was cancelled before launch")
        if self.process is None:
            self._start(command, env)
        if self.command_prefix != command[:2]:
            raise RuntimeError("alignment worker identity changed during operation")
        request_id = uuid.uuid4().hex
        lines: deque[str] = deque(maxlen=16)
        self.stderr.clear()
        try:
            if self.process.poll() is not None:
                raise RuntimeError("alignment session exited before completing the task")
            request = json.dumps({"id": request_id, "arguments": command[2:]}) + "\n"
            self.process.stdin.write(request)
            self.process.stdin.flush()
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise AlignmentProcessCancelled("subtitle alignment was cancelled")
                if time.monotonic() - started > self.timeout:
                    raise subprocess.TimeoutExpired(command, self.timeout)
                try:
                    line = self.stdout.get(timeout=0.05)
                except queue.Empty:
                    if self.process.poll() is not None and not self.threads[0].is_alive():
                        raise RuntimeError(
                            "alignment session exited: " + "\n".join(self.stderr),
                        ) from None
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    payload = None
                if isinstance(payload, dict) and "session_result" in payload:
                    if payload["session_result"] != request_id:
                        raise RuntimeError("alignment session response identity mismatch")
                    return subprocess.CompletedProcess(
                        command, int(payload["returncode"]), stdout="\n".join(lines),
                        stderr=str(payload.get("error") or ""),
                    )
                _dispatch_progress_line(line, lines, progress_callback)
        except BaseException:
            self.close(force=True)
            raise

    def close(self, *, force=False):
        process = self.process
        if process is None or self.stopped.is_set():
            return
        self.stopped.set()
        try:
            if process.stdin is not None:
                with suppress(OSError):
                    process.stdin.close()
            if not force:
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=3)
            if process.poll() is None:
                _terminate_process_tree(process, self.process_job)
        finally:
            if self.process_job is not None:
                self.process_job.close()
            for thread in self.threads:
                thread.join(timeout=2)


def _read_stream_lines(
    stream,
    sink: Callable[[str], object],
) -> None:
    try:
        for line in iter(lambda: stream.readline(64 * 1024), ""):
            sink(line.rstrip("\r\n"))
    finally:
        stream.close()


def _dispatch_progress_line(
    clean: str,
    stdout_lines: deque[str],
    progress_callback: AlignmentProgressCallback,
) -> None:
    try:
        payload = json.loads(clean)
    except json.JSONDecodeError:
        stdout_lines.append(clean[-2048:])
        return
    if isinstance(payload, dict) and payload.get("progress_event") == "alignment":
        progress_callback(payload)
    else:
        stdout_lines.append(clean[-2048:])


def _terminate_process_tree(process: subprocess.Popen[str], process_job=None) -> None:
    if process_job is not None:
        process_job.close()
        process.wait(timeout=5)
        return
    if process.poll() is not None:
        return
    if os.name == "nt":
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
                check=False,
                **_hidden_subprocess_kwargs(),
            )
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
