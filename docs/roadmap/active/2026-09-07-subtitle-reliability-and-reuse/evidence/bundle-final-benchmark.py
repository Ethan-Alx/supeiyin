"""Local read-only real bundle benchmark; each sample uses a fresh process/DB.

No synthesis or model execution is permitted. Timing excludes preview and
post-run hashing; includes creation, media copy/validation, layout/publication.
Use --memory separately because tracemalloc changes execution time.
"""
import argparse
import asyncio
import importlib.util
import json
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from datetime import datetime, timezone
from pathlib import Path

import httpx

from supeiyin import __version__
from supeiyin.api.app import create_app
from supeiyin.engine.job_manager import JobManager
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.pipeline import SubtitlePipeline
from supeiyin.subtitles.service import SubtitleService

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("media_memory", HERE / "media-memory-benchmark.py")
metrics = importlib.util.module_from_spec(spec)
spec.loader.exec_module(metrics)


class NeverRun:
    def candidate_identity(self):
        raise AssertionError("Imported timing must not inspect model weights")

    async def run(self, *_args, **_kwargs):
        raise AssertionError("Imported timing must not synthesize")

    async def align_job(self, **_kwargs):
        raise AssertionError("Imported timing must not execute a model")


async def sample(bundle, measure_memory):
    root = Path(tempfile.mkdtemp(prefix="supeiyin31-final-bundle-")).resolve()
    assert root.parent == Path(tempfile.gettempdir()).resolve()
    repository = Repository(root / "jobs.db")
    manager = JobManager(
        repository, rest_runner=NeverRun(), batch_runner=NeverRun(), jobs_root=root / "jobs",
        subtitle_service=SubtitleService(alignment_runner=NeverRun(), internal_root=root / "jobs"),
    )
    try:
        app = create_app(repository=repository, session_token="isolated", job_manager=manager)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local.test",
            headers={"Authorization": "Bearer isolated"},
        ) as client:
            preview = await client.post("/subtitle-imports/preview", json={"bundle_path": str(bundle)})
            preview.raise_for_status()
            entry = next(item for item in preview.json()["entries"] if item["can_relayout"])
            before = metrics.memory()
            if measure_memory:
                tracemalloc.start()
            start = time.perf_counter()
            created = await client.post("/subtitle-jobs", json={
                "display_name": "external boundary verification", "language": "en-US",
                "timing_bundle_path": str(bundle), "bundle_entry_id": entry["entry_id"],
                "output_dir": str(root / "output"), "client_request_id": "final-bundle",
            })
            created.raise_for_status()
            accepted = time.perf_counter() - start
            job = await asyncio.wait_for(manager.wait(created.json()["id"]), 120)
            elapsed = time.perf_counter() - start
            peak = tracemalloc.get_traced_memory()[1] if measure_memory else None
            if measure_memory:
                tracemalloc.stop()
            after = metrics.memory()
            assert str(job.subtitle_status) == "completed", job.error_message
            assert job.subtitle_quality["source_coverage"] == 1
            assert job.subtitle_quality["hard_issue_count"] == 0
            assert job.subtitle_quality["alignment_runtime"]["inference_executed"] is False
            assert repository.list_account_usage_events("local-subtitle", job_id=job.id) == []
            srt = job.srt_path.read_text(encoding="utf-8")
            return {
                "version": __version__, "pipeline": SubtitlePipeline.version,
                "accepted_seconds": accepted, "total_seconds": elapsed,
                "memory_instrumented": measure_memory, "before": before, "after": after,
                "python_peak_bytes": peak, "source_coverage": 1, "hard_issue_count": 0,
                "quality_level": job.subtitle_quality["quality_level"],
                "model_calls": 0, "tts_calls": 0, "usage_events": 0,
                "srt_sha256": metrics.file_hash(job.srt_path),
                "cue_count": len(re.findall(r"^\d+\n\d\d:\d\d:", srt, flags=re.M)),
            }
    finally:
        await manager.stop(grace_period_seconds=0)
        assert root.parent == Path(tempfile.gettempdir()).resolve()
        assert root.name.startswith("supeiyin31-final-bundle-")
        shutil.rmtree(root)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--memory", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(asyncio.run(sample(args.bundle.resolve(), args.memory))))
        return
    hashes = {p.name: metrics.file_hash(p) for p in args.bundle.iterdir() if p.is_file()}
    runs = []
    for memory in (False, False, False, True):
        command = [sys.executable, "-B", __file__, str(args.bundle), "--worker"]
        if memory:
            command.append("--memory")
        result = subprocess.run(command, text=True, encoding="utf-8", capture_output=True, check=True)
        runs.append(json.loads(result.stdout))
    assert hashes == {p.name: metrics.file_hash(p) for p in args.bundle.iterdir() if p.is_file()}
    assert len({r["srt_sha256"] for r in runs}) == 1
    report = {
        "created_at": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
        "python": platform.python_version(), "script_sha256": metrics.file_hash(Path(__file__)),
        "input_hashes": hashes, "inputs_unchanged": True, "runs": runs,
        "median_seconds": statistics.median(r["total_seconds"] for r in runs[:3]),
        "limitations": "Warm filesystem; no listening, no P95, no acoustic inference; memory run is not a timing sample.",
    }
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"median_seconds": report["median_seconds"], "runs": len(runs)}))


if __name__ == "__main__":
    main()
