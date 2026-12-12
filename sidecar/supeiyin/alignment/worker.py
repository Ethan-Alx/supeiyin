from __future__ import annotations

import argparse
import bisect
import difflib
import gc
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

CHECKPOINT_SCHEMA = 3


def _json_bytes(payload: object) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


# Weight revisions from the bundled openai_whisper-20250625 wheel's _MODELS.
# Keep this module self-contained: it also runs in an isolated managed Python.
MODEL_WEIGHT_SHA256 = {
    "tiny.en": "d3dd57d32accea0b295c96e26691aa14d8822fac7d9d27d5dc00b4ca2826dd03",
    "tiny": "65147644a518d12f04e32d6f3b26facc3f8dd46e5390956a9424a650c0ce22b9",
    "base.en": "25a8566e1d0c1e2231d1c762132cd20e0f96a85d16145c3a00adf5d1ac670ead",
    "base": "ed3a0b6b1c0edf879ad9b11b1af5a0e6ab5db9205f891f668f8b0e6c6326e34e",
    "small.en": "f953ad0fd29cacd07d5a9eda5624af0f6bcf2258be67c92b79389873d91e0872",
    "small": "9ecf779972d90ba49c06d968637d720dd632c55bbf19d441fb42bf17a411e794",
    "medium.en": "d7440d1dc186f76616474e0ff0b3b6b879abc9d1a4926b7adfa41db2d497ab4f",
    "medium": "345ae4da62f9b3d59415adc60127b97c714f32e89e936602e85993674d08dcb1",
    "large-v1": "e4b87e7e0bf463eb8e6956e646f1e277e901512310def2c24bf0e11bd3c28e9a",
    "large-v2": "81f7c96c852ee8fc832187b0132e569d6c3065a3252ed18e56effd0b6a73e524",
    "large-v3": "e5b1a55b89c1367dacf97e3e19bfd829a01529dbfdeefa8caeb59b3f1b81dadb",
    "large": "e5b1a55b89c1367dacf97e3e19bfd829a01529dbfdeefa8caeb59b3f1b81dadb",
    "large-v3-turbo": "aff26ae408abcba5fbf8813c21e62b0941638c5f6eebfb145be0c9839262a19a",
    "turbo": "aff26ae408abcba5fbf8813c21e62b0941638c5f6eebfb145be0c9839262a19a"
}


def model_weight_filename(model: str) -> str:
    return {"large": "large-v3.pt", "turbo": "large-v3-turbo.pt"}.get(model, f"{model}.pt")


def _model_weight_details(model: str, models_dir: Path | None) -> tuple[Path, str | None]:
    if model not in MODEL_WEIGHT_SHA256 and Path(model).is_file():
        return Path(model), _file_sha256(Path(model))
    filename = model_weight_filename(model)
    home = Path.home() / ".cache" / "whisper" / filename
    managed = Path(models_dir) / filename if models_dir is not None else home
    expected = MODEL_WEIGHT_SHA256.get(model)
    observed = {}
    for candidate in dict.fromkeys((managed, home)):
        if candidate.is_file() and candidate.stat().st_size > 1024 * 1024:
            digest = _file_sha256(candidate)
            observed[candidate] = digest
            if expected is None or digest == expected:
                return candidate, digest
    digest = observed.get(managed)
    if digest is None:
        digest = _file_sha256(managed) if managed.is_file() else expected
    return managed, digest


def model_weight_path(model: str, models_dir: Path | None = None) -> Path:
    return _model_weight_details(model, models_dir)[0]


def model_weight_identity(model: str, models_dir: Path | None = None) -> dict[str, object]:
    _path, digest = _model_weight_details(model, models_dir)
    expected = MODEL_WEIGHT_SHA256.get(model)
    # Missing official weights still have an immutable identity. This lets a
    # complete timing/checkpoint cache work offline without installing the model.
    return {
        "model": model,
        "expected_sha256": expected,
        "weights_sha256": digest,
    }


