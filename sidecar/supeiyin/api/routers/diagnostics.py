from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse

from supeiyin import __version__
from supeiyin.api import app as app_module
from supeiyin.api.context import AppContext
from supeiyin.api.schemas import RuntimeRepairPayload
from supeiyin.api.system_probes import (
    _PROCESS_STARTED_MONOTONIC,
    _account_status_summary,
    _artifact_status_summary,
    _classify_runtime_repair_error,
    _database_status,
    _disk_status,
    _gpu_status,
    _local_service_status,
    _recent_error_summary,
    _recent_log_paths,
    _resource_manifest_status,
    _runtime_benchmark_payload,
    _runtime_status_payload,
)
from supeiyin.build_identity import current_build_identity
from supeiyin.diagnostics.bundle import create_diagnostic_bundle
from supeiyin.domain.models import JobStatus
from supeiyin.subtitles.pipeline import SubtitlePipeline


def build_diagnostics_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    app = ctx.app
    repository = ctx.repository
    database_executor = ctx.database_executor
    lifecycle = ctx.lifecycle
    job_manager = ctx.job_manager
    credentials = ctx.credentials
    batch_capability_cache = ctx.batch_capability_cache
    feature_flags = ctx.feature_flags
    event_loop_lag = ctx.event_loop_lag
    timing_recorder = ctx.timing_recorder
    cache_cleanup_lock = ctx.cache_cleanup_lock
    cache_cleanup_dispatch_lock = ctx.cache_cleanup_dispatch_lock
    runtime_repair_dispatch_lock = ctx.runtime_repair_dispatch_lock
    cache_cleanup_task: asyncio.Task[dict[str, object]] | None = None
    cache_cleanup_state: dict[str, object] | None = None
    runtime_repair_task: asyncio.Task[dict[str, object]] | None = None
    runtime_repair_state: dict[str, object] | None = None

    def _persisted_maintenance_payload(task: dict[str, object]) -> dict[str, object]:
        result = task.get("result")
        payload = dict(result) if isinstance(result, dict) else {}
        payload.update(
            {
                "task_id": str(task["id"]),
                "status": str(task["status"]),
                "queued_at": task.get("created_at"),
                "started_at": task.get("started_at"),
                "finished_at": task.get("finished_at"),
                "error": task.get("error") or payload.get("error"),
            }
        )
        return payload

    @router.get("/health")
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "version": __version__,
            "feature_flags_schema": feature_flags.public_snapshot()["schema_version"],
        }

    @router.post("/lifecycle/shutdown")
    async def request_shutdown(request: Request) -> dict[str, object]:
        """Ask Uvicorn to drain and exit instead of killing the process tree."""
        snapshot: dict[str, object] = {}
        begin_shutdown = getattr(job_manager, "begin_shutdown", None)
        if callable(begin_shutdown):
            snapshot = dict(begin_shutdown())
        app.state.shutdown_requested = True
        server = getattr(request.app.state, "uvicorn_server", None)
        if server is not None:
            server.should_exit = True
        return {
            "status": "stopping",
            "job_activity": snapshot,
        }

    @router.get("/health/ready")
    async def readiness(request: Request):
        database_status = "error"
        database_detail = ""
        try:
            database_status = await asyncio.to_thread(
                repository.readiness_probe,
                timeout_seconds=1.0,
            )
        except sqlite3.Error as exc:
            database_detail = f"{type(exc).__name__}: {exc}"[:300]
        manager_status = "ready" if job_manager is not None else "unavailable"
        job_activity: dict[str, int] = {}
        activity_snapshot = getattr(job_manager, "activity_snapshot", None)
        if callable(activity_snapshot):
            job_activity = activity_snapshot()
        lifecycle_snapshot = getattr(job_manager, "lifecycle_snapshot", None)
        lifecycle = lifecycle_snapshot() if callable(lifecycle_snapshot) else {"state": "ready"}
        lifecycle_state = str(lifecycle.get("state") or "ready")
        transport_ready = database_status == "ok" and manager_status == "ready"
        status_value = lifecycle_state if transport_ready else "not_ready"
        named_pipe = getattr(request.app.state, "named_pipe", None)
        payload = {
            "status": status_value,
            "ready": transport_ready,
            "version": __version__,
            "build_identity": current_build_identity().as_dict(),
            "database": database_status,
            "database_detail": database_detail,
            "job_manager": manager_status,
            "job_activity": job_activity,
            "lifecycle": lifecycle,
            "event_loop_lag": event_loop_lag.snapshot(),
            "named_pipe": named_pipe.snapshot()
            if named_pipe is not None
            else {"available": False, "name": None, "error": "not configured"},
            "pid": os.getpid(),
            "uptime_seconds": round(time.monotonic() - _PROCESS_STARTED_MONOTONIC, 3),
        }
        if not transport_ready:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content=payload,
            )
        return payload

    @router.get("/diagnostics/feature-flags")
    async def feature_flags_diagnostic() -> dict[str, object]:
        return feature_flags.public_snapshot()

    @router.get("/diagnostics/alignment-runtime")
    async def alignment_runtime_diagnostic() -> dict[str, object]:
        runtime_status = await asyncio.to_thread(app_module.AlignmentRuntimeManager().status)
        return _runtime_status_payload(runtime_status)

    @router.post("/diagnostics/alignment-runtime/benchmark")
    async def alignment_runtime_benchmark() -> dict[str, object]:
        benchmark = await asyncio.to_thread(app_module.AlignmentRuntimeManager().benchmark)
        return _runtime_benchmark_payload(benchmark)

    async def _run_runtime_repair(
        task_id: str,
        payload: RuntimeRepairPayload,
    ) -> dict[str, object]:
        nonlocal runtime_repair_state
        state_lock = threading.Lock()
        progress_messages: list[str] = []
        cancel_event = threading.Event()
        worker_task: asyncio.Task | None = None

        def on_progress(message: str) -> None:
            safe_message = str(message).strip()[:500]
            if not safe_message:
                return
            with state_lock:
                progress_messages.append(safe_message)
                del progress_messages[:-20]
                runtime_repair_state = {
                    "task_id": task_id,
                    "status": "running",
                    "stage": safe_message,
                    "progress_messages": list(progress_messages),
                }
            repository.update_maintenance_task(
                task_id,
                status="running",
                result=dict(runtime_repair_state),
            )

        await database_executor.run(
            repository.update_maintenance_task,
            task_id,
            status="running",
        )
        try:
            worker_task = asyncio.create_task(
                asyncio.to_thread(
                    app_module.AlignmentRuntimeManager().repair,
                    prefer_cuda=payload.prefer_cuda,
                    model=payload.model,
                    progress=on_progress,
                    cancel_event=cancel_event,
                ),
                name=f"runtime-repair-worker-{task_id}",
            )
            runtime_status = await asyncio.shield(worker_task)
            result = {
                "task_id": task_id,
                "status": "completed",
                "stage": "字幕运行环境已验证并可用",
                "progress_messages": list(progress_messages),
                "runtime": _runtime_status_payload(runtime_status),
                "finished_at": datetime.now(UTC).isoformat(),
            }
            runtime_repair_state = result
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="completed",
                result=result,
            )
            return result
        except asyncio.CancelledError:
            cancel_event.set()
            cleanup_complete = True
            if worker_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(worker_task), timeout=15)
                except TimeoutError:
                    # A worker can itself finish with TimeoutError. Distinguish
                    # that terminal result from our wait deadline expiring.
                    cleanup_complete = worker_task.done()
                except Exception:
                    # Cooperative cancellation terminates the worker with an exception.
                    pass
            result = {
                "task_id": task_id,
                "status": "interrupted",
                "stage": "运行环境修复已中断，可在下次启动时接续",
                "progress_messages": list(progress_messages),
                "cleanup_complete": cleanup_complete,
            }
            runtime_repair_state = result
            await database_executor.run(
                repository.update_maintenance_task, task_id,
                status="interrupted", result=result,
            )
            if not cleanup_complete:
                raise RuntimeError(
                    "runtime repair worker did not stop before shutdown deadline"
                ) from None
            raise
        except Exception as exc:
            failure = _classify_runtime_repair_error(exc)
            result = {
                "task_id": task_id,
                "status": "failed",
                "stage": "字幕运行环境修复失败",
                "progress_messages": list(progress_messages),
                "error": f"{type(exc).__name__}: {exc}"[:1000],
                **failure,
                "finished_at": datetime.now(UTC).isoformat(),
            }
            runtime_repair_state = result
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="failed",
                result=result,
                error=result["error"],
            )
            return result

    @router.post("/diagnostics/alignment-runtime/repair", response_model=None)
    async def repair_alignment_runtime(
        payload: RuntimeRepairPayload | None = None,
        client_request_id: str | None = None,
    ) -> dict[str, object] | Response:
        nonlocal runtime_repair_task, runtime_repair_state
        options = payload or RuntimeRepairPayload()
        async with runtime_repair_dispatch_lock:
            if runtime_repair_task is not None and not runtime_repair_task.done():
                return JSONResponse(
                    status_code=status.HTTP_202_ACCEPTED,
                    content=dict(runtime_repair_state or {}),
                )
            existing = None
            if client_request_id:
                existing = await database_executor.run(
                    repository.get_maintenance_task_by_request,
                    "runtime_repair",
                    client_request_id,
                )
                if existing is not None and str(existing["status"]) == "completed":
                    return _persisted_maintenance_payload(existing)
            task_id = str(existing["id"]) if existing is not None else uuid4().hex
            if existing is None:
                await database_executor.run(
                    repository.create_maintenance_task,
                    task_id=task_id,
                    kind="runtime_repair",
                    client_request_id=client_request_id,
                    request=options.model_dump(),
                )
            else:
                await database_executor.run(
                    repository.update_maintenance_task,
                    task_id,
                    status="queued",
                )
            runtime_repair_state = {
                "task_id": task_id,
                "status": "queued",
                "stage": "等待修复字幕运行环境",
                "progress_messages": [],
            }
            runtime_repair_task = asyncio.create_task(
                _run_runtime_repair(task_id, options),
                name=f"runtime-repair-{task_id}",
            )
            return JSONResponse(
                status_code=status.HTTP_202_ACCEPTED,
                content=dict(runtime_repair_state),
            )

    @router.get("/diagnostics/alignment-runtime/repair/{task_id}")
    async def alignment_runtime_repair_status(task_id: str) -> dict[str, object]:
        try:
            task = await database_executor.run(repository.get_maintenance_task, task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="runtime repair task not found") from exc
        return _persisted_maintenance_payload(task)

    @router.post("/diagnostics/alignment-runtime/rollback")
    async def rollback_alignment_runtime() -> dict[str, object]:
        try:
            runtime_status = await asyncio.to_thread(app_module.AlignmentRuntimeManager().rollback)
        except Exception as exc:
            failure = _classify_runtime_repair_error(exc)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "message": f"{type(exc).__name__}: {exc}"[:1000],
                    **failure,
                },
            ) from exc
        return _runtime_status_payload(runtime_status)

    @router.post("/diagnostics/database/integrity")
    async def database_integrity() -> dict[str, object]:
        started = time.perf_counter()
        try:
            result = await database_executor.run(repository.integrity_check)
            return {
                "status": "ok" if result == "ok" else "failed",
                "result": result,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }
        except Exception as exc:
            return {
                "status": "failed",
                "result": "error",
                "error": f"{type(exc).__name__}: {exc}"[:500],
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }

    def _support_diagnostic_payload() -> dict[str, object]:
        runtime_status = app_module.AlignmentRuntimeManager().status()
        jobs = repository.list_jobs()
        accounts = repository.list_accounts()
        data_dir = repository.database_path.parent
        log_paths = _recent_log_paths(data_dir)
        artifact_summary = _artifact_status_summary(repository, jobs)
        return {
            "version": __version__,
            "build_identity": current_build_identity().as_dict(),
            "database_path": str(repository.database_path),
            "local_service": _local_service_status(app, data_dir, log_paths),
            "account_count": len(accounts),
            "account_summary": _account_status_summary(repository, accounts),
            "job_count": len(jobs),
            "completed_job_count": sum(1 for job in jobs if job.status == JobStatus.COMPLETED),
            "failed_job_count": sum(1 for job in jobs if job.status == JobStatus.FAILED),
            "artifact_summary": artifact_summary,
            "database": {
                **_database_status(repository),
                "metrics": repository.metrics_snapshot(),
                "executor": database_executor.snapshot(),
            },
            "disk": _disk_status(data_dir),
            "gpu": _gpu_status(),
            "recent_errors": _recent_error_summary(repository, jobs),
            "alignment_runtime": {
                **_runtime_status_payload(runtime_status),
            },
            "resource_manifest": _resource_manifest_status(),
            "feature_flags": feature_flags.public_snapshot(),
            "batch_capability_cache": (
                batch_capability_cache.summary() if batch_capability_cache is not None else None
            ),
            "event_loop_lag": event_loop_lag.snapshot(),
            "startup_timings": timing_recorder.snapshot(),
        }

    @router.get("/diagnostics/support")
    async def support_diagnostic() -> dict[str, object]:
        return await asyncio.to_thread(_support_diagnostic_payload)

    def _create_support_bundle_payload() -> dict[str, object]:
        runtime_status = app_module.AlignmentRuntimeManager().status()
        created_at = datetime.now(UTC)
        diagnostics_dir = repository.database_path.parent / "diagnostics"
        bundle_path = diagnostics_dir / f"supeiyin-diagnostic-{created_at:%Y%m%d-%H%M%S}.zip"
        safe_settings = {
            "version": __version__,
            "build_identity": current_build_identity().as_dict(),
            "database_path": str(repository.database_path),
            "local_service": _local_service_status(
                app,
                repository.database_path.parent,
                _recent_log_paths(repository.database_path.parent),
            ),
            "database": {
                **_database_status(repository),
                "metrics": repository.metrics_snapshot(),
                "executor": database_executor.snapshot(),
            },
            "disk": _disk_status(repository.database_path.parent),
            "gpu": _gpu_status(),
            "recent_errors": _recent_error_summary(repository, repository.list_jobs()),
            "alignment_runtime": {
                **_runtime_status_payload(runtime_status),
            },
            "resource_manifest": _resource_manifest_status(),
            "batch_capability_cache": (
                batch_capability_cache.summary() if batch_capability_cache is not None else None
            ),
            "event_loop_lag": event_loop_lag.snapshot(),
            "artifact_summary": _artifact_status_summary(repository, repository.list_jobs()),
            "startup_timings": timing_recorder.snapshot(),
        }
        bundle_log_paths = _recent_log_paths(repository.database_path.parent)
        runtime_install_log = Path(runtime_status.runtime_dir) / "logs" / "install.log"
        if runtime_install_log.is_file() and runtime_install_log not in bundle_log_paths:
            bundle_log_paths.append(runtime_install_log)
        result_path = create_diagnostic_bundle(
            bundle_path,
            repository=repository,
            log_paths=bundle_log_paths,
            safe_settings=safe_settings,
        )
        return {
            "bundle_path": str(result_path),
            "byte_size": result_path.stat().st_size,
            "created_at": created_at.isoformat(),
        }

    @router.post("/diagnostics/support-bundle")
    async def create_support_bundle() -> dict[str, object]:
        return await asyncio.to_thread(_create_support_bundle_payload)

    async def _run_cache_cleanup(
        task_id: str,
        active_job_ids: set[str] | None = None,
    ) -> dict[str, object]:
        nonlocal cache_cleanup_state
        cache_cleanup_state = {
            "task_id": task_id,
            "status": "running",
            "started_at": datetime.now(UTC).isoformat(),
        }
        await database_executor.run(
            repository.update_maintenance_task,
            task_id,
            status="running",
        )
        try:
            async with cache_cleanup_lock:
                # Do not perform the initial jobs-table scan in the POST
                # handler.  A large/locked SQLite database was the main cause
                # of the old 60-second "local service request timed out"
                # message: the request waited for list_jobs before the
                # background cleanup task was even scheduled.  Both the scan
                # and the file walk belong to the worker so the API can always
                # acknowledge the request promptly.
                if active_job_ids is None:
                    jobs = await database_executor.run(repository.list_jobs)
                    active_job_ids = {
                        job.id
                        for job in jobs
                        if job.status
                        not in {
                            JobStatus.COMPLETED,
                            JobStatus.RECOVERABLE_FAILED,
                            JobStatus.FAILED,
                            JobStatus.CANCELLED,
                            JobStatus.INTERRUPTED,
                            JobStatus.PAUSED,
                        }
                    }
                result = await asyncio.to_thread(
                    app_module._cleanup_disposable_cache,
                    repository.database_path.parent,
                    protected_job_ids=active_job_ids,
                )
            result = {
                **result,
                "task_id": task_id,
                "status": "completed",
                "finished_at": datetime.now(UTC).isoformat(),
            }
            cache_cleanup_state = result
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="completed",
                result=result,
            )
            return result
        except asyncio.CancelledError:
            cache_cleanup_state = {
                "task_id": task_id,
                "status": "cancelled",
                "finished_at": datetime.now(UTC).isoformat(),
            }
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="cancelled",
                error="cache cleanup cancelled",
            )
            raise
        except Exception as exc:
            result = {
                "task_id": task_id,
                "status": "failed",
                "error": f"{type(exc).__name__}: {exc}"[:500],
                "finished_at": datetime.now(UTC).isoformat(),
            }
            cache_cleanup_state = result
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="failed",
                error=result["error"],
            )
            return result

    def _cache_cleanup_snapshot(
        *,
        task_id: str,
        status_value: str,
    ) -> dict[str, object]:
        """Return a stable response shape for queued/running cleanup tasks."""
        return {
            "task_id": task_id,
            "status": status_value,
            "files_deleted": 0,
            "bytes_reclaimed": 0,
            "categories": {},
            "deleted_paths": [],
        }

    def _persisted_cleanup_payload(task: dict[str, object]) -> dict[str, object]:
        payload = _cache_cleanup_snapshot(
            task_id=str(task["id"]),
            status_value=str(task["status"]),
        )
        result = task.get("result")
        if isinstance(result, dict):
            payload.update(result)
        payload.update(
            {
                "task_id": str(task["id"]),
                "status": str(task["status"]),
                "queued_at": task.get("created_at"),
                "started_at": task.get("started_at"),
                "finished_at": task.get("finished_at"),
                "error": task.get("error"),
            }
        )
        return payload

    @router.post("/diagnostics/cache-cleanup", response_model=None)
    async def cleanup_diagnostic_cache(
        client_request_id: str | None = None,
    ) -> dict[str, object] | Response:
        nonlocal cache_cleanup_task, cache_cleanup_state
        async with cache_cleanup_dispatch_lock:
            existing_task: dict[str, object] | None = None
            if client_request_id:
                client_request_id = client_request_id.strip()
                if len(client_request_id) > 128:
                    raise HTTPException(status_code=400, detail="client_request_id too long")
                existing_task = await database_executor.run(
                    repository.get_maintenance_task_by_request,
                    "cache_cleanup",
                    client_request_id,
                )
                if existing_task is not None:
                    existing_payload = _persisted_cleanup_payload(existing_task)
                    status_value = str(existing_task["status"])
                    if status_value in {"queued", "running"}:
                        return JSONResponse(
                            status_code=status.HTTP_202_ACCEPTED,
                            content=existing_payload,
                        )
                    if status_value == "completed":
                        return existing_payload
            if cache_cleanup_task is not None and not cache_cleanup_task.done():
                raise HTTPException(
                    status_code=409,
                    detail="缓存清理已在进行中，请等待当前清理完成后再刷新诊断。",
                )
            if client_request_id and existing_task is not None:
                task_id = str(existing_task["id"])
                await database_executor.run(
                    repository.update_maintenance_task,
                    task_id,
                    status="queued",
                )
            else:
                task_id = uuid4().hex
                await database_executor.run(
                    repository.create_maintenance_task,
                    task_id=task_id,
                    kind="cache_cleanup",
                    client_request_id=client_request_id,
                    request={"dry_run": False},
                )
            cache_cleanup_state = {
                **_cache_cleanup_snapshot(task_id=task_id, status_value="queued"),
                "queued_at": datetime.now(UTC).isoformat(),
            }
            cache_cleanup_task = asyncio.create_task(
                _run_cache_cleanup(task_id),
                name=f"cache-cleanup-{task_id}",
            )
            active_task = cache_cleanup_task
        try:
            # Small caches still complete synchronously, preserving the simple
            # response for callers/tests. Large trees return immediately with a
            # task ID instead of occupying the local service request for 60s.
            result = await asyncio.wait_for(
                asyncio.shield(active_task),
                timeout=0.35,
            )
            return result
        except TimeoutError:
            return JSONResponse(
                status_code=status.HTTP_202_ACCEPTED,
                content=dict(
                    cache_cleanup_state
                    or _cache_cleanup_snapshot(task_id=task_id, status_value="running")
                ),
            )

    @router.get("/diagnostics/cache-cleanup/preview")
    async def cache_cleanup_preview() -> dict[str, object]:
        jobs = await database_executor.run(repository.list_jobs)
        active_job_ids = {
            job.id
            for job in jobs
            if job.status
            not in {
                JobStatus.COMPLETED,
                JobStatus.RECOVERABLE_FAILED,
                JobStatus.FAILED,
                JobStatus.CANCELLED,
                JobStatus.INTERRUPTED,
                JobStatus.PAUSED,
            }
        }
        return await asyncio.to_thread(
            app_module._cleanup_disposable_cache,
            repository.database_path.parent,
            protected_job_ids=active_job_ids,
            dry_run=True,
        )

    @router.get("/diagnostics/cache-cleanup/{task_id}")
    async def cache_cleanup_status(task_id: str) -> dict[str, object]:
        try:
            task = await database_executor.run(repository.get_maintenance_task, task_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="缓存清理任务不存在") from exc
        return _persisted_cleanup_payload(task)

    async def _resume_interrupted_maintenance() -> None:
        nonlocal runtime_repair_task, runtime_repair_state
        nonlocal cache_cleanup_task, cache_cleanup_state
        interrupted = await database_executor.run(
            repository.list_maintenance_tasks,
            statuses=("interrupted",),
            limit=100,
        )
        latest_by_kind: dict[str, dict[str, object]] = {}
        for task in interrupted:
            latest_by_kind[str(task["kind"])] = task
        selected_ids = {str(task["id"]) for task in latest_by_kind.values()}
        for task in interrupted:
            if str(task["id"]) in selected_ids:
                continue
            await database_executor.run(
                repository.update_maintenance_task,
                str(task["id"]),
                status="cancelled",
                error="superseded by a newer interrupted maintenance task",
            )
        runtime_task = latest_by_kind.get("runtime_repair")
        if runtime_task is not None:
            options = RuntimeRepairPayload.model_validate(runtime_task.get("request") or {})
            task_id = str(runtime_task["id"])
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="queued",
            )
            runtime_repair_state = {
                "task_id": task_id,
                "status": "queued",
                "stage": "应用重启后自动继续字幕运行环境修复",
                "progress_messages": [],
                "resumed_after_restart": True,
            }
            runtime_repair_task = asyncio.create_task(
                _run_runtime_repair(task_id, options),
                name=f"runtime-repair-resumed-{task_id}",
            )
        cleanup_task = latest_by_kind.get("cache_cleanup")
        if cleanup_task is not None:
            task_id = str(cleanup_task["id"])
            await database_executor.run(
                repository.update_maintenance_task,
                task_id,
                status="queued",
            )
            cache_cleanup_state = {
                **_cache_cleanup_snapshot(task_id=task_id, status_value="queued"),
                "resumed_after_restart": True,
            }
            cache_cleanup_task = asyncio.create_task(
                _run_cache_cleanup(task_id),
                name=f"cache-cleanup-resumed-{task_id}",
            )

    async def _stop_maintenance_tasks() -> None:
        for task in (runtime_repair_task, cache_cleanup_task):
            if task is not None and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    lifecycle.add_startup(_resume_interrupted_maintenance)
    lifecycle.add_shutdown(_stop_maintenance_tasks)
    return router
