from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path

from supeiyin.media.atomic import atomic_replace
from supeiyin.subtitles.pipeline import RawTiming
from supeiyin.subtitles.timing_trust import TimingTrustReport


@dataclass(frozen=True, slots=True)
class TimingCandidateOption:
    provider: str
    timings: tuple[RawTiming, ...]
    trust: TimingTrustReport
    priority: int = 0
    blocking_reasons: tuple[str, ...] = ()
    scope: str = "job"
    fingerprint: str = ""


@dataclass(frozen=True, slots=True)
class TimingCandidateRejection:
    provider: str
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TimingBrokerDecision:
    selected: TimingCandidateOption | None
    rejected: tuple[TimingCandidateRejection, ...]
    fallback_reason: str


@dataclass(frozen=True, slots=True)
class TimingProviderAttempt:
    """In-memory checkpoint for one timing provider attempt."""

    provider: str
    scope: str
    fingerprint: str
    accepted: bool
    reasons: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "scope": self.scope,
            "fingerprint": self.fingerprint,
            "accepted": self.accepted,
            "reasons": list(self.reasons),
        }


class TimingBroker:
    """Select a timing source with explicit, reusable rejection reasons."""

    def __init__(self, checkpoint_path: Path | str | None = None) -> None:
        self._attempted: set[tuple[str, str, str]] = set()
        self._attempts: list[TimingProviderAttempt] = []
        self._checkpoint_path = Path(checkpoint_path) if checkpoint_path else None
        self._history: list[TimingProviderAttempt] = self._load_history()

    def reset(self, checkpoint_path: Path | str | None = None) -> None:
        if checkpoint_path is not None:
            self._checkpoint_path = Path(checkpoint_path)
            self._history = self._load_history()
        self._attempted.clear()
        self._attempts.clear()
        self._persist()

    @property
    def attempts(self) -> tuple[TimingProviderAttempt, ...]:
        return tuple(self._attempts)

    @staticmethod
    def fingerprint(timings: tuple[RawTiming, ...]) -> str:
        payload = [
            {
                "text": timing.text,
                "start_ms": int(timing.start_ms),
                "end_ms": int(timing.end_ms),
            }
            for timing in timings
        ]
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]

    def offer(self, candidate: TimingCandidateOption) -> TimingBrokerDecision:
        """Evaluate and checkpoint one provider candidate.

        A same-provider/scope/timing result is never silently retried in the
        same subtitle run. A new timing fingerprint remains eligible, which
        preserves recovery after a genuinely different alignment attempt.
        """

        fingerprint = candidate.fingerprint or self.fingerprint(candidate.timings)
        key = (candidate.provider, candidate.scope, fingerprint)
        if key in self._attempted:
            reasons = (
                "same provider/scope/timing fingerprint was already evaluated",
            )
            decision = TimingBrokerDecision(
                selected=None,
                rejected=(TimingCandidateRejection(candidate.provider, reasons),),
                fallback_reason=f"{candidate.provider}: {reasons[0]}",
            )
            self._attempts.append(
                TimingProviderAttempt(
                    provider=candidate.provider,
                    scope=candidate.scope,
                    fingerprint=fingerprint,
                    accepted=False,
                    reasons=reasons,
                )
            )
            self._persist()
            return decision

        self._attempted.add(key)
        decision = self.select([candidate])
        reasons = tuple(
            reason
            for rejection in decision.rejected
            for reason in rejection.reasons
        )
        self._attempts.append(
            TimingProviderAttempt(
                provider=candidate.provider,
                scope=candidate.scope,
                fingerprint=fingerprint,
                accepted=decision.selected is not None,
                reasons=reasons,
            )
        )
        self._persist()
        return decision

    def _persist(self) -> None:
        """Persist the provider trail without making it part of user output."""

        if self._checkpoint_path is None:
            return
        path = self._checkpoint_path
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(path.suffix + ".part")
        payload = {
            "schema_version": 2,
            "updated_at": time.time(),
            "history_count": len(self._history),
            "attempts": [
                attempt.as_dict() for attempt in (*self._history, *self._attempts)
            ],
        }
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        atomic_replace(temporary, path)

    def _load_history(self) -> list[TimingProviderAttempt]:
        path = self._checkpoint_path
        if path is None or not path.is_file():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        raw_attempts = payload.get("attempts") if isinstance(payload, dict) else None
        if not isinstance(raw_attempts, list):
            return []
        history: list[TimingProviderAttempt] = []
        for raw in raw_attempts:
            if not isinstance(raw, dict):
                continue
            provider = str(raw.get("provider") or "")
            scope = str(raw.get("scope") or "job")
            fingerprint = str(raw.get("fingerprint") or "")
            if not provider or not fingerprint:
                continue
            reasons = raw.get("reasons")
            history.append(
                TimingProviderAttempt(
                    provider=provider,
                    scope=scope,
                    fingerprint=fingerprint,
                    accepted=bool(raw.get("accepted")),
                    reasons=tuple(
                        str(reason)
                        for reason in reasons
                        if isinstance(reason, str)
                    )
                    if isinstance(reasons, list)
                    else (),
                )
            )
        return history[-500:]

    def select(
        self,
        candidates: list[TimingCandidateOption],
    ) -> TimingBrokerDecision:
        rejected: list[TimingCandidateRejection] = []
        usable: list[TimingCandidateOption] = []
        for candidate in candidates:
            reasons = tuple(
                dict.fromkeys(
                    [
                        *candidate.trust.reasons,
                        *candidate.blocking_reasons,
                    ]
                )
            )
            if candidate.trust.trusted and not candidate.blocking_reasons:
                usable.append(candidate)
                continue
            rejected.append(
                TimingCandidateRejection(
                    provider=candidate.provider,
                    reasons=reasons or ("timing source is not trusted",),
                )
            )

        if usable:
            selected = max(
                usable,
                key=lambda candidate: (
                    candidate.priority,
                    candidate.trust.anchor_count,
                    -len(candidate.trust.warnings),
                ),
            )
            return TimingBrokerDecision(
                selected=selected,
                rejected=tuple(rejected),
                fallback_reason="",
            )

        fallback_reason = "; ".join(
            f"{item.provider}: {'; '.join(item.reasons)}" for item in rejected
        )
        return TimingBrokerDecision(
            selected=None,
            rejected=tuple(rejected),
            fallback_reason=fallback_reason,
        )