def _write_json_atomic(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{uuid.uuid4().hex}.part")
    try:
        with temporary.open("wb") as stream:
            stream.write(_json_bytes(payload))
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def atomic_replace(
    source: Path,
    destination: Path,
    *,
    attempts: int = 6,
    initial_delay_seconds: float = 0.15,
) -> None:
    """Publish worker output without depending on the frozen Sidecar package.

    This file is copied into the independently managed alignment runtime and is
    executed by that runtime's Python. Keep its executable interface
    self-contained: the managed environment deliberately does not install the
    whole ``supeiyin`` package.
    """

    source = Path(source)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    attempts = max(1, int(attempts))
    for attempt in range(1, attempts + 1):
        try:
            os.replace(source, destination)
            return
        except PermissionError as exc:
            if attempt >= attempts:
                raise PermissionError(
                    f"artifact publish blocked after {attempts} attempts: "
                    f"{source} -> {destination}; {exc}"
                ) from exc
            time.sleep(max(0.0, initial_delay_seconds) * (2 ** (attempt - 1)))


def _language_root(language: str) -> str:
    value = str(language or "auto").lower().replace("_", "-")
    return value if value == "auto" else value.split("-", 1)[0]


def _runtime_profile(capability: object) -> str:
    if not isinstance(capability, tuple | list) or len(capability) < 2:
        return "cpu_optimized"
    try:
        major, minor = int(capability[0]), int(capability[1])
    except (TypeError, ValueError):
        return "cpu_optimized"
    if (major, minor) >= (12, 0):
        return "cuda_blackwell"
    if (major, minor) >= (8, 9):
        return "cuda_ada"
    return "modern_cuda" if (major, minor) >= (7, 5) else "legacy_pascal_cpu"


def _probe_runtime_device(torch_module: object | None = None) -> dict[str, object]:
    try:
        torch = torch_module
        if torch is None:
            import torch as imported_torch

            torch = imported_torch
        cuda_available = False
        cuda_usable = False
        device_name = None
        device_capability = None
        arch_list: list[str] = []
        warning = None
        torch_cuda = getattr(getattr(torch, "version", None), "cuda", None) or None
        try:
            cuda_available = bool(torch.cuda.is_available())
        except Exception as exc:
            warning = f"CUDA availability check failed: {type(exc).__name__}: {exc}"
            cuda_available = False
        if cuda_available:
            try:
                device_name = torch.cuda.get_device_name(0)
                capability = torch.cuda.get_device_capability(0)
                device_capability = f"{int(capability[0])}.{int(capability[1])}"
                arch_list = list(torch.cuda.get_arch_list() or [])
                if _runtime_profile(capability) not in {
                    "cpu_optimized",
                    "legacy_pascal_cpu",
                }:
                    left = torch.ones((16, 16), device="cuda:0")
                    right = torch.ones((16, 16), device="cuda:0")
                    probe_value = (left @ right).sum().item()
                    torch.cuda.synchronize()
                    if not probe_value:
                        raise RuntimeError("CUDA kernel returned an invalid probe value")
                    cuda_usable = True
                else:
                    warning = (
                        f"GPU compute capability {device_capability} is not supported by the "
                        "modern CUDA runtime profile; subtitle alignment will use CPU."
                    )
            except Exception as exc:
                warning = (
                    f"CUDA probe failed: {type(exc).__name__}: {str(exc)[:240]}; "
                    "subtitle alignment will use CPU."
                )
                cuda_usable = False
        return {
            "cuda_available": cuda_available,
            "cuda_usable": cuda_usable,
            "device_name": device_name,
            "device_capability": device_capability,
            "torch_version": getattr(torch, "__version__", None),
            "torch_cuda": torch_cuda,
            "supported_cuda_arches": arch_list[:20],
            "device_status": "cuda"
            if cuda_usable
            else ("cuda_fallback_cpu" if cuda_available else "cpu"),
            "alignment_device": "cuda" if cuda_usable else "cpu",
            "runtime_profile": _runtime_profile(
                device_capability.split(".") if device_capability else None
            ),
            "runtime_probe_warning": warning,
        }
    except Exception as exc:
        return {
            "cuda_available": False,
            "cuda_usable": False,
            "device_name": None,
            "device_capability": None,
            "torch_version": None,
            "torch_cuda": None,
            "device_status": "probe_failed",
            "alignment_device": "cpu",
            "runtime_profile": "cpu_optimized",
            "runtime_probe_error": f"{type(exc).__name__}: {exc}"[:300],
        }


@dataclass(frozen=True, slots=True)
class AlignmentQuality:
    confidence: float
    longest_unmatched_run: int
    max_anchor_chars: int = 0


class ProgressEmitter:
    def __init__(self, *, interval_seconds: float = 10.0) -> None:
        self.interval_seconds = interval_seconds
        self._lock = threading.Lock()
        self._state: dict[str, object] = {}
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        if self._thread is not None:
            self._thread.join(timeout=1)

    def update(self, **state: object) -> None:
        with self._lock:
            self._state.update(state)
            self._state["updated_at"] = time.time()
        self.emit(event="update")

    def emit(self, *, event: str = "heartbeat") -> None:
        with self._lock:
            state = dict(self._state)
        payload = {
            "progress_event": "alignment",
            "event": event,
            "elapsed_seconds": round(time.monotonic() - float(state.get("_started", 0.0)), 3)
            if state.get("_started")
            else 0.0,
            **{key: value for key, value in state.items() if not str(key).startswith("_")},
        }
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), flush=True)

    def _heartbeat_loop(self) -> None:
        while not self._stopped.wait(self.interval_seconds):
            self.emit(event="heartbeat")


