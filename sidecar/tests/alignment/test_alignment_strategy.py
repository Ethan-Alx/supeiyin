from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from supeiyin.alignment.worker import (
    AlignmentQuality,
    align_chunk_adaptively,
    align_manifest,
    assess_alignment,
)


@dataclass
class FakeWord:
    word: str
    start: float
    end: float


@dataclass
class FakeSegment:
    words: list[FakeWord]


@dataclass
class FakeResult:
    segments: list[FakeSegment]



@pytest.fixture(autouse=True)
def isolated_model_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "isolated-home")

def _result(text: str) -> FakeResult:
    words = text.split()
    return FakeResult(
        [
            FakeSegment(
                [
                    FakeWord(word, index * 0.2, index * 0.2 + 0.15)
                    for index, word in enumerate(words)
                ]
            )
        ]
    )


def test_fast_strategy_continues_after_complete_text_with_collapsed_timestamps():
    source = " ".join(f"word{i:03d}" for i in range(30))

    class Model:
        calls = 0

        def align(self, *_args, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                return FakeResult([FakeSegment([
                    FakeWord(word, 0., .2) for word in source.split()
                ])])
            return _result(source)

    model = Model()
    attempts = []
    result, quality, _ = align_chunk_adaptively(
        model, audio_path="audio.wav", source_text=source, language="en",
        profile="fast", audio_duration_seconds=6., attempt_callback=attempts.append,
    )
    assert model.calls == 2
    assert result.segments[0].words[-1].start > 5
    assert quality.confidence == 1
    assert next(a for a in attempts if a["status"] == "succeeded")["timing_issues"]


def test_fast_profile_retries_incomplete_candidate_and_repair_uses_bounded_words():
    source = "The missing words belong inside this complete sentence."

    class Model:
        calls = []

        def align(self, *_args, **_kwargs):
            self.calls.append("align")
            return _result("The sentence")

        def align_words(self, _audio, segments, _language, **_kwargs):
            self.calls.append("align_words")
            assert segments == [{"start": 0.0, "end": 5.0, "text": source}]
            return _result(source)

    model = Model()
    _, quality, _ = align_chunk_adaptively(model, audio_path="audio.wav", source_text=source,
                                           language="en", profile="fast")
    assert quality.confidence < .95
    assert model.calls == ["align", "align"]
    _, quality, strategy = align_chunk_adaptively(
        model, audio_path="window.wav", source_text=source, language="en", profile="repair",
        bounded=True, audio_duration_seconds=5.0,
    )
    assert quality.confidence == 1
    assert strategy == "bounded_word_alignment"
    assert model.calls == ["align", "align", "align_words"]


def test_bounded_robust_repair_preserves_instant_internal_word_as_observed_phrase():
    source = "I asked Rosa about it."

    class Model:
        def align_words(self, *_args, **_kwargs):
            return FakeResult([FakeSegment([
                FakeWord("I", 0., .2), FakeWord("asked", .2, .5),
                FakeWord("Rosa", .5, .5), FakeWord("about", .5, .9),
                FakeWord("it.", .9, 1.2),
            ])])

        def align(self, *_args, **_kwargs):
            raise AssertionError("bounded robust repair must use its known audio span")

    result, quality, strategy = align_chunk_adaptively(
        Model(), audio_path="window.wav", source_text=source, language="en",
        profile="repair_robust", bounded=True, audio_duration_seconds=1.2,
    )
    from supeiyin.alignment.worker import _result_timings
    from supeiyin.subtitles.pipeline import RawTiming, SubtitlePipeline
    timings = _result_timings(result)
    assert quality.confidence == 1
    assert strategy == "bounded_word_alignment"
    assert timings[1] == {"text": "asked Rosa about", "start_ms": 200, "end_ms": 900}
    document = SubtitlePipeline().build(source_text=source, language="en",
                                        timings=[RawTiming(**t) for t in timings],
                                        audio_duration_ms=1200)
    assert document.quality.source_coverage == 1


def test_alignment_does_not_turn_long_instant_runs_or_missing_edges_into_timings():
    from supeiyin.alignment.worker import _result_timings
    result = FakeResult([FakeSegment([
        FakeWord("missing-start", 0., 0.), FakeWord("left", 0., .2),
        *[FakeWord(f"missing{i}", .2, .2) for i in range(5)],
        FakeWord("right", .2, .4), FakeWord("missing-end", .4, .4),
    ])])
    assert [t["text"] for t in _result_timings(result)] == ["left", "right"]


def test_phrase_evidence_survives_model_segment_boundaries():
    from supeiyin.alignment.worker import _result_timings
    result = FakeResult([
        FakeSegment([FakeWord("asked", .2, .5)]),
        FakeSegment([FakeWord("Rosa", .5, .5), FakeWord("about", .5, .9)]),
    ])
    assert _result_timings(result) == [{"text": "asked Rosa about", "start_ms": 200, "end_ms": 900}]


def test_first_pass_leaves_localized_gap_for_service_instead_of_second_full_scan():
    words = [f"word{i:04}" for i in range(1000)]
    source = " ".join(words)
    calls = []

    class Model:
        def align(self, *_args, **options):
            calls.append(options["fast_mode"])
            return _result(" ".join(words[:400] + words[412:]))

    _, quality, _ = align_chunk_adaptively(Model(), audio_path="audio.wav", source_text=source,
                                          language="en", profile="fast")
    assert quality.confidence > .98
    assert 48 < quality.longest_unmatched_run <= 256
    assert calls == [False]


@pytest.mark.parametrize("profile", ["fast", "repair"])
def test_usable_97_percent_candidate_hands_bounded_gaps_to_service(profile):
    words = [f"word{i:04}" for i in range(1000)]
    source = " ".join(words)
    retained = words[:400] + words[424:]
    calls = []

    class Model:
        def align(self, *_args, **_kwargs):
            calls.append("align")
            return _result(" ".join(retained))

        def transcribe(self, *_args, **_kwargs):
            return SimpleNamespace(segments=[SimpleNamespace(start=0., end=10., text=source)])

        def align_words(self, *_args, **_kwargs):
            calls.append("align_words")
            return _result(" ".join(retained))

    _, quality, _ = align_chunk_adaptively(
        Model(), audio_path="audio.wav", source_text=source, language="en", profile=profile,
    )
    assert .95 < quality.confidence < .98
    assert 48 < quality.longest_unmatched_run <= 256
    assert calls == (["align"] if profile == "fast" else ["align_words"])


def test_long_first_pass_uses_acoustic_segments_before_whole_text_streaming():
    words = [f"word{i:04}" for i in range(1000)]
    source = " ".join(words)
    class Model:
        def transcribe(self, *_args, **_kwargs):
            return SimpleNamespace(segments=[SimpleNamespace(start=i*5., end=(i+1)*5., text=w)
                                             for i,w in enumerate(words)])

        def align_words(self, _audio, segments, _language, **_kwargs):
            assert "".join(s["text"] for s in segments) == source
            assert max(s["end"]-s["start"] for s in segments) <= 60
            return FakeResult([FakeSegment([FakeWord(w, i*5.,(i+1)*5.)
                                            for i,w in enumerate(words)])])

        def align(self, *_args, **_kwargs):
            raise AssertionError("long first pass streamed the full document without localization")

    _, quality, strategy = align_chunk_adaptively(Model(), audio_path="long.mp3",
        source_text=source, language="en", profile="fast", audio_duration_seconds=5000.)
    assert quality.confidence == 1
    assert strategy == "coarse_word_alignment"


def test_repair_relocates_with_transcription_but_aligns_original_manuscript():
    source = "Hello, BRAVE world! The door is open."

    class Model:
        def transcribe(self, *_args, **_kwargs):
            return SimpleNamespace(segments=[
                SimpleNamespace(text="Hello brave world", start=0., end=2.),
                SimpleNamespace(text="The door is open", start=2.5, end=5.),
            ])

        def align_words(self, _audio, segments, _language, **_kwargs):
            assert "".join(s["text"] for s in segments) == source
            assert segments[0]["start"] == 0
            assert segments[-1]["end"] == 5
            return _result(source)

        def align(self, *_args, **_kwargs):
            raise AssertionError("good relocated alignment must not rerun the first algorithm")

    _, quality, strategy = align_chunk_adaptively(
        Model(), audio_path="audio.wav", source_text=source, language="en", profile="repair",
    )
    assert quality.confidence == 1
    assert strategy == "coarse_word_alignment"


@pytest.mark.parametrize("count,errors", [(1000, 1), (1200, 1), (12000, 120)])
def test_long_relocation_retains_common_words_and_sparse_asr_errors(count, errors):
    import random

    words = [f"term{i:02d}" for i in range(50)] * (count // 50)
    random.Random(17).shuffle(words)
    spoken = list(words)
    for i in range(0, count, count // errors):
        spoken[i] = "substitution"
    source = " ".join(words)

    class Model:
        def transcribe(self, *_args, **_kwargs):
            return SimpleNamespace(segments=[SimpleNamespace(
                start=i * .2, end=min(i + 30, count) * .2,
                text=" ".join(spoken[i:i+30])) for i in range(0, count, 30)])

        def align_words(self, _audio, segments, _language, **_kwargs):
            assert "".join(s["text"] for s in segments) == source
            assert all(0 < s["end"] - s["start"] <= 60 for s in segments)
            return _result(source)

        def align(self, *_args, **_kwargs):
            raise AssertionError("a nearly exact transcript must retain the relocation strategy")

    _, quality, strategy = align_chunk_adaptively(
        Model(), audio_path="fixture.wav", source_text=source, language="en", profile="repair")
    assert strategy == "coarse_word_alignment"
    assert quality.confidence == 1


def test_coarse_strategy_progress_accounts_for_location_and_word_alignment():
    progress = []

    class Model:
        def transcribe(self, *_args, **options):
            options["progress_callback"](10., 10.)
            return SimpleNamespace(segments=[
                SimpleNamespace(text="Hello world", start=0., end=10.),
            ])

        def align_words(self, *_args, **options):
            options["progress_callback"](0., 10.)
            # stable-ts 2.19.1 forwards tqdm.n. A disabled tqdm does not
            # increment n, even when the segment has actually completed.
            options["progress_callback"](10. if options.get("verbose") is False else 0., 10.)
            return _result("Hello world")

    align_chunk_adaptively(Model(), audio_path="audio.wav", source_text="Hello world",
                           language="en", profile="repair",
                           progress_callback=lambda current, total: progress.append(current/total))
    assert progress == [.5, .5, 1.]


@pytest.mark.parametrize("accelerator_fails", [False, True, "untrusted", "binary_missing"])
def test_coarse_acceleration_preserves_source_and_falls_back(monkeypatch, accelerator_fails):
    import supeiyin.alignment.worker as worker
    source = "Hello, BRAVE world! The door is open."
    calls = []

    def accelerated(*args, **kwargs):
        calls.append("accelerated")
        if accelerator_fails is True:
            raise RuntimeError("optional CUDA library is unavailable")
        if accelerator_fails == "binary_missing":
            raise AttributeError("module 'ctranslate2.models' has no attribute 'Whisper'")
        return SimpleNamespace(segments=[SimpleNamespace(start=0., end=5.,
                               text="unrelated recognition" if accelerator_fails == "untrusted" else
                               "hello brave world the door is open")])

    monkeypatch.setattr(worker, "_accelerated_transcription", accelerated, raising=False)

    class Model:
        _supeiyin_model_name = "base"
        def transcribe(self, *args, **kwargs):
            calls.append("fallback")
            return SimpleNamespace(segments=[SimpleNamespace(start=0., end=5., text=source)])
        def align_words(self, _audio, segments, _language, **kwargs):
            assert "".join(s["text"] for s in segments) == source
            return _result(source)

    attempts = []
    _, quality, _ = align_chunk_adaptively(Model(), audio_path="fixture.wav",
        source_text=source, language="en", profile="repair", attempt_callback=attempts.append)
    assert calls == (["accelerated", "fallback"] if accelerator_fails else ["accelerated"])
    assert quality.confidence == 1
    last = attempts[-1]
    assert last["coarse_backend"] == ("whisper" if accelerator_fails else "faster_whisper")
    if accelerator_fails:
        assert last["coarse_acceleration_fallback"] == {
            "untrusted": "ValueError", "binary_missing": "AttributeError",
        }.get(accelerator_fails, "RuntimeError")


def test_assess_alignment_reports_longest_unmatched_source_run() -> None:
    source = "Alpha " + ("missing " * 18) + " omega"

    quality = assess_alignment(source, ["Alpha", "omega"])

    assert quality.confidence < 0.5
    assert quality.longest_unmatched_run > 64


def test_optional_accelerator_failure_records_stage_without_secret_url(monkeypatch):
    import supeiyin.alignment.worker as worker

    def unavailable(*args, **kwargs):
        kwargs["diagnostics"]["stage"] = "model_download"
        raise FileNotFoundError(2, "https://example.invalid/model?sig=private-secret")

    monkeypatch.setattr(worker, "_accelerated_transcription", unavailable)

    class Model:
        _supeiyin_model_name = "base"
        def transcribe(self, *args, **kwargs):
            return SimpleNamespace(segments=[SimpleNamespace(start=0., end=2., text="Hello world")])

    diagnostics = {}
    worker._relocate_source(Model(), "audio.wav", "Hello world", "en", diagnostics=diagnostics)
    assert diagnostics["coarse_acceleration_failure"] == {
        "stage": "model_download", "error_type": "FileNotFoundError",
        "errno": 2, "winerror": None,
    }
    assert "private-secret" not in str(diagnostics)
    assert diagnostics["coarse_backend"] == "whisper"


def test_adaptive_alignment_retries_and_keeps_higher_quality_strategy() -> None:
    source = "The words in this paragraph must all remain aligned for the final subtitle."

    class FakeModel:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def align(self, _audio, _text, _language, **kwargs):
            self.calls.append(kwargs)
            if kwargs["fast_mode"]:
                return _result("The words final subtitle")
            return _result(source)

    model = FakeModel()

    result, quality, strategy = align_chunk_adaptively(
        model,
        audio_path="audio.mp3",
        source_text=source,
        language="en",
    )

    assert result is not None
    assert quality.confidence == 1.0
    assert strategy == "paragraph_token100_robust"
    assert [call["original_split"] for call in model.calls] == [True, True]
    assert [call["token_step"] for call in model.calls] == [442, 100]
    assert [call["fast_mode"] for call in model.calls] == [True, False]
    assert [call["stream"] for call in model.calls] == [True, True]
    assert [call["nonspeech_skip"] for call in model.calls] == [5.0, 5.0]


def test_good_primary_alignment_does_not_run_expensive_retry() -> None:
    source = "A complete paragraph stays complete."

    class FakeModel:
        def __init__(self) -> None:
            self.calls = 0

        def align(self, _audio, _text, _language, **_kwargs):
            self.calls += 1
            return _result(source)

    model = FakeModel()

    _result_value, quality, strategy = align_chunk_adaptively(
        model,
        audio_path="audio.mp3",
        source_text=source,
        language="en",
    )

    assert model.calls == 1
    assert quality == AlignmentQuality(
        confidence=1.0,
        longest_unmatched_run=0,
        max_anchor_chars=9,
    )
    assert strategy == "paragraph_token442_fast"


def test_adaptive_alignment_preserves_candidate_when_enhancement_fails() -> None:
    source = "The first useful timing remains available despite missing words."
    first = _result("The first useful timing remains available despite")

    class Model:
        def align(self, _audio, _text, _language, **options):
            if options["fast_mode"]:
                return first
            raise RuntimeError("enhancement failed")

    result, quality, strategy = align_chunk_adaptively(
        Model(), audio_path="audio.mp3", source_text=source, language="en"
    )

    assert result is first
    assert 0 < quality.confidence < 0.98
    assert strategy == "paragraph_token442_fast"


def test_adaptive_alignment_does_not_swallow_interruption() -> None:
    class Model:
        def align(self, _audio, _text, _language, **options):
            if options["fast_mode"]:
                return _result("first")
            raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        align_chunk_adaptively(
            Model(), audio_path="audio.mp3", source_text="first missing words", language="en"
        )


def test_japanese_oversized_anchor_retries_with_small_token_windows() -> None:
    source = "空港で夫の裏切りを目撃した私は静かに事実を確認した。" * 7

    class FakeModel:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def align(self, _audio, text, _language, **kwargs):
            self.calls.append(kwargs)
            if kwargs["token_step"] > 25:
                return FakeResult([FakeSegment([FakeWord(text, 0.0, 12.0)])])
            return FakeResult(
                [
                    FakeSegment(
                        [
                            FakeWord(character, index * 0.05, index * 0.05 + 0.04)
                            for index, character in enumerate(text)
                        ]
                    )
                ]
            )

    model = FakeModel()

    _result_value, quality, strategy = align_chunk_adaptively(
        model,
        audio_path="japanese.mp3",
        source_text=source,
        language="ja-JP",
    )

    assert [call["token_step"] for call in model.calls] == [442, 100, 25]
    assert strategy == "cjk_token25_anchor_repair"
    assert quality.confidence == 1.0
    assert quality.max_anchor_chars == 1


def test_adaptive_alignment_forwards_long_audio_progress_callback() -> None:
    source = "A long supplied manuscript reports audio progress while it aligns."
    observed: list[tuple[float, float]] = []

    class FakeModel:
        def align(self, _audio, _text, _language, **kwargs):
            kwargs["progress_callback"](45.0, 90.0)
            return _result(source)

    align_chunk_adaptively(
        FakeModel(),
        audio_path="long.mp3",
        source_text=source,
        language="en",
        progress_callback=lambda current, total: observed.append((current, total)),
    )

    assert observed == [(45.0, 90.0)]


def test_alignment_manifest_checkpoints_completed_chunks_before_later_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio_one = tmp_path / "0001.mp3"
    audio_two = tmp_path / "0002.mp3"
    audio_one.write_bytes(b"audio-one")
    audio_two.write_bytes(b"audio-two")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "sequence": 1,
                    "audio": str(audio_one),
                    "text": "First chunk remains cached.",
                    "duration_ms": 2_000,
                },
                {
                    "sequence": 2,
                    "audio": str(audio_two),
                    "text": "Second chunk succeeds later.",
                    "duration_ms": 2_000,
                },
            ]
        ),
        encoding="utf-8",
    )
    checkpoints = tmp_path / "checkpoints"
    output = tmp_path / "timings.json"

    class FlakyModel:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def align(self, audio, text, _language, **_kwargs):
            self.calls.append(str(audio))
            if str(audio).endswith("0002.mp3"):
                raise RuntimeError("late chunk failed")
            return _result(text)

    first_model = FlakyModel()
    monkeypatch.setitem(
        sys.modules,
        "stable_whisper",
        SimpleNamespace(load_model=lambda _size, **_kwargs: first_model),
    )

    with pytest.raises(RuntimeError, match="late chunk failed"):
        align_manifest(
            manifest,
            output,
            model_size="base",
            language="en-US",
            checkpoint_dir=checkpoints,
        )

    assert (checkpoints / "0001.json").is_file()
    assert not (checkpoints / "0002.json").exists()

    class HealthyModel:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def align(self, audio, text, _language, **_kwargs):
            self.calls.append(str(audio))
            return _result(text)

    second_model = HealthyModel()
    monkeypatch.setitem(
        sys.modules,
        "stable_whisper",
        SimpleNamespace(load_model=lambda _size, **_kwargs: second_model),
    )

    align_manifest(
        manifest,
        output,
        model_size="base",
        language="en-US",
        checkpoint_dir=checkpoints,
    )

    assert second_model.calls == [str(audio_two)]
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert [detail["sequence"] for detail in payload["details"]] == [1, 2]

    third_model = HealthyModel()
    monkeypatch.setitem(
        sys.modules,
        "stable_whisper",
        SimpleNamespace(load_model=lambda _size, **_kwargs: third_model),
    )
    align_manifest(
        manifest,
        output,
        model_size="base",
        language="en-US",
        checkpoint_dir=checkpoints,
        low_confidence_only=True,
        retry_sequences={1},
    )

    assert third_model.calls == [str(audio_one)]


