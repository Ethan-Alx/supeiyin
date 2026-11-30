from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from supeiyin.subtitles.pipeline import SubtitlePipeline

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _load_tool(module_name: str):
    path = PROJECT_ROOT / "tools" / f"{module_name}.py"
    tools_dir = str(PROJECT_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _write_fixture(root: Path, *, source: str = "Hello world.") -> None:
    root.mkdir()
    (root / "source.txt").write_text(source, encoding="utf-8")
    (root / "timing_candidates").mkdir()
    (root / "timing_candidates" / "azure.json").write_text("{}", encoding="utf-8")
    (root / "expected_invariants.json").write_text(
        json.dumps(
            {
                "source_coverage": 1.0,
                "word_split_count": 0,
                "overlap_count": 0,
            }
        ),
        encoding="utf-8",
    )
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "case_id": "fixture-en",
                "language": "en-US",
                "source_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            }
        ),
        encoding="utf-8",
    )


def test_replay_fixture_inspection_summarizes_offline_case(tmp_path: Path) -> None:
    replay_tool = _load_tool("replay_subtitle_job")
    fixture_root = tmp_path / "fixture-en"
    _write_fixture(fixture_root, source="Hello world.")

    summary = replay_tool.inspect_fixture(fixture_root)

    assert summary["case_id"] == "fixture-en"
    assert summary["language"] == "en-US"
    assert summary["source_characters"] == 12
    assert summary["timing_candidate_count"] == 1
    assert summary["expected_invariants"]["word_split_count"] == 0


def test_replay_fixture_inspection_rejects_source_hash_mismatch(tmp_path: Path) -> None:
    replay_tool = _load_tool("replay_subtitle_job")
    fixture_root = tmp_path / "fixture-en"
    _write_fixture(fixture_root, source="Hello world.")
    (fixture_root / "source.txt").write_text("Changed.", encoding="utf-8")

    with pytest.raises(ValueError, match="source_sha256 mismatch"):
        replay_tool.inspect_fixture(fixture_root)


def test_golden_fixtures_replay_complete_pipeline_for_six_languages(
    tmp_path: Path,
) -> None:
    replay_tool = _load_tool("replay_subtitle_job")
    fixtures_root = PROJECT_ROOT / "sidecar" / "tests" / "fixtures" / "golden"

    summary = replay_tool.inspect_fixtures(fixtures_root)

    assert summary["case_count"] == 6
    assert summary["languages"] == [
        "de-DE",
        "en-US",
        "es-ES",
        "ja-JP",
        "ko-KR",
        "zh-CN",
    ]
    for case in summary["cases"]:
        assert case["source_characters"] > 0
        assert case["timing_candidate_count"] >= 1
        assert case["expected_invariants"]["source_coverage"] == 1.0
        assert case["expected_invariants"]["word_split_count"] == 0
        assert case["expected_invariants"]["overlap_count"] == 0
        replay = replay_tool.replay_fixture(
            Path(case["fixture_root"]),
            output_path=tmp_path / f"{case['case_id']}.srt",
        )
        assert replay["pipeline_version"] == SubtitlePipeline.version
        assert replay["source_coverage"] == 1.0
        assert replay["word_split_count"] == 0
        assert replay["overlap_count"] == 0
        assert replay["flash_count"] == 0
        assert replay["hard_issue_count"] == 0
        assert replay["srt_readback_verified"] is True
        assert replay["forbidden_split_count"] == 0
        assert replay["forbidden_standalone_count"] == 0


def test_fixture_cli_with_output_runs_pipeline_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    replay_tool = _load_tool("replay_subtitle_job")
    fixture_root = PROJECT_ROOT / "sidecar" / "tests" / "fixtures" / "golden" / "ja-kinsoku"
    output_path = tmp_path / "ja-kinsoku.srt"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "replay_subtitle_job.py",
            "--fixture-root",
            str(fixture_root),
            "--output",
            str(output_path),
        ],
    )

    assert replay_tool.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["pipeline_version"] == SubtitlePipeline.version
    assert report["srt_readback_verified"] is True
    assert output_path.is_file()
