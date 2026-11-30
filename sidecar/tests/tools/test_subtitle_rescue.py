from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from supeiyin.subtitles.pipeline import SubtitleCue


def load_tool():
    path = Path(__file__).resolve().parents[3] / "tools/subtitle_rescue.py"
    spec = importlib.util.spec_from_file_location("subtitle_rescue", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_emergency_window_preserves_source_and_outside_timing():
    tool = load_tool()
    cues = [
        SubtitleCue(1, "Before.", 0, 7, 0, 1000),
        SubtitleCue(2, "Left context. ", 7, 21, 1000, 4000),
        SubtitleCue(3, "Missing source text. ", 21, 42, 4000, 4002),
        SubtitleCue(4, "Right context.", 42, 56, 4002, 6500),
        SubtitleCue(5, "After.", 56, 62, 7000, 8000),
    ]
    repaired, windows = tool.spread_flash_windows(cues)
    assert repaired[0] == cues[0] and repaired[-1] == cues[-1]
    assert [(c.text, c.source_start, c.source_end) for c in repaired] == [
        (c.text, c.source_start, c.source_end) for c in cues
    ]
    assert all(c.end_ms - c.start_ms >= 500 for c in repaired)
    assert all(a.end_ms <= b.start_ms for a, b in zip(repaired, repaired[1:], strict=False))
    assert windows and "audio review" in windows[0]["reason"]
    assert tool.spread_flash_windows(repaired) == (repaired, [])
    assert cues[2].end_ms == 4002


def test_emergency_window_does_not_invent_extra_audio_duration():
    tool = load_tool()
    cues = [SubtitleCue(1, "Insufficient time.", 0, 18, 0, 2)]
    with pytest.raises(ValueError, match="Cannot estimate"):
        tool.spread_flash_windows(cues)


def test_alternative_alignment_keeps_zero_duration_evidence(tmp_path, monkeypatch):
    tool = load_tool()
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"fixture")
    monkeypatch.setattr(
        tool.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(stderr="Duration: 00:00:05.00, start: 0.000000"),
    )

    class Model:
        def align(self, *args, **kwargs):
            assert kwargs["original_split"] is False
            assert kwargs["suppress_silence"] is False
            assert kwargs["nonspeech_skip"] is None
            return SimpleNamespace(
                segments=[
                    SimpleNamespace(
                        words=[
                            SimpleNamespace(word="Good", start=0.1, end=0.5),
                            SimpleNamespace(word="missing", start=0.5, end=0.5),
                        ]
                    )
                ]
            )

    timings, duration = tool.realign(
        {"alignment_text": "Good missing", "language": "en-US"},
        [{"audio": str(audio)}],
        tmp_path,
        tmp_path,
        Model(),
    )
    assert duration == 5000
    assert len(timings) == 1
    evidence = json.loads((tmp_path / "new-alignment.json").read_text(encoding="utf-8"))
    assert evidence["zero_duration_words"] == 1
    assert len(evidence["raw_words"]) == 2