def test_alignment_manifest_applies_absolute_window_offset(tmp_path: Path, monkeypatch) -> None:
    audio = tmp_path / "window.wav"
    audio.write_bytes(b"window")
    manifest = tmp_path / "windows.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "sequence": 3,
                    "window_id": 1,
                    "audio": str(audio),
                    "text": "repair words",
                    "duration_ms": 1_000,
                    "timeline_offset_ms": 42_000,
                    "source_start": 120,
                    "source_end": 132,
                }
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setitem(
        sys.modules,
        "stable_whisper",
        SimpleNamespace(
            load_model=lambda _size, **_kwargs: SimpleNamespace(
                align=lambda _audio, text, _language, **_options: _result(text)
            )
        ),
    )
    output = tmp_path / "timings.json"

    align_manifest(
        manifest,
        output,
        model_size="base",
        language="en-US",
        checkpoint_dir=tmp_path / "checkpoints",
    )

    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["timings"][0]["start_ms"] == 42_000
    assert payload["details"][0]["timeline_offset_ms"] == 42_000
    assert (tmp_path / "checkpoints" / "0003.window-0001.json").is_file()


@pytest.mark.parametrize(
    "damage",
    ["start", "confidence", "source_span", "root", "timing_content", "audio_content", "schema",
     "model_weights"],
)
def test_manifest_recomputes_corrupt_checkpoint(tmp_path, monkeypatch, damage):
    weights = tmp_path / "models" / "base.pt"
    monkeypatch.setenv("SUPEIYIN_ALIGNMENT_MODELS_DIR", str(weights.parent))
    if damage == "model_weights":
        weights.parent.mkdir()
        weights.write_bytes(b"a" * (1024 * 1024 + 1))
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "sequence": 1,
                    "audio": str(audio),
                    "text": "hello world",
                    "duration_ms": 2000,
                }
            ]
        ),
        encoding="utf-8",
    )
    calls = []

    def align(_audio, text, _language, **_kwargs):
        calls.append(text)
        return _result(text)

    monkeypatch.setitem(
        sys.modules,
        "stable_whisper",
        SimpleNamespace(
            load_model=lambda *_args, **_kwargs: SimpleNamespace(align=align),
        ),
    )
    output = tmp_path / "out.json"
    options = dict(model_size="base", language="en", checkpoint_dir=tmp_path / "checkpoints")
    align_manifest(manifest, output, **options)
    checkpoint = tmp_path / "checkpoints" / "0001.json"
    payload = json.loads(checkpoint.read_text(encoding="utf-8"))
    if damage == "start":
        del payload["timings"][0]["start_ms"]
    elif damage == "confidence":
        payload["detail"]["mapping_confidence"] = float("nan")
    elif damage == "source_span":
        payload["detail"]["source_start"] = 100
    elif damage == "timing_content":
        payload["timings"][0]["text"] = "wrong source"
    elif damage == "audio_content":
        import os

        old_stat = audio.stat()
        audio.write_bytes(b"other")
        os.utime(audio, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    elif damage == "schema":
        payload["schema"] = -1
    elif damage == "model_weights":
        import os

        old_stat = weights.stat()
        weights.write_bytes(b"b" * (1024 * 1024 + 1))
        os.utime(weights, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    else:
        payload = []
    checkpoint.write_text(json.dumps(payload), encoding="utf-8")
    align_manifest(manifest, output, **options)
    assert calls == ["hello world", "hello world"]
    assert (
        json.loads(output.read_text(encoding="utf-8"))["details"][0]["checkpoint_reused"] is False
    )


def test_alignment_manifest_normalizes_german_locale_for_local_recognition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio = tmp_path / "german.wav"
    audio.write_bytes(b"german-audio")
    source = "Frau Dr. Weber prüft die Überweisung."
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "sequence": 1,
                    "audio": str(audio),
                    "text": source,
                    "duration_ms": 4_000,
                }
            ]
        ),
        encoding="utf-8",
    )
    observed_languages: list[str] = []

    class GermanModel:
        def align(self, _audio, text, language, **_kwargs):
            observed_languages.append(language)
            return _result(text)

    monkeypatch.setitem(
        sys.modules,
        "stable_whisper",
        SimpleNamespace(load_model=lambda _size, **_kwargs: GermanModel()),
    )

    align_manifest(
        manifest,
        tmp_path / "timings.json",
        model_size="base",
        language="de-DE",
        checkpoint_dir=tmp_path / "checkpoints",
    )

    assert observed_languages == ["de"]


