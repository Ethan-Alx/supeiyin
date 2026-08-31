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


def test_assess_alignment_reports_longest_unmatched_source_run() -> None:
    source = "Alpha " + ("missing " * 18) + " omega"

    quality = assess_alignment(source, ["Alpha", "omega"])

    assert quality.confidence < 0.5
    assert quality.longest_unmatched_run > 64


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
