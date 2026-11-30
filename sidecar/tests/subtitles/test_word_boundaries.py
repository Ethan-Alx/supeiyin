import pytest

from supeiyin.subtitles.pipeline import RawTiming
from supeiyin.subtitles.word_boundaries import imported_timing_repair_windows


def test_collapsed_phrase_below_legacy_character_limit_requires_local_audio_repair():
    phrase = "thinking about a woman who saw a room full of predators and still made sure one of them ate I wanted another morning His"
    source = "I kept " + phrase + " honesty made her pause."
    timings = [RawTiming("I", 0, 200), RawTiming("kept", 200, 900),
               RawTiming(phrase, 900, 2678), RawTiming("honesty", 2678, 3200),
               RawTiming("made", 3200, 3500), RawTiming("her", 3500, 3900),
               RawTiming("pause", 3900, 4500)]
    windows = imported_timing_repair_windows(source, "en", timings, 4500)
    assert windows
    assert windows[0]["source_start"] <= source.index(phrase)
    assert windows[0]["source_end"] >= source.index(phrase) + len(phrase)


def test_instant_phrase_retains_original_zero_event_evidence():
    from supeiyin.subtitles.word_boundaries import group_instant_words
    evidence = []
    grouped = group_instant_words([RawTiming("before",0,500),
        RawTiming("missing",500,500), RawTiming("words",500,500),
        RawTiming("after",1500,2000)], anomalies=evidence)
    assert len(grouped)==1
    assert evidence == [{"start_ms":0,"end_ms":2000,"zero_word_count":2,
                         "zero_canonical_characters":12,"canonical_characters":23}]


def test_pipeline_rejects_collapsed_shared_anchor_before_creating_flash_cues():
    from supeiyin.subtitles.pipeline import SubtitlePipeline, TimingMappingError

    phrase = "thinking about a woman who saw a room full of predators and still made sure one of them ate I wanted another morning His"
    source = "I kept " + phrase + " honesty made her pause."
    timings = [RawTiming("I", 0, 200), RawTiming("kept", 200, 900),
               RawTiming(phrase, 900, 2678), RawTiming("honesty", 2678, 3200),
               RawTiming("made", 3200, 3500), RawTiming("her", 3500, 3900),
               RawTiming("pause", 3900, 4500)]
    with pytest.raises(TimingMappingError) as caught:
        SubtitlePipeline().build(source_text=source, language="en", timings=timings,
                                 audio_duration_ms=4500)
    assert caught.value.diagnostics["failure_kind"] == "collapsed_timing_anchor"
    assert caught.value.diagnostics["repair_windows"]


@pytest.mark.parametrize("position", [0, 20, 89])
def test_anomalous_windows_keep_paired_text_and_audio_at_document_edges(position):
    words = [f"word{i:02}" for i in range(100)]
    source = " ".join(words) + "."
    timings = [RawTiming(w, i * 700, (i + 1) * 700) for i, w in enumerate(words)]
    timings[position:position + 11] = [RawTiming(
        " ".join(words[position:position + 11]), (position + 11) * 700 - 100,
        (position + 11) * 700,
    )]
    windows = imported_timing_repair_windows(source, "en", timings, 70_000)
    assert len(windows) == 1
    window = windows[0]
    assert window["source_start"] <= source.index(words[position])
    assert window["source_end"] >= source.index(words[position + 10]) + 6
    assert 0 <= window["audio_start_ms"] < window["audio_end_ms"] <= 70_000
    assert not imported_timing_repair_windows("wrong manuscript", "en", timings, 70_000)


def test_window_includes_whole_neighbor_when_provider_boundaries_overlap():
    words = [f"word{i:02}" for i in range(100)]
    source = " ".join(words)
    timings = [RawTiming(w, i * 700, (i + 1) * 700) for i, w in enumerate(words)]
    timings[17] = RawTiming(words[17], 17 * 700, 18 * 700 + 10)
    timings[20:31] = [RawTiming(" ".join(words[20:31]), 21600, 21700)]
    window = imported_timing_repair_windows(source, "en", timings, 70_000)[0]
    assert window["source_start"] == source.index(words[17])
    assert window["audio_start_ms"] == 17 * 700


def test_original_zero_event_evidence_detects_short_word_collapse():
    phrase = "we go on as we do it so we go"
    timings = [RawTiming(phrase, 0, 800), RawTiming("again", 800, 1500)]
    source = phrase + " again."
    assert not imported_timing_repair_windows(source, "en", timings, 1500)
    evidence = [{"start_ms":0, "end_ms":800, "zero_word_count":8,
                 "zero_canonical_characters":16, "canonical_characters":20}]
    assert imported_timing_repair_windows(source, "en", timings, 1500,
                                         zero_duration_word_runs=evidence)
    evidence[0]["end_ms"] = 900
    assert not imported_timing_repair_windows(source, "en", timings, 1500,
                                             zero_duration_word_runs=evidence)
