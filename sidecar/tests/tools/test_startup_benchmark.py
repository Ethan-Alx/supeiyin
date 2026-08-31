from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest


def _load_tool():
    root = Path(__file__).resolve().parents[3]
    path = root / "tools" / "benchmark_startup_recovery.py"
    spec = importlib.util.spec_from_file_location("benchmark_startup_recovery", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_startup_benchmark_emits_threshold_bound_evidence(tmp_path: Path) -> None:
    tool = _load_tool()

    report = asyncio.run(tool.run_matrix(tmp_path / "matrix", counts=(0, 3), samples=1))

    assert report["passed"] is True
    assert [case["historical_jobs"] for case in report["cases"]] == [0, 3]
    for case in report["cases"]:
        assert case["requirements"] == {
            "health_p95_ms": 250,
            "first_page_p95_ms": 2_000,
        }
        assert case["p95_ms"]["health_probe_ms"] >= 0
        assert case["p95_ms"]["first_page_ms"] >= 0


@pytest.mark.skipif(os.name != "nt", reason="release transport is a Windows named pipe")
def test_sidecar_process_benchmark_covers_authenticated_user_paths(
    tmp_path: Path,
) -> None:
    tool = _load_tool()
    root = Path(__file__).resolve().parents[3]

    report = tool.run_sidecar_matrix(
        tmp_path / "sidecar-matrix",
        sidecar_command=(
            sys.executable,
            "-c",
            "from supeiyin.api.main import main; raise SystemExit(main())",
        ),
        counts=(0, 3),
        samples=1,
        environment={"PYTHONPATH": str(root / "sidecar")},
    )

    assert report["mode"] == "sidecar_http_end_to_end"
    assert report["passed"] is True
    version = json.loads((root / "version.json").read_text(encoding="utf-8"))["version"]
    assert report["build_identity"]["product_version"] == version
    assert report["build_identity"]["build_id"]
    assert [case["historical_jobs"] for case in report["cases"]] == [0, 3]
    for case in report["cases"]:
        assert case["requirements"] == {
            "health_p95_ms": 250,
            "pipe_health_p95_ms": 250,
            "accounts_p95_ms": 2_000,
            "first_page_p95_ms": 2_000,
            "durable_acceptance_p95_ms": 2_000,
        }
        assert case["p95_ms"]["launch_to_listening_ms"] >= 0
        assert case["p95_ms"]["launch_to_ready_ms"] >= 0
        assert case["p95_ms"]["health_ms"] >= 0
        assert case["p95_ms"]["pipe_health_ms"] >= 0
        assert case["p95_ms"]["accounts_ms"] >= 0
        assert case["p95_ms"]["first_page_ms"] >= 0
        assert case["p95_ms"]["durable_acceptance_ms"] >= 0
        assert case["accepted_job_ids"]


@pytest.mark.skipif(os.name != "nt", reason="hard-kill recovery is a Windows RC gate")
def test_sidecar_hard_kill_matrix_preserves_durable_jobs(tmp_path: Path) -> None:
    tool = _load_tool()
    root = Path(__file__).resolve().parents[3]

    report = tool.run_hard_kill_recovery_matrix(
        tmp_path / "hard-kill-matrix",
        sidecar_command=(
            sys.executable,
            "-c",
            "from supeiyin.api.main import main; raise SystemExit(main())",
        ),
        phases=("rest_running", "batch_downloading"),
        cycles=1,
        environment={"PYTHONPATH": str(root / "sidecar")},
    )

    assert report["mode"] == "sidecar_hard_kill_recovery"
    assert report["passed"] is True
    assert report["requirements"]["readable_within_ms"] == 10_000
    assert [case["phase"] for case in report["cases"]] == [
        "rest_running",
        "batch_downloading",
    ]
    assert all(case["cycles_completed"] == 1 for case in report["cases"])
    assert all(case["max_readable_ms"] < 10_000 for case in report["cases"])


@pytest.mark.skipif(os.name != "nt", reason="Windows enforces open SQLite handles")
def test_startup_benchmark_releases_database_files_after_matrix(tmp_path: Path) -> None:
    tool = _load_tool()
    root = tmp_path / "matrix"

    asyncio.run(tool.run_matrix(root, counts=(3,), samples=1))

    database = root / "jobs-3" / "jobs.db"
    moved = database.with_name("jobs-moved.db")
    database.replace(moved)
    moved.unlink()


def test_soak_growth_detector_requires_sustained_material_growth() -> None:
    tool = _load_tool()

    assert tool.sustained_monotonic_growth(
        list(range(100, 121)),
        window=20,
        minimum_delta=10,
    ) is True
    assert tool.sustained_monotonic_growth(
        [100, 101, 102, 101, 103, 104] * 4,
        window=20,
        minimum_delta=2,
    ) is False
    assert tool.sustained_monotonic_growth(
        list(range(100, 121)),
        window=20,
        minimum_delta=1_000,
    ) is False


def test_short_soak_evidence_cannot_claim_the_24_hour_gate() -> None:
    tool = _load_tool()
    samples = [
        {
            "ready": True,
            "health_ms": 10.0,
            "rss_bytes": 100_000_000,
            "handle_count": 200,
            "retained_tasks": 0,
            "database_queue_depth": 0,
        },
        {
            "ready": True,
            "health_ms": 12.0,
            "rss_bytes": 100_500_000,
            "handle_count": 201,
            "retained_tasks": 0,
            "database_queue_depth": 0,
        },
    ]

    result = tool.summarize_soak_samples(
        samples,
        elapsed_seconds=60,
        required_seconds=86_400,
    )

    assert result["operational_passed"] is True
    assert result["duration_qualified"] is False
    assert result["passed"] is False


def test_sidecar_launcher_resolves_private_temp_and_data_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _load_tool()
    monkeypatch.chdir(tmp_path)
    observed: dict[str, object] = {}

    class FakeProcess:
        pid = 123
        returncode = None

    def fake_popen(command, **kwargs):
        observed["command"] = command
        observed["env"] = kwargs["env"]
        return FakeProcess()

    monkeypatch.setattr(tool.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        tool,
        "_wait_for_listening_event",
        lambda *_args, **_kwargs: {"port": 45678},
    )

    tool._launch_sidecar(
        Path("relative-case"),
        sidecar_command=("sidecar.exe",),
        token="token",
        environment=None,
        label="probe",
        startup_timeout=1,
    )

    env = observed["env"]
    assert isinstance(env, dict)
    assert Path(str(env["TEMP"])).is_absolute()
    assert Path(str(env["TMP"])).is_absolute()
    command = observed["command"]
    assert isinstance(command, list)
    data_dir = Path(command[command.index("--data-dir") + 1])
    assert data_dir.is_absolute()