def test_manifest_reuses_model_across_task_windows(tmp_path, monkeypatch):
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")
    manifest = tmp_path / "manifest.json"
    output = tmp_path / "output.json"
    loads = []

    def load(*args, **kwargs):
        loads.append(args)
        return SimpleNamespace(align=lambda _a, text, _l, **_kw: _result(text))

    monkeypatch.setitem(sys.modules, "stable_whisper", SimpleNamespace(load_model=load))
    cache = {}
    for text in ["First window words.", "Second window words."]:
        manifest.write_text(json.dumps([{"audio": str(audio), "text": text,
                                         "duration_ms": 2000}]), encoding="utf-8")
        align_manifest(manifest, output, model_size="base", language="en", model_cache=cache)
        assert json.loads(output.read_text(encoding="utf-8"))["timings"]
    assert len(loads) == 1
    runtime = json.loads(output.read_text(encoding="utf-8"))["runtime"]
    assert runtime["model_reused"] is True
    assert runtime["model_load_seconds"] == 0


def test_manifest_recovers_complete_checkpoints_without_loading_model(tmp_path, monkeypatch):
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"existing audio")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps([{"audio": str(audio), "text": "Complete cached words.", "duration_ms": 1000}]),
        encoding="utf-8",
    )
    model = SimpleNamespace(align=lambda _a, text, _l, **_kw: _result(text))
    monkeypatch.setitem(
        sys.modules, "stable_whisper", SimpleNamespace(load_model=lambda *_a, **_kw: model)
    )
    output = tmp_path / "timings.json"
    checkpoints = tmp_path / "checkpoints"
    align_manifest(manifest, output, model_size="base", language="en", checkpoint_dir=checkpoints)
    previous = json.loads(output.read_text(encoding="utf-8"))["timings"]
    output.unlink()

    def unavailable(*_args, **_kwargs):
        raise AssertionError("reusing checkpoints must not require model loading")

    monkeypatch.setitem(sys.modules, "stable_whisper", SimpleNamespace(load_model=unavailable))
    align_manifest(manifest, output, model_size="base", language="en", checkpoint_dir=checkpoints)
    recovered = json.loads(output.read_text(encoding="utf-8"))
    assert recovered["timings"] == previous
    assert recovered["details"][0]["checkpoint_reused"] is True
    assert recovered["runtime"]["inference_executed"] is False


