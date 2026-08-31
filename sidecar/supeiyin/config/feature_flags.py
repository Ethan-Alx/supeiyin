from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

from supeiyin.media.atomic import atomic_replace

FEATURE_FLAG_NAMES: tuple[str, ...] = ()
# All 2.9 feature flags were either passive diagnostics or guarded paths that
# are now the single 3.0 implementation. Persisted keys are ignored during
# migration. A new flag may be added only with real old/new/shadow consumers
# and a contract test that observes each mode's production behavior.

_DEFAULT_MODE = "default_on"
_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class FeatureAssignment:
    name: str
    mode: str
    enabled: bool
    shadow: bool
    rollout_percent: int
    source: str

    def as_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "enabled": self.enabled,
            "shadow": self.shadow,
            "rollout_percent": self.rollout_percent,
            "source": self.source,
        }


class FeatureFlagRegistry:
    """Versioned, deterministic feature flags with development-only overrides.

    The local JSON file is the user-facing source of truth. Environment overrides
    are intentionally limited to a single JSON object for test/development use;
    normal task runs never need to know about individual environment variables.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self._flags = self._load()
        self._env_overrides = self._load_env_overrides()
        if self.path is not None and not self.path.exists():
            self._write_defaults()

    def _load(self) -> dict[str, dict[str, object]]:
        if self.path is None or not self.path.is_file():
            return self._defaults()
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return self._defaults()
        values = payload.get("flags") if isinstance(payload, dict) else None
        if not isinstance(values, dict):
            return self._defaults()
        result = self._defaults()
        for name, value in values.items():
            if name not in result or not isinstance(value, dict):
                continue
            result[name] = self._normalize(value, result[name])
        return result

    @staticmethod
    def _defaults() -> dict[str, dict[str, object]]:
        return {
            name: {"mode": _DEFAULT_MODE, "rollout_percent": 100}
            for name in FEATURE_FLAG_NAMES
        }

    @staticmethod
    def _normalize(
        value: dict[str, object], fallback: dict[str, object]
    ) -> dict[str, object]:
        mode = str(value.get("mode", fallback.get("mode", _DEFAULT_MODE)))
        allowed_modes = {"disabled", "observe", "compare", "canary", "default_on", "retire"}
        if mode not in allowed_modes:
            mode = str(fallback.get("mode", _DEFAULT_MODE))
        try:
            rollout = int(value.get("rollout_percent", fallback.get("rollout_percent", 100)))
        except (TypeError, ValueError):
            rollout = int(fallback.get("rollout_percent", 100))
        return {"mode": mode, "rollout_percent": max(0, min(100, rollout))}

    @staticmethod
    def _load_env_overrides() -> dict[str, dict[str, object]]:
        raw = os.getenv("SUPEIYIN_FEATURE_FLAGS_JSON", "").strip()
        if not raw:
            return {}
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        values = payload.get("flags") if isinstance(payload, dict) else None
        if not isinstance(values, dict):
            return {}
        defaults = FeatureFlagRegistry._defaults()
        return {
            name: FeatureFlagRegistry._normalize(value, defaults[name])
            for name, value in values.items()
            if name in defaults and isinstance(value, dict)
        }

    def _write_defaults(self) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(self.path.suffix + ".part")
            temporary.write_text(
                json.dumps(
                    {"schema_version": _SCHEMA_VERSION, "flags": self._flags},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            atomic_replace(temporary, self.path)
        except OSError:
            # A read-only profile must not prevent audio synthesis from starting.
            return

    def assignment(self, name: str, subject: str) -> FeatureAssignment:
        if name not in FEATURE_FLAG_NAMES:
            raise KeyError(f"unknown feature flag: {name}")
        source = "local"
        value = self._flags[name]
        if name in self._env_overrides:
            value = self._env_overrides[name]
            source = "environment"
        mode = str(value.get("mode", _DEFAULT_MODE))
        rollout = int(value.get("rollout_percent", 100))
        digest = hashlib.sha256(f"{name}:{subject}".encode()).digest()
        bucket = int.from_bytes(digest[:4], "big") % 100
        enabled = mode in {"canary", "default_on", "retire"} and bucket < rollout
        shadow = mode in {"observe", "compare"} or (mode == "canary" and not enabled)
        return FeatureAssignment(name, mode, enabled, shadow, rollout, source)

    def enabled(self, name: str, subject: str) -> bool:
        return self.assignment(name, subject).enabled

    def snapshot(self, subject: str, *, account_id: str | None = None) -> dict[str, object]:
        subject_key = f"{account_id or '-'}:{subject}"
        return {
            "schema_version": _SCHEMA_VERSION,
            "subject_hash": hashlib.sha256(subject_key.encode("utf-8")).hexdigest()[:16],
            "flags": {
                name: self.assignment(name, subject_key).as_dict()
                for name in FEATURE_FLAG_NAMES
            },
        }

    def public_snapshot(self) -> dict[str, object]:
        return {
            "schema_version": _SCHEMA_VERSION,
            "path_configured": self.path is not None,
            "flags": {
                name: {
                    "mode": str(value.get("mode", _DEFAULT_MODE)),
                    "rollout_percent": int(value.get("rollout_percent", 100)),
                }
                for name, value in self._flags.items()
            },
        }


def feature_flags_path(data_dir: Path) -> Path:
    return Path(data_dir) / "feature-flags.json"