def _canonical_characters(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return "".join(
        character for character in normalized if unicodedata.category(character)[:1] in {"L", "N"}
    )


def assess_alignment(source_text: str, aligned_words: list[str]) -> AlignmentQuality:
    source = _canonical_characters(source_text)
    aligned = _canonical_characters("".join(aligned_words))
    if not source or not aligned:
        return AlignmentQuality(
            0.0,
            len(source),
            max((len(_canonical_characters(word)) for word in aligned_words), default=0),
        )
    if source == aligned:
        return AlignmentQuality(
            1.0,
            0,
            max((len(_canonical_characters(word)) for word in aligned_words), default=0),
        )
    matcher = difflib.SequenceMatcher(None, source, aligned, autojunk=False)
    matched = 0
    cursor = 0
    longest_unmatched_run = 0
    for block in matcher.get_matching_blocks():
        if block.a > cursor:
            longest_unmatched_run = max(longest_unmatched_run, block.a - cursor)
        matched += block.size
        cursor = block.a + block.size
    return AlignmentQuality(
        matched / len(source),
        longest_unmatched_run,
        max((len(_canonical_characters(word)) for word in aligned_words), default=0),
    )


def _result_words(result) -> list[str]:
    return [item["text"] for item in _result_timings(result)]


def _result_timings(result) -> list[dict[str, object]]:
    """Keep isolated unresolved word boundaries inside observed phrase bounds.

    This worker runs without the sidecar package. Never invent word durations:
    require positive anchors on both sides and reject long/distant zero runs.
    The broker and publisher still validate the resulting phrase candidates.
    """
    output = []
    words = []
    for segment in result.segments:
        for word in getattr(segment, "words", []) or []:
            start, end = float(word.start), float(word.end)
            text = str(word.word or "")
            if not text.strip() or not math.isfinite(start) or not math.isfinite(end):
                continue
            words.append({"text": text, "start_ms": round(start * 1000),
                          "end_ms": round(end * 1000)})
    index = 0
    while index < len(words):
        left = words[index]
        stop = index + 1
        while stop < len(words) and words[stop]["start_ms"] == words[stop]["end_ms"]:
            stop += 1
        if left["end_ms"] > left["start_ms"]:
            group = words[index:stop + 1]
            text = " ".join(item["text"].strip() for item in group)
            if (1 <= stop - index - 1 <= 2 and stop < len(words)
                    and words[stop]["end_ms"] > words[stop]["start_ms"]
                    and words[stop]["end_ms"] - left["start_ms"] <= 3000
                    and len(text) <= 80
                    and all(0 <= b["start_ms"] - a["end_ms"] <= 120
                            for a, b in zip(group, group[1:], strict=False))):
                output.append({"text": text, "start_ms": left["start_ms"],
                               "end_ms": words[stop]["end_ms"]})
                index = stop + 1
                continue
            output.append(left)
        index += 1
    return output


def _result_word_evidence(result) -> dict[str, object]:
    reasons: dict[str, int] = {}
    first_start = math.inf
    last_end = -math.inf
    duration = 0.0
    raw_count = 0
    invalid_time_count = 0
    rounded_zero_count = 0
    for segment in result.segments:
        for word in getattr(segment, "words", []) or []:
            raw_count += 1
            if not str(getattr(word, "word", "") or "").strip():
                reasons["empty_text"] = reasons.get("empty_text", 0) + 1
                continue
            start = float(getattr(word, "start", 0.0) or 0.0)
            end = float(getattr(word, "end", 0.0) or 0.0)
            finite = math.isfinite(start) and math.isfinite(end)
            if not finite:
                invalid_time_count += 1
            if not end > start:
                reason = "non_positive_duration" if finite else "non_finite_time"
                reasons[reason] = reasons.get(reason, 0) + 1
                continue
            if finite:
                first_start = min(first_start, start)
                last_end = max(last_end, end)
                duration += end - start
                rounded_zero_count += round(end * 1000) <= round(start * 1000)
    return {
        "raw_word_count": raw_count,
        "word_filter_reasons": reasons,
        "non_finite_word_count": invalid_time_count,
        "rounded_zero_word_count": rounded_zero_count,
        # These describe valid anchors, not the media duration or voiced time.
        "valid_timing_span_seconds": round(last_end - first_start, 6)
        if first_start != math.inf else 0.0,
        "valid_timing_duration_seconds": round(duration, 6),
    }


def _timing_candidate_issues(timings, audio_duration_seconds):
    """Cheap temporal eligibility before accepting text coverage as a stop.

    Keep this worker self-contained for the managed alignment environment.
    The service remains responsible for mapping and publication validation.
    """
    if not timings:
        return ["no positive-duration word timings"]
    issues = []
    pairs = [(item["start_ms"], item["end_ms"]) for item in timings]
    if any(start < 0 or end <= start for start, end in pairs) or any(
        current[0] < previous[0] for previous, current in zip(pairs, pairs[1:])
    ):
        issues.append("invalid or non-monotonic word timings")
    if len(pairs) >= 8 and (len(pairs) - len(set(pairs))) / len(pairs) > .25:
        issues.append("too many duplicate word timestamps")
    first = min(start for start, _ in pairs)
    last = max(end for _, end in pairs)
    duration_ms = round(max(0., audio_duration_seconds) * 1000)
    if duration_ms and (first > duration_ms or last > round(duration_ms * 1.2)):
        issues.append("word timings exceed audio duration")
    if duration_ms >= 5000 and last - first < duration_ms * .25:
        issues.append("word timings cover too little audio")
    return issues


def _quality_score(quality: AlignmentQuality) -> tuple[bool, float, int, int]:
    return (
        quality.max_anchor_chars <= 120,
        quality.confidence,
        -quality.longest_unmatched_run,
        -quality.max_anchor_chars,
    )


def align_chunk_adaptively(
    model,
    *,
    audio_path: str,
    source_text: str,
    language: str,
    progress_callback: Callable[[float, float], None] | None = None,
    attempt_callback: Callable[[dict[str, object]], None] | None = None,
    profile: str = "adaptive",
    bounded: bool = False,
    audio_duration_seconds: float = 0,
):
    strategies: list[tuple[str, dict[str, object]]] = [
        (
            "paragraph_token442_fast",
            {
                "original_split": True,
                "token_step": 442,
                "fast_mode": True,
                "stream": True,
                "nonspeech_skip": 5.0,
            },
        ),
        (
            "paragraph_token100_robust",
            {
                "original_split": True,
                "token_step": 100,
                "fast_mode": False,
                "stream": True,
                "nonspeech_skip": 5.0,
            },
        ),
    ]
    if _language_root(language) in {"ja", "ko"}:
        strategies.append(
            (
                "cjk_token25_anchor_repair",
                {
                    "original_split": True,
                    "token_step": 25,
                    "fast_mode": False,
                    "stream": True,
                    "nonspeech_skip": 5.0,
                },
            )
        )
    if profile == "fast":
        # Start with the bounded token budget and full realignment checks.
        # Long-form fast442 lost most anchors in the production regression.
        strategies = [strategies[1],
                      ("paragraph_token100_fast", {**strategies[0][1], "token_step": 100}),
                      *strategies[2:]]
        if bounded and audio_duration_seconds > 0:
            strategies.insert(0, ("bounded_word_alignment", {}))
        elif audio_duration_seconds >= 3600:
            # Hour-long streaming alignment can collapse most words to zero
            # duration. First locate source passages acoustically, then align
            # the unchanged source in bounded passages. Short inputs retain
            # the measured faster direct path.
            strategies.insert(0, ("coarse_word_alignment", {}))
    elif profile in {"repair", "repair_robust"}:
        strategies = [
            ("bounded_word_alignment" if bounded and audio_duration_seconds > 0
             else "coarse_word_alignment", {}),
            ("resegmented_full_context", {
                "original_split": False, "token_step": 442, "fast_mode": False,
                "stream": True, "nonspeech_skip": None,
            }),
            *strategies[1:],
        ]
        if profile == "repair_robust" and not (bounded and audio_duration_seconds > 0):
            strategies = strategies[1:]
    best_result = None
    best_timing_usable = False
    best_quality = AlignmentQuality(0.0, len(_canonical_characters(source_text)))
    best_strategy = strategies[0][0]
    for attempt_index, (strategy, options) in enumerate(strategies, start=1):
        attempt: dict[str, object] = {
            "strategy": strategy,
            "attempt_index": attempt_index,
            "strategy_count": len(strategies),
            "status": "started",
        }
        if attempt_callback:
            attempt_callback(dict(attempt))
        started = time.monotonic()
        try:
            if strategy in {"bounded_word_alignment", "coarse_word_alignment"}:
                locate_progress = progress_callback
                words_progress = progress_callback
                if strategy == "coarse_word_alignment" and progress_callback:
                    def locate_progress(current, total):
                        progress_callback(current, total * 2)

                    def words_progress(current, total):
                        progress_callback(total + current, total * 2)
                segments = ([{"start": 0.0, "end": audio_duration_seconds, "text": source_text}]
                            if strategy == "bounded_word_alignment" else
                            _relocate_source(model, audio_path, source_text, language,
                                             progress_callback=locate_progress, diagnostics=attempt))
                result = model.align_words(
                    # stable-ts derives its callback from tqdm.n; disabling
                    # tqdm also freezes that counter. The managed worker's
                    # stderr is drained separately from structured progress.
                    str(audio_path), segments, language,
                    verbose=False if words_progress else None, regroup=False,
                    stream=True, progress_callback=words_progress,
                )
            else:
                result = model.align(
                    str(audio_path), source_text, language, verbose=None,
                    progress_callback=progress_callback, **options,
                )
        except (RuntimeError, ValueError) as exc:
            attempt.update(
                status="failed",
                error_type=type(exc).__name__,
                error_code="inference_failed",
                alignment_seconds=round(time.monotonic() - started, 3),
            )
            if attempt_callback:
                attempt_callback(dict(attempt))
            if (profile in {"repair", "repair_robust"} or strategy == "coarse_word_alignment") and "out of memory" not in str(exc).lower():
                continue
            # Enhancement is optional once we have a candidate. Its eligibility
            # remains the broker/pipeline's decision; a later inference failure
            # must not discard it. Process cancellation and MemoryError propagate.
            if best_result is None:
                raise
            break
        result_timings = _result_timings(result)
        words = [item["text"] for item in result_timings]
        timing_issues = _timing_candidate_issues(result_timings, audio_duration_seconds)
        timing_usable = not timing_issues
        quality = assess_alignment(source_text, words)
        word_evidence = _result_word_evidence(result)
        attempt.update(
            status="succeeded",
            word_count=len(words),
            **word_evidence,
            filtered_word_count=int(word_evidence["raw_word_count"]) - len(words),
            mapping_confidence=quality.confidence,
            timing_issues=timing_issues,
            longest_unmatched_run=quality.longest_unmatched_run,
            max_anchor_chars=quality.max_anchor_chars,
            alignment_seconds=round(time.monotonic() - started, 3),
        )
        if attempt_callback:
            attempt_callback(dict(attempt))
        if best_result is None or (timing_usable, _quality_score(quality)) > (
            best_timing_usable, _quality_score(best_quality)
        ):
            best_result = result
            best_quality = quality
            best_strategy = strategy
            best_timing_usable = timing_usable
        if (
            timing_usable and quality.confidence >= 0.95
            # The service now corrects localized gaps automatically. Do not
            # rescan an hour of audio when only a bounded source span is missing.
            # This selects a candidate; publication thresholds remain unchanged.
            and quality.longest_unmatched_run <= 256
            and quality.max_anchor_chars <= 120
        ):
            break
    if best_result is None:
        raise RuntimeError("字幕强化对齐未取得有效时间候选")
    return best_result, best_quality, best_strategy


def _relocation_pairs(source, spoken):
    """Match tokens in order without suppressing common words in long scripts.

    Exact edges and unique phrase anchors divide long inputs. Diffing is only
    used inside bounded gaps; unresolved repetitive regions remain unmatched.
    """
    pairs = []
    pending = [(0, len(source), 0, len(spoken))]
    remaining = 16 * (len(source) + len(spoken) + 1)
    while pending:
        left, right, begin, end = pending.pop()
        while left < right and begin < end and source[left] == spoken[begin]:
            pairs.append((begin, left))
            left += 1
            begin += 1
        while left < right and begin < end and source[right-1] == spoken[end-1]:
            right -= 1
            end -= 1
            pairs.append((end, right))
        if left == right or begin == end:
            continue
        size = right - left + end - begin
        remaining -= size
        if remaining < 0:
            continue
        if (right-left) * (end-begin) <= 1_000_000 and size <= 2048:
            matcher = difflib.SequenceMatcher(None, source[left:right], spoken[begin:end], autojunk=False)
            pairs.extend((begin + block.b + i, left + block.a + i)
                         for block in matcher.get_matching_blocks() for i in range(block.size))
            continue

        def unique_phrases(values, start, stop, width):
            positions = {}
            for index in range(start, max(start, stop-width+1)):
                phrase = tuple(values[index:index+width])
                positions[phrase] = index if phrase not in positions else -1
            return positions

        anchors = []
        for width in (8, 4, 2):
            source_phrases = unique_phrases(source, left, right, width)
            spoken_phrases = unique_phrases(spoken, begin, end, width)
            matches = sorted((position, source_phrases[phrase])
                for phrase, position in spoken_phrases.items()
                if position >= 0 and source_phrases.get(phrase, -1) >= 0)
            # Longest increasing chain of source positions in spoken order.
            tails, indexes, parents = [], [], []
            for index, (_, position) in enumerate(matches):
                slot = bisect.bisect_left(tails, position)
                parents.append(indexes[slot-1] if slot else -1)
                if slot == len(tails):
                    tails.append(position)
                    indexes.append(index)
                else:
                    tails[slot], indexes[slot] = position, index
            chain = []
            index = indexes[-1] if indexes else -1
            while index >= 0:
                chain.append(matches[index])
                index = parents[index]
            next_source, next_spoken = left, begin
            for spoken_index, source_index in reversed(chain):
                if spoken_index >= next_spoken and source_index >= next_source:
                    anchors.append((spoken_index, source_index, width))
                    next_spoken, next_source = spoken_index+width, source_index+width
            if anchors:
                break
        next_source, next_spoken = left, begin
        for spoken_index, source_index, width in anchors:
            pending.append((next_source, source_index, next_spoken, spoken_index))
            pairs.extend((spoken_index+i, source_index+i) for i in range(width))
            next_source, next_spoken = source_index+width, spoken_index+width
        if anchors:
            pending.append((next_source, right, next_spoken, end))
    return dict(sorted(pairs))


FAST_COARSE_REVISION = "ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66"
FAST_COARSE_FILES = {
    "config.json": "56a6d8110d311f19c8f0471e562832c7527f146b567275bfca59fcf7c184da9a",
    "model.bin": "d01c3014881c9c6f3133c182f3d2887eb6ca1c789a7538c5c007196857a0a6a9",
    "tokenizer.json": "fb7b63191e9bb045082c79fd742a3106a12c99513ab30df4a0d47fa6cb6fd0ab",
    "vocabulary.txt": "34ce3fe1c5041027b3f8d42912270993f986dbc4bb34cf27f951e34a1e453913",
}


def _accelerated_transcription(model, audio_path, language, *, progress_callback=None,
                               diagnostics=None):
    """Optional coarse locator; its output must still pass source relocation."""
    diagnostics = diagnostics if diagnostics is not None else {}
    diagnostics["stage"] = "resource_preflight"
    import gc
    from types import SimpleNamespace
    import torch

    if not os.environ.get("SUPEIYIN_ALIGNMENT_MODELS_DIR"):
        raise RuntimeError("managed model directory is unavailable")
    models_root = Path(os.environ["SUPEIYIN_ALIGNMENT_MODELS_DIR"])
    model_path = models_root / f"faster-base-{FAST_COARSE_REVISION}"
    # Keep cache/download state inside the managed model directory. Pin both
    # upstream revision and contents; never execute code from a model repo.
    os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "10")
    os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "10")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    dll = None
    previous_path = os.environ.get("PATH", "")
    if sys.platform == "win32":
        library_path = str(Path(torch.__file__).parent / "lib")
        dll = os.add_dll_directory(library_path)
        os.environ["PATH"] = library_path + os.pathsep + previous_path
    accelerated = pipeline = None
    try:
        diagnostics["stage"] = "backend_import"
        from faster_whisper import WhisperModel, BatchedInferencePipeline
        from faster_whisper.utils import download_model
        # Some wheels expose their Python package even when the compiled
        # extension cannot load. Reject that before downloading model weights.
        from ctranslate2.models import Whisper as _WhisperBackend

        def verified():
            return all((model_path / name).is_file() and
                       _file_sha256(model_path / name) == digest
                       for name, digest in FAST_COARSE_FILES.items())

        diagnostics["stage"] = "model_verification"
        if not verified():
            diagnostics["stage"] = "model_download"
            download_model("Systran/faster-whisper-base", output_dir=str(model_path),
                           cache_dir=str(models_root / "faster-cache"), revision=FAST_COARSE_REVISION)
        diagnostics["stage"] = "model_verification"
        if not verified():
            raise ValueError("coarse model integrity check failed")
        device = "cuda" if str(model.device).startswith("cuda") else "cpu"
        diagnostics["stage"] = "model_load"
        accelerated = WhisperModel(str(model_path), device=device,
            compute_type="float16" if device == "cuda" else "int8", cpu_threads=4)
        pipeline = BatchedInferencePipeline(model=accelerated)
        diagnostics["stage"] = "transcription"
        segments, info = pipeline.transcribe(str(audio_path), language=language, batch_size=8,
            beam_size=5, word_timestamps=False, condition_on_previous_text=False)
        located = []
        for item in segments:
            located.append(SimpleNamespace(start=item.start, end=item.end, text=item.text))
            if progress_callback:
                progress_callback(min(item.end, info.duration), info.duration)
        if progress_callback:
            progress_callback(info.duration, info.duration)
        return SimpleNamespace(segments=located)
    finally:
        pipeline = accelerated = None
        gc.collect()
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass
        if dll is not None:
            dll.close()
            os.environ["PATH"] = previous_path