@pytest.mark.parametrize("corrupt_managed", [False, True])
def test_manifest_uses_existing_home_model_when_managed_cache_is_empty(
    tmp_path, monkeypatch, corrupt_managed
):
    import hashlib

    from supeiyin.alignment.worker import MODEL_WEIGHT_SHA256

    monkeypatch.setitem(
        MODEL_WEIGHT_SHA256, "base", hashlib.sha256(b"a" * (1024 * 1024 + 1)).hexdigest()
    )
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps([{"audio": str(audio), "text": "Hello world", "duration_ms": 2000}]),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    cache = home / ".cache" / "whisper"
    cache.mkdir(parents=True)
    (cache / "base.pt").write_bytes(b"a" * (1024 * 1024 + 1))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("SUPEIYIN_ALIGNMENT_MODELS_DIR", str(tmp_path / "managed-models"))
    if corrupt_managed:
        (tmp_path / "managed-models").mkdir()
        (tmp_path / "managed-models" / "base.pt").write_bytes(b"bad" * 400_000)
    roots = []

    def load(_name, **options):
        roots.append(options.get("download_root"))
        return SimpleNamespace(align=lambda *_args, **_kwargs: _result("Hello world"))

    monkeypatch.setitem(sys.modules, "stable_whisper", SimpleNamespace(load_model=load))
    align_manifest(manifest, tmp_path / "out.json", model_size="base", language="en")
    assert roots == [str(cache)]
    assert (tmp_path / "managed-models").exists() is corrupt_managed


