import json
from datetime import UTC, datetime, timedelta

from supeiyin.domain.batch_capability_cache import BatchCapabilityCache


def test_cache_marks_voice_region_unsupported(tmp_path):
    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")

    cache.mark_unsupported(
        "southeastasia",
        "en-US-Harper:MAI-Voice-2",
        "audio-24khz-160kbitrate-mono-mp3",
        "HTTP 404",
    )

    entry = cache.lookup(
        "southeastasia",
        "en-US-Harper:MAI-Voice-2",
        "audio-24khz-160kbitrate-mono-mp3",
    )
    assert entry is not None
    assert entry.state == "unsupported"
    assert "HTTP 404" in entry.reason


def test_cache_marks_voice_region_supported_after_real_batch_success(tmp_path):
    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")

    cache.mark_supported(
        "southeastasia",
        "en-US-Harper:MAI-Voice-2",
        "audio-24khz-160kbitrate-mono-mp3",
        "Batch succeeded with complete word boundary files",
    )

    entry = cache.lookup(
        "southeastasia",
        "en-US-Harper:MAI-Voice-2",
        "audio-24khz-160kbitrate-mono-mp3",
    )
    assert entry is not None
    assert entry.state == "live_supported"
    assert "word boundary" in entry.reason
    assert entry.source == "job_success"
    assert entry.checked_at
    assert entry.expires_at


def test_cache_can_be_cleared(tmp_path):
    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")
    cache.mark_unsupported("eastus", "voice", "format", "reason")

    cache.clear()

    assert cache.lookup("eastus", "voice", "format") is None


def test_cache_is_scoped_by_account_credential(tmp_path):
    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")

    cache.mark_auth_failed(
        "southeastasia",
        "en-US-JennyMultilingualNeural",
        "audio-24khz-160kbitrate-mono-mp3",
        "HTTP 403",
        account_scope="credential-a",
    )

    assert (
        cache.lookup(
            "southeastasia",
            "en-US-JennyMultilingualNeural",
            "audio-24khz-160kbitrate-mono-mp3",
            account_scope="credential-b",
        )
        is None
    )
    entry = cache.lookup(
        "southeastasia",
        "en-US-JennyMultilingualNeural",
        "audio-24khz-160kbitrate-mono-mp3",
        account_scope="credential-a",
    )
    assert entry is not None
    assert entry.state == "auth_failed"


def test_auth_failure_cache_expires(tmp_path):
    path = tmp_path / "batch-capabilities.json"
    cache = BatchCapabilityCache(path, ttl_seconds_by_state={"auth_failed": 60})
    cache.mark_auth_failed(
        "southeastasia",
        "en-US-JennyMultilingualNeural",
        "audio-24khz-160kbitrate-mono-mp3",
        "HTTP 403",
        account_scope="credential-a",
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    key = next(iter(data))
    data[key]["updated_at"] = (datetime.now(UTC) - timedelta(seconds=120)).isoformat()
    path.write_text(json.dumps(data), encoding="utf-8")

    assert (
        cache.lookup(
            "southeastasia",
            "en-US-JennyMultilingualNeural",
            "audio-24khz-160kbitrate-mono-mp3",
            account_scope="credential-a",
        )
        is None
    )


def test_cache_can_clear_one_account_scope_without_touching_others(tmp_path):
    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")
    for scope in ("credential-a", "credential-b"):
        cache.mark_auth_failed(
            "southeastasia",
            "en-US-JennyMultilingualNeural",
            "audio-24khz-160kbitrate-mono-mp3",
            "HTTP 403",
            account_scope=scope,
        )

    cache.clear_account("credential-a")

    assert (
        cache.lookup(
            "southeastasia",
            "en-US-JennyMultilingualNeural",
            "audio-24khz-160kbitrate-mono-mp3",
            account_scope="credential-a",
        )
        is None
    )
    assert (
        cache.lookup(
            "southeastasia",
            "en-US-JennyMultilingualNeural",
            "audio-24khz-160kbitrate-mono-mp3",
            account_scope="credential-b",
        )
        is not None
    )


def test_cache_summary_groups_states(tmp_path):
    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")

    cache.mark_supported(
        "southeastasia",
        "zh-CN-XiaoqiuNeural",
        "audio-24khz-160kbitrate-mono-mp3",
        "ok",
        account_scope="credential-a",
    )
    cache.mark_auth_failed(
        "westus3",
        "en-US-Iris:MAI-Voice-2",
        "audio-24khz-160kbitrate-mono-mp3",
        "auth",
        account_scope="credential-b",
    )

    summary = cache.summary()

    assert summary["entry_count"] == 2
    assert summary["states"] == {"auth_failed": 1, "live_supported": 1}
    assert len(summary["recent_entries"]) == 2
    assert {entry["source"] for entry in summary["recent_entries"]} == {
        "job_failure",
        "job_success",
    }


def test_cache_reads_legacy_supported_entries(tmp_path):
    path = tmp_path / "batch-capabilities.json"
    legacy_key = "|".join(
        [
            "southeastasia",
            "zh-CN-XiaoqiuNeural",
            "audio-24khz-160kbitrate-mono-mp3",
        ]
    )
    now = datetime.now(UTC).isoformat()
    path.write_text(
        json.dumps(
            {
                legacy_key: {
                    "state": "supported",
                    "reason": "legacy success",
                    "updated_at": now,
                }
            }
        ),
        encoding="utf-8",
    )
    cache = BatchCapabilityCache(path)

    entry = cache.lookup(
        "southeastasia",
        "zh-CN-XiaoqiuNeural",
        "audio-24khz-160kbitrate-mono-mp3",
        account_scope="new-scope",
    )

    assert entry is not None
    assert entry.state == "supported"
    assert entry.checked_at == now
