from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(PROJECT_ROOT / "tools"))

import run_installed_sidecar_real_tests as runner  # noqa: E402


def test_wait_for_job_does_not_finish_while_subtitle_is_still_generating(
    tmp_path: Path,
    monkeypatch,
) -> None:
    snapshots = iter(
        [
            {
                "id": "job-1",
                "status": "completed",
                "completed_chunks": 1,
                "failed_chunks": 0,
                "subtitle_status": "generating",
                "chunk_summaries": [],
            },
            {
                "id": "job-1",
                "status": "completed",
                "completed_chunks": 1,
                "failed_chunks": 0,
                "subtitle_status": "completed",
                "chunk_summaries": [],
            },
        ]
    )
    observed: list[str] = []

    def request(*_args, **_kwargs):
        snapshot = next(snapshots)
        observed.append(str(snapshot["subtitle_status"]))
        return snapshot

    clock = iter((0.0, 0.1, 0.2, 0.3, 0.4, 0.5))
    monkeypatch.setattr(runner, "api_request", request)
    monkeypatch.setattr(runner.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(runner.time, "sleep", lambda _seconds: None)
    result = runner.wait_for_job(
        base_url="http://127.0.0.1:1",
        token="token",
        job_id="job-1",
        case_name="subtitle-wait",
        progress_path=tmp_path / "progress.jsonl",
        poll_seconds=0,
        timeout_seconds=10,
        wait_for_subtitle=True,
    )

    assert observed == ["generating", "completed"]
    assert result["subtitle_status"] == "completed"


def test_select_account_requires_exact_name() -> None:
    accounts = [
        {"id": "a", "display_name": "FFFison", "region": "westus3"},
        {"id": "b", "display_name": "001", "region": "southeastasia"},
    ]

    assert runner.select_account(accounts, "FFFison")["id"] == "a"
    with pytest.raises(ValueError, match="sqta4.*FFFison.*001"):
        runner.select_account(accounts, "sqta4")


def test_build_case_specs_covers_six_languages_and_two_modes(tmp_path: Path) -> None:
    documents = {}
    for key, suffix in (
        ("zh", ".docx"),
        ("en", ".txt"),
        ("es", ".txt"),
        ("de", ".txt"),
        ("ja", ".txt"),
        ("ko", ".txt"),
    ):
        path = tmp_path / f"{key}{suffix}"
        path.write_bytes(b"test")
        documents[key] = path

    specs = runner.build_case_specs(
        documents=documents,
        voices={
            "zh": "zh-CN-XiaoqiuNeural",
            "en": "en-US-JennyMultilingualNeural",
            "es": "es-US-AlonsoNeural",
            "de": "de-DE-ConradNeural",
            "ja": "ja-JP-NanamiNeural",
            "ko": "ko-KR-SunHiNeural",
        },
        modes=("rest", "batch"),
        run_label="v260",
    )

    assert {(spec.language_key, spec.mode) for spec in specs} == {
        ("zh", "rest"),
        ("zh", "batch"),
        ("en", "rest"),
        ("en", "batch"),
        ("es", "rest"),
        ("es", "batch"),
        ("de", "rest"),
        ("de", "batch"),
        ("ja", "rest"),
        ("ja", "batch"),
        ("ko", "rest"),
        ("ko", "batch"),
    }
    assert all(spec.input_path == documents[spec.language_key] for spec in specs)


def test_load_config_preserves_utf8_paths(tmp_path: Path) -> None:
    manuscript = tmp_path / "我37歲當上省委祕書長_原文.docx"
    manuscript.write_bytes(b"placeholder")
    config_path = tmp_path / "real-test.json"
    config_path.write_text(
        json.dumps(
            {
                "account_name": "FFFison",
                "documents": {
                    "zh": str(manuscript),
                    "en": str(tmp_path / "BossLove.txt"),
                    "es": str(tmp_path / "historia.txt"),
                    "de": str(tmp_path / "geschichte.txt"),
                    "ja": str(tmp_path / "monogatari.txt"),
                    "ko": str(tmp_path / "iyagi.txt"),
                },
                "voices": {
                    "zh": "zh-CN-XiaoqiuNeural",
                    "en": "en-US-JennyMultilingualNeural",
                    "es": "es-US-AlonsoNeural",
                    "de": "de-DE-ConradNeural",
                    "ja": "ja-JP-NanamiNeural",
                    "ko": "ko-KR-SunHiNeural",
                },
                "modes": ["batch"],
                "output_dir": str(tmp_path / "output"),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    config = runner.load_config(config_path, validate_paths=False)

    assert config.documents["zh"] == manuscript
    assert config.account_name == "FFFison"
    assert config.modes == ("batch",)


def test_audit_srt_detects_real_timestamps_overlap_and_long_gap(tmp_path: Path) -> None:
    srt = tmp_path / "sample.srt"
    srt.write_text(
        "\n".join(
            [
                "1",
                "00:00:00,000 --> 00:00:01,000",
                "Hello world.",
                "",
                "2",
                "00:00:00,900 --> 00:00:01,500",
                "This overlaps.",
                "",
                "3",
                "00:00:05,000 --> 00:00:06,200",
                "This follows a gap.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    audit = runner.audit_srt(srt, "Hello world. This overlaps. This follows a gap.", "en-US")

    assert audit["cue_count"] == 3
    assert audit["timestamp_count"] == 3
    assert audit["zero_timestamp_cues"] == 0
    assert audit["overlaps"] == 1
    assert audit["long_gap_count"] == 1
    assert audit["max_gap_seconds"] == 3.5


def test_audit_srt_rejects_cues_without_timestamp_lines(tmp_path: Path) -> None:
    srt = tmp_path / "broken.srt"
    srt.write_text("1\n没有时间戳\n字幕正文\n", encoding="utf-8")

    audit = runner.audit_srt(srt, "字幕正文", "zh-CN")

    assert audit["cue_count"] == 0
    assert audit["timestamp_count"] == 0
    assert audit["valid"] is False
    assert "no timestamped cues" in audit["issues"]


def test_prepare_isolated_database_keeps_accounts_but_removes_jobs(tmp_path: Path) -> None:
    source = tmp_path / "source" / "jobs.db"
    source.parent.mkdir()
    connection = sqlite3.connect(source)
    connection.executescript(
        """
        CREATE TABLE accounts (id TEXT PRIMARY KEY, display_name TEXT);
        CREATE TABLE jobs (id TEXT PRIMARY KEY);
        CREATE TABLE chunks (id TEXT PRIMARY KEY, job_id TEXT);
        CREATE TABLE events (id TEXT PRIMARY KEY);
        CREATE TABLE usage_events (id TEXT PRIMARY KEY, job_id TEXT);
        INSERT INTO accounts VALUES ('account-1', 'FFFison');
        INSERT INTO jobs VALUES ('job-1');
        INSERT INTO chunks VALUES ('chunk-1', 'job-1');
        INSERT INTO events VALUES ('event-1');
        INSERT INTO usage_events VALUES ('usage-1', 'job-1');
        """
    )
    connection.commit()
    connection.close()

    destination_dir = tmp_path / "isolated"
    destination = runner.prepare_isolated_data_dir(source.parent, destination_dir)

    copied = sqlite3.connect(destination)
    assert copied.execute("SELECT display_name FROM accounts").fetchone()[0] == "FFFison"
    for table in ("jobs", "chunks", "events", "usage_events"):
        assert copied.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    copied.close()


def test_force_local_rebuild_payload_really_changes_timing_provider() -> None:
    assert runner.force_local_rebuild_payload() == {
        "force_local": True,
        "clear_cache": True,
        "low_confidence_only": False,
    }


def test_real_test_report_title_uses_qualified_build_version() -> None:
    assert (
        runner.real_test_report_title(
            {"product_version": "3.0.0-dev", "build_id": "build-123"}
        )
        == "# 速配音 3.0.0-dev 中英西德日韩六语真实测试报告"
    )


def test_real_test_report_title_has_safe_fallback() -> None:
    assert (
        runner.real_test_report_title({})
        == "# 速配音中英西德日韩六语真实测试报告"
    )
