from __future__ import annotations

import json

from supeiyin.subtitles.pipeline import RawTiming
from supeiyin.subtitles.timing_broker import TimingBroker, TimingCandidateOption
from supeiyin.subtitles.timing_trust import evaluate_timing_trust


def _trusted_option(provider: str, *, priority: int) -> TimingCandidateOption:
    text = "Arthur blinked and Clive looked away."
    timings = tuple(
        RawTiming(word, index * 1_000, (index + 1) * 1_000)
        for index, word in enumerate(text.split())
    )
    report = evaluate_timing_trust(
        provider=provider,
        source_text=text,
        timings=list(timings),
        audio_duration_ms=8_000,
    )
    assert report.trusted
    return TimingCandidateOption(
        provider=provider,
        timings=timings,
        trust=report,
        priority=priority,
    )


def test_broker_selects_highest_priority_trusted_candidate() -> None:
    lower = _trusted_option("local_forced_alignment", priority=10)
    higher = _trusted_option("azure_word_boundary", priority=100)

    decision = TimingBroker().select([lower, higher])

    assert decision.selected is higher
    assert decision.rejected == ()
    assert decision.fallback_reason == ""


def test_broker_rejects_untrusted_candidate_with_reasons() -> None:
    text = " ".join(f"word{index}" for index in range(240))
    timings = [RawTiming(text, 0, 120_000)]
    report = evaluate_timing_trust(
        provider="azure_word_boundary",
        source_text=text,
        timings=timings,
        audio_duration_ms=120_000,
    )
    assert not report.trusted
    assert report.oversized_anchor_examples == (
        {
            "anchor_index": 1,
            "canonical_chars": report.max_anchor_chars,
            "start_ms": 0,
            "end_ms": 120_000,
            "duration_ms": 120_000,
            "text_preview": text[:160],
        },
    )

    decision = TimingBroker().select(
        [
            TimingCandidateOption(
                provider="azure_word_boundary",
                timings=tuple(timings),
                trust=report,
                priority=100,
            )
        ]
    )

    assert decision.selected is None
    assert decision.rejected[0].provider == "azure_word_boundary"
    assert "azure_word_boundary:" in decision.fallback_reason
    assert "one timing anchor contains" in decision.fallback_reason


def test_broker_blocks_otherwise_trusted_candidate_with_external_gate_reason() -> None:
    candidate = _trusted_option("azure_word_boundary", priority=100)
    blocked = TimingCandidateOption(
        provider=candidate.provider,
        timings=candidate.timings,
        trust=candidate.trust,
        priority=candidate.priority,
        blocking_reasons=("timing span is not plausible",),
    )

    decision = TimingBroker().select([blocked])

    assert decision.selected is None
    assert decision.rejected[0].reasons == ("timing span is not plausible",)
    assert "timing span is not plausible" in decision.fallback_reason


def test_broker_checkpoint_rejects_identical_provider_retry() -> None:
    candidate = _trusted_option("local_forced_alignment", priority=10)
    broker = TimingBroker()

    first = broker.offer(candidate)
    second = broker.offer(candidate)

    assert first.selected is candidate
    assert second.selected is None
    assert "already evaluated" in second.fallback_reason
    assert len(broker.attempts) == 2
    assert broker.attempts[0].accepted is True
    assert broker.attempts[1].accepted is False


def test_broker_persists_attempt_checkpoint(tmp_path) -> None:
    checkpoint = tmp_path / "timing-provider-attempts.json"
    broker = TimingBroker(checkpoint_path=checkpoint)

    broker.offer(_trusted_option("azure_word_boundary", priority=100))

    payload = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 2
    assert payload["attempts"][0]["provider"] == "azure_word_boundary"
    assert payload["attempts"][0]["accepted"] is True


def test_broker_preserves_prior_run_attempts_when_reset(tmp_path) -> None:
    checkpoint = tmp_path / "timing-provider-attempts.json"
    TimingBroker(checkpoint_path=checkpoint).offer(
        _trusted_option("azure_word_boundary", priority=100)
    )

    next_run = TimingBroker(checkpoint_path=checkpoint)
    next_run.reset()
    next_run.offer(_trusted_option("local_forced_alignment", priority=10))

    payload = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert [item["provider"] for item in payload["attempts"]] == [
        "azure_word_boundary",
        "local_forced_alignment",
    ]
    assert payload["history_count"] == 1