def _relocate_source(model, audio_path, source_text, language, *, progress_callback=None,
                     diagnostics=None):
    """Locate source passages using ASR; never substitute ASR prose for source."""
    diagnostics = diagnostics if diagnostics is not None else {}
    started = time.monotonic()
    # Only the measured default model is accelerated. Other user-selected
    # models retain their own recognition model rather than silently changing.
    if getattr(model, "_supeiyin_model_name", None) == "base":
        acceleration = {"stage": "resource_preflight"}
        try:
            coarse = _accelerated_transcription(model, audio_path, language,
                progress_callback=progress_callback, diagnostics=acceleration)
            acceleration["stage"] = "source_mapping"
            located = _source_segments_from_transcript(coarse, source_text)
            diagnostics.update(coarse_backend="faster_whisper",
                coarse_model_revision=FAST_COARSE_REVISION,
                coarse_seconds=round(time.monotonic() - started, 3))
            return located
        except (ImportError, OSError, RuntimeError, ValueError, AttributeError) as error:
            # An optional accelerator must not turn a working alignment
            # runtime into a failed task. Do not include signed download URLs.
            diagnostics["coarse_acceleration_fallback"] = type(error).__name__
            diagnostics["coarse_acceleration_failure"] = {
                "stage": acceleration["stage"], "error_type": type(error).__name__,
                "errno": getattr(error, "errno", None),
                "winerror": getattr(error, "winerror", None),
            }
    coarse = model.transcribe(
        str(audio_path), language=language, verbose=None, word_timestamps=False,
        regroup=False, condition_on_previous_text=False, progress_callback=progress_callback,
    )
    diagnostics.update(coarse_backend="whisper", coarse_seconds=round(time.monotonic() - started, 3))
    return _source_segments_from_transcript(coarse, source_text)


