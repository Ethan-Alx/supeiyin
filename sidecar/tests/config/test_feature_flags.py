from __future__ import annotations

import json
from pathlib import Path

import pytest

from supeiyin.config.feature_flags import FeatureFlagRegistry


def test_feature_flags_write_an_empty_registry_after_v3_paths_are_retired(
    tmp_path: Path,
) -> None:
    path = tmp_path / "feature-flags.json"
    registry = FeatureFlagRegistry(path)

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["flags"] == {}
    assert registry.public_snapshot()["flags"] == {}


def test_retired_feature_flags_are_ignored_during_migration(
    tmp_path: Path,
) -> None:
    path = tmp_path / "feature-flags.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "flags": {
                    "language_service_v2": {"mode": "canary", "rollout_percent": 0}
                },
            }
        ),
        encoding="utf-8",
    )
    registry = FeatureFlagRegistry(path)

    snapshot = registry.snapshot("job-1", account_id="account-1")
    assert snapshot["schema_version"] == 1
    assert snapshot["flags"] == {}
    with pytest.raises(KeyError, match="unknown feature flag"):
        registry.assignment("language_service_v2", "job-1")


def test_feature_flags_ignore_unknown_or_invalid_local_values(tmp_path: Path) -> None:
    path = tmp_path / "feature-flags.json"
    path.write_text(
        json.dumps(
            {
                "flags": {
                    "unknown": {"mode": "default_on"},
                    "source_document_v2": {"mode": "not-a-mode", "rollout_percent": 500},
                }
            }
        ),
        encoding="utf-8",
    )
    registry = FeatureFlagRegistry(path)

    assert registry.public_snapshot()["flags"] == {}