def test_manifest_records_enhancement_failure_and_uses_prepared_model_directory(
    tmp_path, monkeypatch
):
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "audio": str(audio),
                    "text": "First useful words with missing tail",
                    "duration_ms": 3000,
                }
            ]
        ),
        encoding="utf-8",
    )
    loaded = []

    class Model:
        def align(self, _audio, _text, _language, **options):
            if options["fast_mode"]:
                result = _result("First useful words")
                result.segments[0].words.extend([
                    FakeWord(" ", 0.6, 0.7),
                    FakeWord("missing", 0.8, 0.8),
                    FakeWord("tail", 0.9, 0.8),
                ])
                return result
            raise RuntimeError("failed second pass")

    def loader(_model, **options):
        loaded.append(options)
        return Model()

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "base.pt").write_bytes(b"a" * (1024 * 1024 + 1))
    monkeypatch.setenv("SUPEIYIN_ALIGNMENT_MODELS_DIR", str(models_dir))
    monkeypatch.setitem(sys.modules, "stable_whisper", SimpleNamespace(load_model=loader))
    output = tmp_path / "timings.json"
    align_manifest(manifest, output, model_size="base", language="en")
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert loaded[0]["download_root"] == str(models_dir)
    attempts = payload["details"][0]["attempts"]
    assert [entry["status"] for entry in attempts] == ["succeeded", "failed"]
    assert attempts[1]["error_type"] == "RuntimeError"
    assert attempts[0]["word_count"] == 3
    assert attempts[0]["raw_word_count"] == 6
    assert attempts[0]["filtered_word_count"] == 3
    assert attempts[0]["word_filter_reasons"] == {
        "empty_text": 1, "non_positive_duration": 2,
    }
    assert attempts[0]["valid_timing_span_seconds"] == 0.55
    assert attempts[0]["valid_timing_duration_seconds"] == 0.45
    assert payload["details"][0]["strategy"] == "paragraph_token442_fast"
    assert payload["runtime"]["inference_executed"] is True


