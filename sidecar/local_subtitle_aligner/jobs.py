from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

from .runtime import default_runtime_dir
from .worker import (
    AlignmentJobConfig,
    AlignmentJobResult,
    JsonlProgressWriter,
    run_alignment_job,
    sanitize_basename,
)

RunAlignmentFunc = Callable[[AlignmentJobConfig, JsonlProgressWriter], AlignmentJobResult]
PROGRESS_PERCENT_RE = re.compile(r"(?:Align|Adjustment):\s*(\d{1,3})%")


@dataclass(frozen=True)
class ManagedAlignmentJob:
    id: str
    config: AlignmentJobConfig
    progress_path: Path
    submitted_at: float
    future: Future[AlignmentJobResult]


class AlignmentJobManager:
    def __init__(
        self,
        *,
        max_workers: int = 2,
        run_func: RunAlignmentFunc | None = None,
        progress_dir: Path | None = None,
    ) -> None:
        self.executor = ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix="subtitle-align"
        )
        self.run_func = run_func or run_alignment_job
        self.progress_dir = progress_dir or (default_runtime_dir() / "job_logs")
        self._jobs: dict[str, ManagedAlignmentJob] = {}
        self._lock = Lock()

    def submit(self, config: AlignmentJobConfig) -> ManagedAlignmentJob:
        with self._lock:
            sequence = len(self._jobs) + 1
        job_id = f"job_{int(time.time() * 1000)}_{sequence}"
        progress_path = (
            self.progress_dir
            / f"{sanitize_basename(config.output_basename)}.{job_id}.progress.jsonl"
        )
        writer = JsonlProgressWriter(progress_path)
        future = self.executor.submit(self._run, config, writer)
        job = ManagedAlignmentJob(job_id, config, progress_path, time.time(), future)
        with self._lock:
            self._jobs[job_id] = job
        return job

    def _run(self, config: AlignmentJobConfig, writer: JsonlProgressWriter) -> AlignmentJobResult:
        return self.run_func(config, writer=writer)

    def list_jobs(self) -> list[ManagedAlignmentJob]:
        with self._lock:
            return list(self._jobs.values())

    def summary(self) -> str:
        jobs = self.list_jobs()
        if not jobs:
            return "任务: 0"
        running = sum(1 for job in jobs if job.future.running())
        done = sum(1 for job in jobs if job.future.done())
        queued = len(jobs) - running - done
        return f"任务: {len(jobs)} | 运行中: {running} | 排队: {queued} | 已结束: {done}"


def read_progress_events(path: Path, *, limit: int | None = None) -> list[dict]:
    if not path.exists():
        return []
    events: list[dict] = []
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    if limit is not None and limit >= 0:
        return events[-limit:]
    return events


def latest_progress_event(path: Path) -> dict:
    events = read_progress_events(path, limit=1)
    return events[-1] if events else {}


def progress_percent_from_worker_message(message: str) -> int | None:
    match = PROGRESS_PERCENT_RE.search(str(message or ""))
    if not match:
        return None
    return max(0, min(100, int(match.group(1))))
