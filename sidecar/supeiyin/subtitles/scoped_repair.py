"""Bounded, durable local repair orchestration behind SubtitleService.generate."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path

from supeiyin.subtitles.canonical import canonicalize_timing_text
from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline, TimingMappingError, source_atoms
from supeiyin.subtitles.timing_store import write_atomic_json
from supeiyin.subtitles.timing_trust import evaluate_timing_trust

REPAIR_POLICY_VERSION = 6
MAX_REPAIR_WINDOWS = 16
MAX_REPAIR_ATTEMPTS = 64
MAX_REPAIR_EXPANSIONS = 2
MAX_REPAIR_SECONDS = 1800
MAX_STATE_BYTES = 32 * 1024 * 1024


class ScopedRepairError(RuntimeError):
    def __init__(self, reason: str, summary: dict[str, object]):
        self.summary = {**summary, "stop_reason": reason}
        message = f"scoped subtitle repair stopped: {reason}"
        window = (summary.get("last_attempt") or {}).get("window") or {}
        if reason in {"no further trusted context or expansion limit reached",
                      "unchanged failed window", "repair budget exhausted"} and all(
            type(window.get(key)) is int for key in ("audio_start_ms", "audio_end_ms")
        ):
            def stamp(value):
                seconds, millis = divmod(value, 1000)
                minutes, seconds = divmod(seconds, 60)
                hours, minutes = divmod(minutes, 60)
                return f"{hours:02}:{minutes:02}:{seconds:02}.{millis:03}"
            location = f"{stamp(window['audio_start_ms'])}–{stamp(window['audio_end_ms'])}"
            message += f"；音频 {location} 的字幕匹配仍未通过校验"
            self.summary["required_action"] = (
                f"请核对音频 {location} 与对应原稿；原音频和已验证的时间数据已保留。")
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class ScopedRepairResult:
    timings: tuple[RawTiming, ...]
    source: str
    message: str
    details: tuple[dict[str, object], ...]
    runtime: dict[str, object]


def _encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def _timings_payload(timings):
    return [{"text": item.text, "start_ms": item.start_ms, "end_ms": item.end_ms}
            for item in timings]


def _windows(values, source_length, duration):
    windows = []
    for raw in values:
        item = {key: int(raw[key]) for key in (
            "source_start", "source_end", "audio_start_ms", "audio_end_ms",
        )}
        item["sequence"] = int(raw.get("sequence") or 1)
        if not (0 <= item["source_start"] < item["source_end"] <= source_length
                and 0 <= item["audio_start_ms"] < item["audio_end_ms"] <= duration):
            raise ValueError("repair window is outside the fixed source/audio bounds")
        windows.append(item)
    windows.sort(key=lambda item: (item["audio_start_ms"], item["source_start"]))
    merged = []
    for item in windows:
        if merged:
            previous = merged[-1]
            audio_overlap = item["audio_start_ms"] < previous["audio_end_ms"]
            source_overlap = (item["source_start"] < previous["source_end"]
                              and item["source_end"] > previous["source_start"])
            if audio_overlap != source_overlap:
                raise ValueError("repair windows have inconsistent source/audio overlap")
            if audio_overlap:
                previous["audio_end_ms"] = max(previous["audio_end_ms"], item["audio_end_ms"])
                previous["source_start"] = min(previous["source_start"], item["source_start"])
                previous["source_end"] = max(previous["source_end"], item["source_end"])
                continue
            if item["source_start"] < previous["source_end"]:
                raise ValueError("repair windows have inconsistent source/audio order")
        merged.append(dict(item))
    if len(merged) > MAX_REPAIR_WINDOWS:
        raise ValueError("repair plan exceeds the window limit")
    return merged


class ScopedRepair:
    def __init__(
        self, *, path: Path, identity: dict, source_text: str, language: str,
        audio_duration_ms: int, windows, baseline, pipeline: SubtitlePipeline,
    ):
        self.path = path
        self.source_text = source_text
        self.language = language
        self.duration = audio_duration_ms
        self.windows = _windows(windows, len(source_text), audio_duration_ms)
        self.pipeline = pipeline
        self.current_runtime = {}
        self.audio_budget = min(audio_duration_ms, max(
            60_000, min(600_000, audio_duration_ms // 4),
        ))
        self.identity = {**identity, "windows": self.windows, "policy": {
            "version": REPAIR_POLICY_VERSION, "max_windows": MAX_REPAIR_WINDOWS,
            "max_attempts": MAX_REPAIR_ATTEMPTS, "max_expansions": MAX_REPAIR_EXPANSIONS,
            "deadline_seconds": MAX_REPAIR_SECONDS, "audio_budget_ms": self.audio_budget,
        }}
        self.state = {
            "timings": _timings_payload(baseline),
            "original_timings": _timings_payload(baseline),
            "windows": [{"window": item, "status": "pending", "expansion": 0}
                        for item in self.windows],
            "attempts": [], "consumed_audio_ms": 0, "elapsed_seconds": 0.0,
            "active_since": None,
        }

    def confirm_alignment_identity(self, identity):
        if self.identity.get("alignment_identity") == identity:
            return
        if any(entry["status"] == "completed" for entry in self.state["windows"]):
            raise ScopedRepairError("alignment identity changed during repair", self.summary())
        # Initial runtime preparation can replace corrupt weights. Bind the
        # first accepted window to the verified identity actually used; never
        # relabel earlier completed windows when a later model changes.
        self.identity["alignment_identity"] = identity

    def _load(self):
        if not self.path.exists():
            return
        try:
            with self.path.open("rb") as stream:
                data = stream.read(MAX_STATE_BYTES + 1)
            if len(data) > MAX_STATE_BYTES:
                raise ValueError("state exceeds size limit")
            payload = json.loads(data)
            state = payload["state"]
            if (payload["schema"] != 1 or payload["state_sha256"] !=
                    hashlib.sha256(_encode(state)).hexdigest()):
                raise ValueError("state integrity check failed")
            previous_identity = payload["identity"]
            new_execution = previous_identity.get("recovery_execution_id") != self.identity.get(
                "recovery_execution_id")
            if ({key:value for key,value in previous_identity.items() if key != "recovery_execution_id"}
                    != {key:value for key,value in self.identity.items() if key != "recovery_execution_id"}):
                return
            if self.state["original_timings"] not in (
                state["original_timings"], state["timings"],
            ):
                # Resume accepts the original candidate or our last validated
                # merge. Genuinely new timing evidence starts a different plan.
                return
            if len(state["windows"]) != len(self.windows) or len(state["attempts"]) > 64:
                raise ValueError("state shape is invalid")
            if (not isinstance(state["consumed_audio_ms"], int)
                    or not 0 <= state["consumed_audio_ms"] <= self.audio_budget
                    or not isinstance(state["elapsed_seconds"], int | float)
                    or not math.isfinite(state["elapsed_seconds"])
                    or state["elapsed_seconds"] < 0):
                raise ValueError("state budget is invalid")
            if state["active_since"] is not None and (
                not isinstance(state["active_since"], int | float)
                or not math.isfinite(state["active_since"])
            ):
                raise ValueError("state active clock is invalid")
            for item, original in zip(state["windows"], self.windows, strict=True):
                _windows([item["window"]], len(self.source_text), self.duration)
                if item["status"] not in {"pending", "rejected", "completed", "failed", "blocked"}:
                    raise ValueError("unknown repair window state")
                if not 0 <= item["expansion"] <= MAX_REPAIR_EXPANSIONS or any(
                    item["window"][key] > original[key]
                    for key in ("source_start", "audio_start_ms")
                ) or any(item["window"][key] < original[key]
                         for key in ("source_end", "audio_end_ms")):
                    raise ValueError("repair window no longer contains its original scope")
            for entry in [*state["timings"], *state["original_timings"]]:
                RawTiming(**entry)
            if new_execution:
                for entry in state["windows"]:
                    if entry["status"] in {"failed", "rejected"} and not entry.get("expandable"):
                        # A new user attempt may recover a transient runtime
                        # failure. Identical validated mapping failures keep
                        # their exhausted context; a click alone adds no evidence.
                        entry["status"] = "pending"
                        entry.pop("stop_reason", None)
            self.state = state
            if state["active_since"] is not None:
                # A killed owner cannot report its elapsed time. Charge the
                # observed interval conservatively instead of resetting it.
                state["elapsed_seconds"] += max(0, time.time() - state["active_since"])
                state["active_since"] = None
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ScopedRepairError("repair checkpoint is invalid", self.summary()) from error

    def _save(self):
        payload = {
            "schema": 1, "identity": self.identity, "state": self.state,
            "state_sha256": hashlib.sha256(_encode(self.state)).hexdigest(),
        }
        if len(_encode(payload)) > MAX_STATE_BYTES:
            raise ScopedRepairError("repair checkpoint exceeds size limit", self.summary())
        write_atomic_json(self.path, payload)

    async def _persist(self):
        # A cancelled await must not leave an older background write racing
        # the next execution of this same task.
        task = asyncio.create_task(asyncio.to_thread(self._save))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
        if cancelled:
            raise asyncio.CancelledError()

    def summary(self):
        seconds = [attempt["alignment_seconds"] for attempt in self.state["attempts"]
                   if attempt.get("alignment_seconds") is not None]
        return {
            "alignment_seconds": round(sum(seconds), 3) if seconds else None,
            "policy_version": REPAIR_POLICY_VERSION,
            "window_count": len(self.state["windows"]),
            "completed_windows": sum(item["status"] == "completed"
                                     for item in self.state["windows"]),
            "attempt_count": len(self.state["attempts"]),
            "consumed_audio_ms": self.state["consumed_audio_ms"],
            "audio_budget_ms": self.audio_budget,
            "elapsed_seconds": round(self.state["elapsed_seconds"], 3),
            "deadline_seconds": MAX_REPAIR_SECONDS,
            "max_expansions_per_window": MAX_REPAIR_EXPANSIONS,
            "last_attempt": dict(self.state["attempts"][-1]) if self.state["attempts"] else None,
        }

    def _context_anchors(self):
        atoms = source_atoms(self.source_text, self.language)
        pieces = [canonicalize_timing_text(atom.text) for atom in atoms]
        canonical = "".join(pieces)
        owners = [index for index, piece in enumerate(pieces) for _character in piece]
        timings = [RawTiming(**item) for item in self.state["original_timings"]]
        anchors = []
        for index in range(len(timings)):
            # Single anchors can be ambiguous (especially repeated words/CJK).
            # Try short contiguous groups; never choose an arbitrary occurrence.
            for length in (1, 2, 4, 8):
                group = timings[index:index + length]
                if len(group) != length:
                    continue
                needle = canonicalize_timing_text("".join(item.text for item in group))
                position = canonical.find(needle) if needle else -1
                if position < 0 or canonical.find(needle, position + 1) >= 0:
                    continue
                start = atoms[owners[position]].source_start
                end = atoms[owners[position + len(needle) - 1]].source_end
                if canonicalize_timing_text(self.source_text[start:end]) != needle:
                    continue
                audio_start, audio_end = group[0].start_ms, group[-1].end_ms
                if not 0 <= audio_start < audio_end <= self.duration or any(
                    current.start_ms < previous.end_ms
                    for previous, current in zip(group, group[1:], strict=False)
                ):
                    continue
                local = [RawTiming(item.text, item.start_ms - audio_start,
                                   item.end_ms - audio_start) for item in group]
                if not evaluate_timing_trust(
                    provider="local_forced_alignment", source_text=self.source_text[start:end],
                    timings=local, audio_duration_ms=audio_end - audio_start,
                ).trusted:
                    continue
                anchors.append({"source_start": start, "source_end": end,
                                "audio_start_ms": audio_start, "audio_end_ms": audio_end})
                break
        return anchors

    def _expand(self, entry):
        window = entry["window"]
        if entry["expansion"] >= MAX_REPAIR_EXPANSIONS:
            return None
        anchors = self._context_anchors()
        # A drifted sentence can place both neighbouring anchors ten seconds
        # early. Two small radii then repeat an acoustically truncated request.
        # Keep the first correction cheap; the final expansion crosses that
        # region while retaining paired source boundaries and a 60s ceiling.
        window_limit = min(60_000, self.audio_budget - self.state["consumed_audio_ms"])
        context = (2_500 if entry["expansion"] == 0 else
                   max(0, (window_limit - window["audio_end_ms"] + window["audio_start_ms"]) // 2))
        left = [item for item in anchors if item["source_end"] <= window["source_start"]
                and item["audio_end_ms"] <= window["audio_start_ms"]
                and item["audio_start_ms"] >= window["audio_start_ms"] - context]
        right = [item for item in anchors if item["source_start"] >= window["source_end"]
                 and item["audio_start_ms"] >= window["audio_end_ms"]
                 and item["audio_end_ms"] <= window["audio_end_ms"] + context]
        enlarged = dict(window)
        for side, candidates in (("start", left), ("end", right)):
            if not candidates:
                # A misplaced anchor may hide seconds of preceding speech.
                # No anchor inside the preferred radius does not mean there is
                # no context: cross the gap to the closest compatible boundary,
                # bounded by one model audio window and the existing budget.
                candidates = [item for item in anchors if (
                    side == "start"
                    and item["source_end"] <= window["source_start"]
                    and item["audio_end_ms"] <= window["audio_start_ms"]
                    and item["audio_start_ms"] >= window["audio_start_ms"] - 30000
                    or side == "end"
                    and item["source_start"] >= window["source_end"]
                    and item["audio_start_ms"] >= window["audio_end_ms"]
                    and item["audio_end_ms"] <= window["audio_end_ms"] + 30000
                )]
                candidates.sort(key=lambda item: item[f"audio_{side}_ms"], reverse=side == "start")
                candidates = candidates[:1]
            # Select the outer trusted boundary. The nearest boundary grows
            # dense speech by only one word despite a seconds-wide budget.
            candidates.sort(key=lambda item: item[f"audio_{side}_ms"], reverse=side == "end")
            for anchor in candidates:
                trial = {**enlarged, f"audio_{side}_ms": anchor[f"audio_{side}_ms"],
                         f"source_{side}": anchor[f"source_{side}"]}
                if trial["audio_end_ms"] - trial["audio_start_ms"] > window_limit:
                    continue
                # Other scheduled/completed windows own their ranges. Expansion
                # cannot quietly replace their validated results.
                if any(
                    other is not entry and (
                        trial["audio_start_ms"] < other["window"]["audio_end_ms"]
                        and trial["audio_end_ms"] > other["window"]["audio_start_ms"]
                        or trial["source_start"] < other["window"]["source_end"]
                        and trial["source_end"] > other["window"]["source_start"]
                    ) for other in self.state["windows"]
                ):
                    continue
                enlarged = trial
                break
        return enlarged if enlarged != window else None

    def _validate_result(self, candidate, baseline, window):
        start, end = window["audio_start_ms"], window["audio_end_ms"]
        def outside(values):
            return tuple(item for item in values if item.end_ms <= start or item.start_ms >= end)
        if outside(candidate.timings) != outside(baseline):
            raise ValueError("repair changed timing anchors outside its window")
        inside = [item for item in candidate.timings if item.end_ms > start and item.start_ms < end]
        if not inside or any(item.start_ms < start or item.end_ms > end for item in inside):
            raise ValueError("repair anchors cross the requested window boundary")
        local = [RawTiming(item.text, item.start_ms - start, item.end_ms - start)
                 for item in inside]
        source = self.source_text[window["source_start"]:window["source_end"]]
        report = evaluate_timing_trust(
            provider=candidate.source, source_text=source, timings=local,
            audio_duration_ms=end - start,
        )
        if not report.trusted:
            raise ValueError("repair window timing is untrusted: " + "; ".join(report.reasons))
        self.pipeline.build(
            source_text=source, language=self.language, timings=local,
            audio_duration_ms=end - start,
            minimum_mapping_confidence=0.95, maximum_unmatched_run=256, warning_unmatched_run=64,
        )

    async def _run_window(self, number, entry, *, align, arguments, save_candidate, progress):
        executed = False
        while entry["status"] != "completed":
            if entry["status"] == "pending":
                seed = entry["window"]
                chars = len(canonicalize_timing_text(
                    self.source_text[seed["source_start"]:seed["source_end"]]))
                duration = seed["audio_end_ms"] - seed["audio_start_ms"]
                # This is a request for more acoustic context, not a subtitle
                # reading-speed gate. Never force a passage into a collapsed
                # seed merely because its numeric coordinates are in bounds.
                if chars > max(8, duration * .05):
                    entry.update(status="rejected", expandable=True,
                        rejection_reason="repair window needs wider spoken context")
            if entry["status"] == "rejected":
                expanded = await asyncio.to_thread(self._expand, entry) if entry.get(
                    "expandable", False,
                ) else None
                if expanded is None:
                    reason = ("no further trusted context or expansion limit reached"
                              if entry.get("expandable") else entry["rejection_reason"])
                    if entry.get("expandable") and self.audio_budget - self.state[
                        "consumed_audio_ms"
                    ] <= entry["window"]["audio_end_ms"] - entry["window"]["audio_start_ms"]:
                        reason = "repair budget exhausted"
                    entry.update(status="failed", stop_reason=reason)
                else:
                    entry.update(window=expanded, expansion=entry["expansion"] + 1,
                                 status="pending")
                await self._persist()
                if progress and expanded is not None:
                    progress({"stage": "local_repair", "event": "expanding", "window": number,
                              "repair_state": self.summary(), "repair_window": expanded})
            if entry["status"] in {"failed", "blocked"}:
                raise ScopedRepairError(entry.get("stop_reason", "unchanged failed window"),
                                        self.summary())
            window = entry["window"]
            cost = window["audio_end_ms"] - window["audio_start_ms"]
            remaining = MAX_REPAIR_SECONDS - self.state["elapsed_seconds"]
            if (self.state["consumed_audio_ms"] + cost > self.audio_budget
                    or len(self.state["attempts"]) >= MAX_REPAIR_ATTEMPTS or remaining <= 0):
                entry.update(status="blocked", stop_reason="repair budget exhausted")
                await self._persist()
                raise ScopedRepairError(entry["stop_reason"], self.summary())
            baseline = tuple(RawTiming(**item) for item in self.state["timings"])
            attempt = {"window": dict(window), "number": number, "status": "running",
                       "attempt_index": len(self.state["attempts"]) + 1,
                       "expansion": entry["expansion"]}
            self.state["attempts"].append(attempt)
            self.state["consumed_audio_ms"] += cost
            self.state["active_since"] = time.time()
            started = time.monotonic()
            phase = "reservation"
            try:
                await self._persist()
                phase = "alignment"
                candidate = await asyncio.wait_for(align(
                    **{**arguments, "repair_windows": (window,), "baseline_timings": baseline,
                       "whole_document": False, "low_confidence_only": False,
                       "retry_sequences": None},
                ), timeout=remaining)
                executed |= bool((getattr(candidate, "runtime", None) or {}).get(
                    "inference_executed", True,
                ))
                runtime = dict(getattr(candidate, "runtime", None) or {})
                measured = [
                    detail["alignment_seconds"] for detail in getattr(candidate, "details", ())
                    if isinstance(detail, dict) and detail.get("alignment_seconds") is not None
                ]
                if measured:
                    attempt["alignment_seconds"] = sum(measured)
                if not self.current_runtime or runtime.get("inference_executed"):
                    self.current_runtime = runtime
                phase = "candidate_save"
                await save_candidate(candidate, False)
                phase = "validation"
                await asyncio.to_thread(self._validate_result, candidate, baseline, window)
                phase = "accepted_save"
                await save_candidate(candidate, True)
                self.state["timings"] = _timings_payload(candidate.timings)
                entry["runtime"] = runtime
                entry["status"] = "completed"
                attempt["status"] = "completed"
            except asyncio.CancelledError:
                attempt["status"] = "interrupted"
                raise
            except Exception as error:
                if isinstance(error, OSError) and phase in {
                    "reservation", "candidate_save", "accepted_save",
                }:
                    # Storage failure is not evidence against this window.
                    # Stop this run but allow the same plan to resume once
                    # storage is available; do not expand or reject its text.
                    attempt.update(status="interrupted", phase=phase,
                                   reason=f"{type(error).__name__}: {error}"[:240])
                    if phase == "reservation":
                        self.state["consumed_audio_ms"] -= cost
                    raise
                attempt["status"] = "failed"
                attempt["reason"] = f"{type(error).__name__}: {error}"[:240]
                mapping = getattr(error, "diagnostics", None)
                if isinstance(mapping, dict):
                    attempt["window_mapping"] = {key: mapping[key] for key in (
                        "failure_kind", "mapping_confidence", "first_unmatched_canonical_offset",
                        "source_canonical_characters", "timing_canonical_characters",
                    ) if key in mapping}
                    attempt["window_mapping"]["offset_basis"] = "window_canonical_source"
                boundary_conflict = (
                    phase == "alignment" and isinstance(error, TimingMappingError)
                    and error.diagnostics.get("failure_kind") == "repair_boundary_conflict"
                )
                entry.update(status="rejected", rejection_reason=attempt["reason"],
                             expandable=boundary_conflict or (
                                 phase == "validation" and isinstance(error, ValueError)))
            finally:
                self.state["elapsed_seconds"] += time.monotonic() - started
                self.state["active_since"] = None
                await self._persist()
                if progress:
                    progress({"stage": "local_repair", "event": attempt["status"],
                              "window": number, "repair_window": window,
                              "repair_state": self.summary()})
        return executed

    async def run(self, *, align, arguments, save_candidate, progress):
        await asyncio.to_thread(self._load)
        if not self.state["timings"]:
            raise ScopedRepairError("baseline timings are unavailable", self.summary())
        executed = False
        try:
            for number, entry in enumerate(self.state["windows"], 1):
                executed |= await self._run_window(
                    number, entry, align=align, arguments=arguments,
                    save_candidate=save_candidate, progress=progress,
                )
        except OSError as error:
            raise ScopedRepairError(str(error), {
                **self.summary(), "failure_class": "storage_unavailable", "resumable": True,
            }) from error
        summary = self.summary()
        return ScopedRepairResult(
            timings=tuple(RawTiming(**item) for item in self.state["timings"]),
            source="local_forced_alignment", message="bounded subtitle windows repaired",
            details=({"scope": "repair_windows", **summary},),
            runtime={
                **self.current_runtime,
                "inference_executed": executed, "scoped_repair": summary,
                "window_runtime_history": [
                    {"window": number, "runtime": entry.get("runtime", {})}
                    for number, entry in enumerate(self.state["windows"], 1)
                ],
            },
        )