def _source_segments_from_transcript(coarse, source_text):
    pattern = r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]|[^\W_]+"

    def tokens(text):
        return [(_canonical_characters(m.group()), m.start()) for m in re.finditer(pattern, text)
                if _canonical_characters(m.group())]

    source_tokens = tokens(source_text)
    spoken = []
    segments = []
    for segment in coarse.segments:
        start, end = float(segment.start), float(segment.end)
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
            continue
        first = len(spoken)
        spoken.extend(word for word, _ in tokens(str(segment.text)))
        segments.append((first, len(spoken), start, end))
    pairs = _relocation_pairs([word for word, _ in source_tokens], spoken)
    if not source_tokens or len(pairs) / len(source_tokens) < .90:
        raise ValueError("音频识别不足以可靠定位原稿，改用完整上下文对齐")
    located = []
    for first, last, start, end in segments:
        matched = [pairs[i] for i in range(first, last) if i in pairs]
        if len(matched) < max(1, (last - first) * .5):
            continue
        offset = source_tokens[matched[0]][1]
        if located and (offset <= located[-1][0] or start <= located[-1][1]):
            continue
        located.append((offset, start, end))
    if not located:
        raise ValueError("音频识别未得到可靠的原文片段")
    result = []
    for index, (offset, start, end) in enumerate(located):
        source_start = offset if index else 0
        source_end = located[index + 1][0] if index + 1 < len(located) else len(source_text)
        end = located[index + 1][1] if index + 1 < len(located) else end
        # Reject a drifted location instead of constraining text to a huge gap.
        if end - start > 60:
            raise ValueError("原稿定位范围过宽，改用完整上下文对齐")
        result.append({"start": start, "end": end, "text": source_text[source_start:source_end]})
    return result


