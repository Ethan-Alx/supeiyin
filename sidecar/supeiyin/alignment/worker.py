from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import threading
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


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
        character
        for character in normalized
        if unicodedata.category(character)[:1] in {"L", "N"}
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
    return [
        str(word.word)
        for segment in result.segments
        for word in (getattr(segment, "words", []) or [])
        if str(getattr(word, "word", "") or "").strip()
        and float(getattr(word, "end", 0.0) or 0.0)
        > float(getattr(word, "start", 0.0) or 0.0)
    ]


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
    best_result = None
    best_quality = AlignmentQuality(0.0, len(_canonical_characters(source_text)))
    best_strategy = strategies[0][0]
    for strategy, options in strategies:
        result = model.align(
            str(audio_path),
            source_text,
            language,
            verbose=None,
            progress_callback=progress_callback,
            **options,
        )
        quality = assess_alignment(source_text, _result_words(result))
        if best_result is None or _quality_score(quality) > _quality_score(best_quality):
            best_result = result
            best_quality = quality
            best_strategy = strategy
        if (
            quality.confidence >= 0.98
            and quality.longest_unmatched_run <= 48
            and quality.max_anchor_chars <= 120
        ):
            break
    return best_result, best_quality, best_strategy


def _checkpoint_signature(
    item: dict[str, object],
    *,
    cache_key: str,
    model_size: str,
    language: str,
) -> str:
    audio_path = Path(str(item["audio"]))
    stat = audio_path.stat()
    payload = {
        "cache_key": cache_key,
        "sequence": int(item.get("sequence", 0) or 0),
        "window_id": int(item.get("window_id", 0) or 0),
        "timeline_offset_ms": int(item.get("timeline_offset_ms", 0) or 0),
        "source_start": int(item.get("source_start", 0) or 0),
        "source_end": int(item.get("source_end", 0) or 0),
        "text": str(item.get("text", "")),
        "audio_path": str(audio_path.resolve()),
        "audio_size": stat.st_size,
        "audio_mtime_ns": stat.st_mtime_ns,
        "model": model_size,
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
) -> tuple[list[dict[str, object]], dict[str, object]] | None:
    if force_retry:
        return None
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if payload.get("signature") != signature:
        return None
    timings = payload.get("timings")
    detail = payload.get("detail")
    if not isinstance(timings, list) or not timings or not isinstance(detail, dict):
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
    path.parent.mkdir(parents=True, exist_ok=True)
    part_path = path.with_suffix(f"{path.suffix}.part")
    part_path.write_text(
        json.dumps(
            {
                "signature": signature,
                "timings": timings,
                "detail": detail,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    atomic_replace(part_path, path)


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
) -> None:
    items = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    runtime_probe = _probe_runtime_device()
    progress = ProgressEmitter()
    progress.update(
        _started=time.monotonic(),
        stage="model_loading",
        model=model_size,
        language=_language_root(language),
        total_items=len(items),
        current_index=0,
        **runtime_probe,
    )
    progress.start()
    import stable_whisper

    load_started = time.monotonic()
    alignment_device = str(runtime_probe.get("alignment_device") or "cpu")
    model = stable_whisper.load_model(model_size, device=alignment_device)
    progress.update(
        stage="model_loaded",
        model=model_size,
        model_load_seconds=round(time.monotonic() - load_started, 3),
        total_items=len(items),
        current_index=0,
    )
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
                )
                if checkpoint_path is not None
                else None
            )
            if cached is not None:
                local_timings, detail = cached
            else:
                started = time.monotonic()
                reported_progress = 0.0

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
                    overall_percent = (
                        ((_item_index - 1) + item_fraction) / max(1, len(items)) * 100
                    )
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
                    progress_callback=on_audio_progress,
                )
                local_timings = []
                for segment in result.segments:
                    for word in getattr(segment, "words", []) or []:
                        start_ms = round(float(getattr(word, "start", 0.0) or 0.0) * 1_000)
                        end_ms = round(float(getattr(word, "end", 0.0) or 0.0) * 1_000)
                        text = str(getattr(word, "word", "") or "")
                        if not text.strip() or end_ms <= start_ms:
                            continue
                        local_timings.append(
                            {
                                "text": text,
                                "start_ms": start_ms,
                                "end_ms": end_ms,
                            }
                        )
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
    output_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = output_path.with_suffix(f"{output_path.suffix}.part")
    part_path.write_text(
        json.dumps(
            {"timings": timings, "details": details, "runtime": runtime_probe},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    atomic_replace(part_path, output_path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Produce raw stable-whisper timing anchors")
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--model", default="base")
    parser.add_argument("--language", default="auto")
    parser.add_argument("--checkpoint-dir", type=Path)
    parser.add_argument("--cache-key", default="adhoc")
    parser.add_argument("--low-confidence-only", action="store_true")
    parser.add_argument("--retry-sequences", default="")
    args = parser.parse_args()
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
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