def test_pinned_weight_revisions_and_aliases_match_bundled_whisper():
    import ast
    import zipfile

    from supeiyin.alignment.worker import MODEL_WEIGHT_SHA256, model_weight_filename

    wheel = Path(__file__).parents[2] / "runtime-wheels/openai_whisper-20250625-py3-none-any.whl"
    with zipfile.ZipFile(wheel) as archive:
        tree = ast.parse(archive.read("whisper/__init__.py"))
    models = next(
        ast.literal_eval(node.value) for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "_MODELS" for target in node.targets)
    )
    expected_revisions = {name: url.split("/")[-2] for name, url in models.items()}
    assert expected_revisions == MODEL_WEIGHT_SHA256
    for name, url in models.items():
        assert model_weight_filename(name) == url.rsplit("/", 1)[-1]

def test_robust_repair_skips_previous_coarse_candidate():
    source = "Every original word is preserved in this repair."
    calls = []

    class Model:
        def transcribe(self, *args, **kwargs):
            raise AssertionError("robust fallback must not repeat coarse transcription")

        def align(self, audio, text, language, **options):
            calls.append(options)
            assert options["original_split"] is False
            assert options["fast_mode"] is False
            return _result(text)

    _, quality, strategy = align_chunk_adaptively(
        Model(), audio_path="audio.wav", source_text=source, language="en",
        profile="repair_robust",
    )
    assert quality.confidence == 1
    assert strategy == "resegmented_full_context"
    assert len(calls) == 1