def _checkpoint_signature(
    item: dict[str, object],
    *,
    cache_key: str,
    model_size: str,
    language: str,
    weights_identity: dict[str, object] | None = None,
    profile: str = "adaptive",
) -> str:
    audio_path = Path(str(item["audio"]))
    payload = {
        "schema": CHECKPOINT_SCHEMA,
        "worker_sha256": _file_sha256(Path(__file__)),
        "profile": profile,
        "cache_key": cache_key,
        "sequence": int(item.get("sequence", 0) or 0),
        "window_id": int(item.get("window_id", 0) or 0),
        "timeline_offset_ms": int(item.get("timeline_offset_ms", 0) or 0),
        "source_start": int(item.get("source_start", 0) or 0),
        "source_end": int(item.get("source_end", 0) or 0),
        "text": str(item.get("text", "")),
        "audio_sha256": _file_sha256(audio_path),
        "model": model_size,
        "weights_identity": weights_identity or model_weight_identity(
            model_size, Path(os.environ["SUPEIYIN_ALIGNMENT_MODELS_DIR"])
            if os.environ.get("SUPEIYIN_ALIGNMENT_MODELS_DIR") else None,
        ),
        "language": language,
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _read_checkpoint(
    path: Path,
    *,
    signature: str,
    low_confidence_only: bool,
    force_retry: bool = False,
    expected_item: dict[str, object] | None = None,
) -> tuple[list[dict[str, object]], dict[str, object]] | None:
    if force_retry:
        return None
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if (
        not isinstance(payload, dict)
        or payload.get("signature") != signature
        or payload.get("schema") != CHECKPOINT_SCHEMA
    ):
        return None
    timings = payload.get("timings")
    detail = payload.get("detail")
    if not isinstance(timings, list) or not timings or not isinstance(detail, dict):
        return None
    try:
        digest = hashlib.sha256(_json_bytes({"timings": timings, "detail": detail})).hexdigest()
    except (TypeError, ValueError):
        return None
    if payload.get("content_sha256") != digest:
        return None
    previous_end = 0
    for entry in timings:
        if not isinstance(entry, dict) or not isinstance(entry.get("text"), str):
            return None
        start, end = entry.get("start_ms"), entry.get("end_ms")
        if (
            not entry["text"].strip()
            or type(start) is not int
            or type(end) is not int
            or start < previous_end
            or end <= start
        ):
            return None
        previous_end = end
    confidence = detail.get("mapping_confidence")
    if (
        not isinstance(confidence, int | float)
        or isinstance(confidence, bool)
        or not math.isfinite(confidence)
        or not 0 <= confidence <= 1
        or detail.get("word_count") != len(timings)
    ):
        return None
    for key in ("longest_unmatched_run", "max_anchor_chars"):
        if type(detail.get(key)) is not int or detail[key] < 0:
            return None
    if expected_item is not None:
        for key in ("sequence", "window_id", "source_start", "source_end"):
            if (detail.get(key) or 0) != (expected_item.get(key) or 0):
                return None
    if low_confidence_only and (
        float(detail.get("mapping_confidence", 0.0) or 0.0) < 0.98
        or int(detail.get("longest_unmatched_run", 0) or 0) > 48
        or int(detail.get("max_anchor_chars", 0) or 0) > 120
    ):
        return None
    reused_detail = dict(detail)
    reused_detail["checkpoint_reused"] = True
    return [dict(item) for item in timings if isinstance(item, dict)], reused_detail


def _write_checkpoint(
    path: Path,
    *,
    signature: str,
    timings: list[dict[str, object]],
    detail: dict[str, object],
) -> None:
    content = {"timings": timings, "detail": detail}
    _write_json_atomic(
        path,
        {
            "schema": CHECKPOINT_SCHEMA,
            "signature": signature,
            "content_sha256": hashlib.sha256(_json_bytes(content)).hexdigest(),
            **content,
        },
    )


def align_manifest(
    manifest_path: Path,
    output_path: Path,
    *,
    model_size: str,
    language: str,
    checkpoint_dir: Path | None = None,
    cache_key: str = "adhoc",
    low_confidence_only: bool = False,
    retry_sequences: set[int] | None = None,
    profile: str = "adaptive",
    model_cache: dict | None = None,
) -> None:
    items = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    models_dir = os.environ.get("SUPEIYIN_ALIGNMENT_MODELS_DIR")
    weights_identity = model_weight_identity(
        model_size, Path(models_dir) if models_dir else None
    )
    runtime_probe: dict[str, object] = {
        "inference_executed": False, "model_weight_identity": weights_identity
    }
    progress = ProgressEmitter()
    progress.update(
        _started=time.monotonic(),
        stage="checking_checkpoints",
        model=model_size,
        language=_language_root(language),
        total_items=len(items),
        current_index=0,
        **runtime_probe,
    )
    progress.start()
    model = None
    if model_cache and (model_cache.get("identity"), model_cache.get("size")) == (
        weights_identity, model_size,
    ):
        model = model_cache["model"]
        runtime_probe.update(model_cache["runtime"])
        runtime_probe.update(inference_executed=False, model_reused=True, model_load_seconds=0)
    offset_ms = 0
    timings: list[dict[str, object]] = []
    details: list[dict[str, object]] = []
    alignment_language = _language_root(language)
    forced_sequences = set(retry_sequences or set())
    try:
        for item_index, item in enumerate(items, start=1):
            audio_path = Path(str(item["audio"]))
            source_text = str(item.get("text", ""))
            if not audio_path.is_file():
                raise FileNotFoundError(f"missing chunk audio: {audio_path}")
            if not source_text.strip():
                raise ValueError("alignment source text is empty")
            sequence = int(item.get("sequence", len(details) + 1))
            window_id = int(item.get("window_id", 0) or 0)
            progress.update(
                stage="chunk_start",
                model=model_size,
                language=alignment_language,
                current_index=item_index,
                total_items=len(items),
                current_sequence=sequence,
                current_audio=str(audio_path),
                source_characters=len(source_text),
            )
            signature = _checkpoint_signature(
                item,
                cache_key=cache_key,
                model_size=model_size,
                language=alignment_language,
                weights_identity=weights_identity, profile=profile,
            )
            checkpoint_path = (
                Path(checkpoint_dir)
                / (
                    f"{sequence:04d}.window-{window_id:04d}.json"
                    if window_id
                    else f"{sequence:04d}.json"
                )
                if checkpoint_dir is not None
                else None
            )
            cached = (
                _read_checkpoint(
                    checkpoint_path,
                    signature=signature,
                    low_confidence_only=low_confidence_only,
                    force_retry=sequence in forced_sequences,
                    expected_item={**item, "sequence": sequence},
                )
                if checkpoint_path is not None
                else None
            )
            if cached is not None:
                local_timings, detail = cached
            else:
                if model is None:
                    runtime_probe.update(_probe_runtime_device())
                    progress.update(stage="model_loading", **runtime_probe)
                    import stable_whisper

                    load_started = time.monotonic()
                    alignment_device = str(runtime_probe.get("alignment_device") or "cpu")
                    model_options: dict[str, object] = {"device": alignment_device}
                    model_path = model_weight_path(
                        model_size, Path(models_dir) if models_dir else None
                    )
                    if models_dir:
                        model_options["download_root"] = str(model_path.parent)
                    model = stable_whisper.load_model(model_size, **model_options)
                    model._supeiyin_model_name = model_size
                    weights_identity = model_weight_identity(
                        model_size, Path(models_dir) if models_dir else None
                    )
                    runtime_probe["model_weight_identity"] = weights_identity
                    signature = _checkpoint_signature(
                        item, cache_key=cache_key, model_size=model_size,
                        language=alignment_language, weights_identity=weights_identity,
                        profile=profile,
                    )
                    runtime_probe["model_load_seconds"] = round(time.monotonic() - load_started, 3)
                    runtime_probe["model_reused"] = False
                    if model_cache is not None:
                        model_cache.clear()
                        model_cache.update(identity=weights_identity, size=model_size,
                                           model=model, runtime=dict(runtime_probe))
                    progress.update(stage="model_loaded", **runtime_probe)
                runtime_probe["inference_executed"] = True
                started = time.monotonic()
                reported_progress = 0.0
                attempts: list[dict[str, object]] = []

                def on_attempt(
                    attempt: dict[str, object],
                    *,
                    recorded_attempts=attempts,
                ) -> None:
                    nonlocal reported_progress
                    if attempt["status"] == "started":
                        reported_progress = 0.0
                        progress.update(
                            stage="strategy_start",
                            strategy=attempt["strategy"],
                            attempt_index=attempt["attempt_index"],
                            strategy_count=attempt["strategy_count"],
                            audio_progress_seconds=0.0,
                            strategy_progress_percent=0.0,
                            inference_executed=True,
                        )
                    else:
                        recorded_attempts.append(dict(attempt))
                        progress.update(
                            stage="strategy_failed"
                            if attempt["status"] == "failed"
                            else "strategy_completed",
                            strategy_attempt=attempt,
                        )

                def on_audio_progress(
                    current_seconds: float,
                    total_seconds: float,
                    *,
                    _item_index: int = item_index,
                    _sequence: int = sequence,
                    _source_characters: int = len(source_text),
                ) -> None:
                    nonlocal reported_progress
                    total = max(0.0, float(total_seconds or 0.0))
                    current = max(0.0, float(current_seconds or 0.0))
                    item_fraction = min(1.0, current / total) if total else 0.0
                    overall_percent = ((_item_index - 1) + item_fraction) / max(1, len(items)) * 100
                    reported_progress = max(reported_progress, min(99.0, overall_percent))
                    progress.update(
                        stage="chunk_aligning",
                        model=model_size,
                        language=alignment_language,
                        current_index=_item_index,
                        total_items=len(items),
                        current_sequence=_sequence,
                        source_characters=_source_characters,
                        audio_progress_seconds=round(current, 3),
                        audio_duration_seconds=round(total, 3),
                        progress_percent=round(reported_progress, 2),
                        strategy_progress_percent=round(item_fraction * 100, 2),
                    )

                progress.update(
                    stage="chunk_aligning",
                    model=model_size,
                    language=alignment_language,
                    current_index=item_index,
                    total_items=len(items),
                    current_sequence=sequence,
                    source_characters=len(source_text),
                )
                result, quality, strategy = align_chunk_adaptively(
                    model,
                    audio_path=str(audio_path),
                    source_text=source_text,
                    language=alignment_language,
                    profile=profile, bounded=bool(window_id),
                    audio_duration_seconds=float(item.get("duration_ms") or 0) / 1000,
                    progress_callback=on_audio_progress,
                    attempt_callback=on_attempt,
                )
                local_timings = _result_timings(result)
                if not local_timings:
                    raise RuntimeError(f"forced alignment returned no words for chunk {sequence}")
                detail = {
                    "sequence": sequence,
                    "window_id": window_id or None,
                    "source_start": int(item.get("source_start", 0) or 0),
                    "source_end": int(item.get("source_end", 0) or 0),
                    "word_count": len(local_timings),
                    "mapping_confidence": round(quality.confidence, 6),
                    "longest_unmatched_run": quality.longest_unmatched_run,
                    "max_anchor_chars": quality.max_anchor_chars,
                    "strategy": strategy,
                    "alignment_seconds": round(time.monotonic() - started, 3),
                    "checkpoint_reused": False,
                    "attempts": attempts,
                    "runtime": dict(runtime_probe),
                }
                if checkpoint_path is not None:
                    _write_checkpoint(
                        checkpoint_path,
                        signature=signature,
                        timings=local_timings,
                        detail=detail,
                    )
            timeline_offset_ms = int(item.get("timeline_offset_ms", offset_ms) or 0)
            timings.extend(
                {
                    **entry,
                    "start_ms": timeline_offset_ms + int(entry["start_ms"]),
                    "end_ms": timeline_offset_ms + int(entry["end_ms"]),
                }
                for entry in local_timings
            )
            duration_ms = int(item.get("duration_ms", 0) or 0)
            if duration_ms <= 0:
                duration_ms = max(int(entry["end_ms"]) for entry in local_timings)
            detail["duration_ms"] = duration_ms
            detail["timeline_offset_ms"] = timeline_offset_ms
            details.append(detail)
            offset_ms += duration_ms
            progress.update(
                stage="chunk_completed",
                model=model_size,
                language=alignment_language,
                current_index=item_index,
                total_items=len(items),
                current_sequence=sequence,
                mapping_confidence=detail.get("mapping_confidence"),
                longest_unmatched_run=detail.get("longest_unmatched_run"),
                alignment_seconds=detail.get("alignment_seconds"),
                checkpoint_reused=detail.get("checkpoint_reused"),
                progress_percent=round(item_index / max(1, len(items)) * 100, 2),
            )
    finally:
        progress.stop()
    output_path = Path(output_path)
    _write_json_atomic(
        output_path, {"timings": timings, "details": details, "runtime": runtime_probe}
    )


def _session_main() -> int:
    """Serve only this parent's sequential alignment requests until stdin closes."""
    model_cache: dict = {}
    for line in sys.stdin:
        request = json.loads(line)
        response = {"session_result": request["id"], "returncode": 0}
        try:
            main(request["arguments"], model_cache=model_cache)
        except (Exception, SystemExit) as error:
            model_cache.clear()
            gc.collect()
            try:
                import torch

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass
            response.update(returncode=1, error=f"{type(error).__name__}: {error}"[-4096:])
        print(json.dumps(response, ensure_ascii=False), flush=True)
    return 0


def main(argv: list[str] | None = None, *, model_cache: dict | None = None) -> int:
    if argv is None and sys.argv[1:] == ["--session"]:
        return _session_main()
    parser = argparse.ArgumentParser(description="Produce raw stable-whisper timing anchors")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model", default="base")
    parser.add_argument("--language", default="auto")
    parser.add_argument("--checkpoint-dir", type=Path)
    parser.add_argument("--cache-key", default="adhoc")
    parser.add_argument("--low-confidence-only", action="store_true")
    parser.add_argument("--retry-sequences", default="")
    parser.add_argument(
        "--profile", choices=["fast", "repair", "repair_robust", "adaptive"], default="fast",
    )
    args = parser.parse_args(argv)
    retry_sequences = {
        int(value)
        for value in str(args.retry_sequences).split(",")
        if value.strip().isdigit() and int(value) > 0
    }
    align_manifest(
        args.manifest,
        args.out,
        model_size=args.model,
        language=args.language,
        checkpoint_dir=args.checkpoint_dir,
        cache_key=args.cache_key,
        low_confidence_only=args.low_confidence_only,
        retry_sequences=retry_sequences,
        profile=args.profile,
        model_cache=model_cache,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
