from __future__ import annotations

import asyncio
import hashlib
import json
import time
from contextlib import suppress
from typing import TYPE_CHECKING

from supeiyin.domain.models import Job
from supeiyin.subtitles.timing_store import file_sha256, write_atomic_json

if TYPE_CHECKING:
    from supeiyin.subtitles.service import SubtitleResult, SubtitleService


async def run_subtitle_with_recovery(
    service: SubtitleService,
    *,
    job: Job,
    **options,
) -> SubtitleResult:
    from supeiyin.subtitles.recovery import (
        NON_ALIGNMENT_FAILURES,
        classify_subtitle_diagnostics,
        derive_repair_windows,
    )
    from supeiyin.subtitles.service import SubtitleGenerationError

    profile = ((job.subtitle_quality or {}).get("recovery_plan") or {}).get("alignment_profile")
    automatic = profile not in {"repair", "repair_robust"}
    initial_failure = None

    def failure_evidence(error: SubtitleGenerationError) -> dict[str, object]:
        diagnostics = error.diagnostics
        runtime = diagnostics.get("alignment_runtime") or {}
        return {
            "error": str(error)[:400],
            "failure_class": classify_subtitle_diagnostics(diagnostics, message=str(error)),
            "first_failure": diagnostics.get("first_failure"),
            "mapping_failure": diagnostics.get("mapping_failure"),
            "scoped_repair": diagnostics.get("scoped_repair"),
            "candidate_selection": diagnostics.get("candidate_selection"),
            "inference_executed": runtime.get("inference_executed"),
            "timing_candidate_reused": runtime.get("timing_candidate_reused"),
        }

    imported = job.account_id == "local-subtitle" and isinstance(
        (job.subtitle_quality or {}).get("timing_bundle"),
        dict,
    )
    imported_windows = (
        ((job.subtitle_quality or {}).get("imported_timing_repair_windows") or ())
        if imported and options.get("repair_windows")
        else ()
    )
    if options.get("relayout_only") and not imported:
        return await service._generate_once(job=job, **options)
    if automatic and options.get("repair_windows"):
        # An explicitly scoped caller owns its selected range. Automatic
        # first-pass recovery below may derive a range, but must not enlarge
        # a caller's already-selected scope after publication rejects it.
        return await service._generate_once(job=job, **options)
    refresh_local_evidence = (
        not automatic
        and not options.get("repair_windows")
        and not options.get("clear_cache")
        and ((job.subtitle_quality or {}).get("mapping_failure") or {}).get("failure_kind")
        == "low_mapping_confidence"
    )
    if automatic or (imported and options.get("relayout_only")) or refresh_local_evidence:
        try:
            initial_options = (
                {**options, "force_local": False} if refresh_local_evidence else options
            )
            return await service._generate_once(job=job, **initial_options)
        except SubtitleGenerationError as error:
            if imported:
                imported_windows = error.diagnostics.get("imported_timing_repair_windows") or ()
                if not imported_windows:
                    raise
            windows = derive_repair_windows(
                error.diagnostics,
                audio_duration_ms=sum(int(c.duration_ms or 0) for c in options["chunks"]),
                source_length=len(service._source_text_for_job(job, options["chunks"])),
                error_message=str(error),
            )
            if not windows:
                raise
            # Keep the first algorithm; the user repair action still owns
            # the distinct ASR relocation/full-context recovery strategy.
            initial_failure = failure_evidence(error)
            options["repair_windows"] = windows
            options["relayout_only"] = False
            callback = options.get("progress_callback")
            if callback:
                callback({"stage": "local_repair", "message": "正在校正异常片段"})

    source = service._source_text_for_job(job, options["chunks"])
    duration = sum(int(chunk.duration_ms or 0) for chunk in options["chunks"])
    state_path = service.internal_root / job.id / (
        "automatic-repair-execution.json" if automatic else "repair-execution.json"
    )
    identity = {
        "schema": 1,
        "audio": await asyncio.to_thread(file_sha256, options["merged_path"]),
        "source": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        "execution": (job.subtitle_quality or {}).get("recovery_execution_id", "manual"),
    }
    state = {
        "identity": identity,
        "rounds": 0,
        "elapsed_seconds": 0.0,
        "failures": [],
        "failure_evidence": [initial_failure] if initial_failure else [],
        "windows": list(options.get("repair_windows") or ()),
        "status": "running",
        "initial_windows": list(options.get("repair_windows") or ()),
    }
    if state_path.is_file():
        saved = json.loads(await asyncio.to_thread(state_path.read_text, encoding="utf-8"))
        if saved.get("identity") == identity and saved.get("status") != "completed":
            state = saved
    interrupted_at = state.pop("active_since", None)
    if interrupted_at:
        # An interrupted process cannot report its actual compute duration.
        # Charge the remaining budget conservatively instead of restarting it.
        state["elapsed_seconds"] = min(
            3600.0,
            state["elapsed_seconds"] + max(0.0, time.time() - interrupted_at),
        )

    async def persist() -> None:
        snapshot = json.loads(json.dumps(state))
        write = asyncio.create_task(asyncio.to_thread(write_atomic_json, state_path, snapshot))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            while not write.done():
                with suppress(asyncio.CancelledError):
                    await asyncio.shield(write)
            raise

    while state["rounds"] < 64 and state["elapsed_seconds"] < 3600:
        if state.get("relocated"):
            job.subtitle_quality["recovery_plan"]["alignment_profile"] = "repair_robust"
        options["repair_windows"] = tuple(state["windows"])
        options["scoped_checkpoint_name"] = (
            "scoped-repair.json"
            if state["windows"] == state.get("initial_windows")
            else "scoped-repair-"
            + hashlib.sha256(json.dumps(state["windows"], sort_keys=True).encode()).hexdigest()[:16]
            + ".json"
        )
        if state.get("relocated"):
            options["scoped_checkpoint_name"] = options["scoped_checkpoint_name"].replace(
                ".json",
                "-robust.json",
            )
        elif automatic:
            options["scoped_checkpoint_name"] = options["scoped_checkpoint_name"].replace(
                ".json",
                "-automatic.json",
            )
        options["low_confidence_only"] = bool(state["windows"])
        options["force_local"] = True
        state["rounds"] += 1
        state["active_since"] = time.time()
        await persist()
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(
                service._generate_once(job=job, **options),
                3600 - state["elapsed_seconds"],
            )
            state["status"] = "completed"
            result.quality["recovery_history"] = list(state.get("failure_evidence", ()))
            if imported_windows:
                result.quality["imported_timing_repair"] = {
                    "window_count": len(imported_windows),
                    "requested_audio_ms": sum(
                        w["audio_end_ms"] - w["audio_start_ms"] for w in imported_windows
                    ),
                    "provider": "imported_azure_word_boundary",
                }
            result.quality["repair_execution"] = {
                "rounds": state["rounds"],
                "profile": "fast" if automatic else "repair",
                "elapsed_seconds": round(
                    state["elapsed_seconds"] + time.monotonic() - started,
                    3,
                ),
            }
            try:
                service.publisher._write_quality_report(
                    job=job,
                    source=result.source,
                    quality=result.quality,
                    timing_fallback_reason=str(
                        result.quality.get("timing_fallback_reason", ""),
                    ),
                )
            except OSError as error:
                result.quality["diagnostic_report_error"] = str(error)
            return result
        except SubtitleGenerationError as error:
            # repair_robust removes coarse relocation but otherwise repeats
            # the full-context strategies already present in repair. Skip
            # that fallback only with complete successful attempt evidence
            # for this unchanged, single full-audio input.
            if (
                not automatic
                and not options.get("repair_windows")
                and not options.get("retry_sequences")
                and not state.get("relocated")
                and len(options["chunks"]) == 1
            ):
                details = error.diagnostics.get("alignment_details") or []
                for selection in error.diagnostics.get("candidate_selection") or []:
                    if selection.get("action") == "retained_stronger_candidate":
                        details = selection.get("rejected_alignment_details") or details
                if len(details) == 1 and isinstance(details[0], dict):
                    detail = details[0]
                    attempts = detail.get("attempts") or []
                    if (
                        detail.get("duration_ms") == duration
                        and detail.get("sequence") == options["chunks"][0].sequence
                        and not detail.get("window_id")
                        and len(attempts) >= 2
                        and all(
                            isinstance(a, dict)
                            and a.get("status") == "succeeded"
                            and a.get("attempt_index") == i
                            and a.get("strategy_count") == len(attempts)
                            for i, a in enumerate(attempts, 1)
                        )
                        and {"resegmented_full_context", "paragraph_token100_robust"}
                        <= {a.get("strategy") for a in attempts}
                    ):
                        state["full_fallback_already_evaluated"] = True
            state.setdefault("failure_evidence", []).append(failure_evidence(error))
            state["failure_evidence"] = state["failure_evidence"][-64:]
            error.diagnostics["recovery_history"] = list(state["failure_evidence"])
            error.diagnostics["repair_execution"] = {
                "rounds": state["rounds"],
                "profile": "fast" if automatic else "repair",
                "full_fallback_already_evaluated": bool(
                    state.get("full_fallback_already_evaluated")
                ),
                "elapsed_seconds": round(
                    state["elapsed_seconds"] + time.monotonic() - started,
                    3,
                ),
            }
            if imported_windows:
                error.diagnostics["imported_timing_repair_windows"] = list(imported_windows)
            windows = derive_repair_windows(
                error.diagnostics,
                audio_duration_ms=duration,
                source_length=len(source),
                error_message=str(error),
            )
            key = json.dumps(windows, sort_keys=True)
            unchanged = key == json.dumps(state["windows"], sort_keys=True)
            if not windows or unchanged or key in state["failures"]:
                failure_class = classify_subtitle_diagnostics(
                    error.diagnostics,
                    message=str(error),
                )
                if (
                    not automatic
                    and options.get("repair_windows")
                    and not state.get("relocated")
                    and not state.get("full_fallback_already_evaluated")
                    and failure_class not in NON_ALIGNMENT_FAILURES
                ):
                    state["relocated"] = True
                    state["windows"] = []
                    state["failures"] = []
                    options["retry_sequences"] = None
                    continue
                state["status"] = "failed"
                raise
            state["failures"].append(key)
            state["windows"] = list(windows)
            callback = options.get("progress_callback")
            if callback:
                callback(
                    {
                        "stage": "local_repair",
                        "event": "next_window",
                        "message": "继续修复新发现的异常片段",
                        "round": state["rounds"],
                    }
                )
        finally:
            state["elapsed_seconds"] += time.monotonic() - started
            state.pop("active_since", None)
            try:
                await persist()
            except OSError:
                if state["status"] != "completed":
                    raise

    raise SubtitleGenerationError(
        "强化修复达到本次预算，已保留音频和恢复记录",
        diagnostics={"repair_execution": state, "publication_passed": False},
    )
