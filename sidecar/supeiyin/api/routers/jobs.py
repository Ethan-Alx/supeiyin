from __future__ import annotations

import asyncio
import sqlite3
import zipfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Response, status

from supeiyin.api.context import AppContext
from supeiyin.api.schemas import (
    ArtifactSaveAsPayload,
    CreateJobPayload,
    CreateSubtitleJobPayload,
    JobPreflightPayload,
    RebuildSubtitlesPayload,
    SubtitleBundlePreviewPayload,
    _check_existing_command,
    _idempotent_job_id,
    _payload_fingerprint,
)
from supeiyin.api.serializers import (
    _is_cjk_language,
    _persist_inline_input,
    _serialize_job,
    _serialize_job_async,
    _serialize_stage_attempt,
    _serialize_timing_candidate,
    _should_block_long_cjk_rest,
)
from supeiyin.api.system_probes import _load_job
from supeiyin.diagnostics.preflight import PreflightRequest
from supeiyin.domain.models import (
    InvalidTransition,
    Job,
    JobCreate,
    JobStatus,
    OutputFormat,
    SubtitleStatus,
    TtsMode,
    VoiceSettings,
)
from supeiyin.domain.voice_capabilities import voice_capabilities
from supeiyin.subtitles.bundle_import import load_bundle_entry_async, preview_bundle_async
from supeiyin.subtitles.pipeline import SubtitlePipeline


def build_jobs_router(ctx: AppContext) -> APIRouter:
    router = APIRouter()
    repository = ctx.repository
    database_executor = ctx.database_executor
    job_coordinator = ctx.job_coordinator
    job_manager = ctx.job_manager
    preflight_diagnostics = ctx.preflight_diagnostics
    batch_capability_cache = ctx.batch_capability_cache
    feature_flags = ctx.feature_flags

    async def commit_and_dispatch(job, scope, payload, fingerprint, inline_path):
        # A cancelled HTTP waiter must never undo a committed worker-thread write.
        # Keep dispatch on the owner loop, outside the rollback cleanup block.
        try:
            await database_executor.run(
                repository.create_job,
                job,
                command_scope=scope if payload.client_request_id else None,
                client_request_id=payload.client_request_id,
                payload_fingerprint=fingerprint if payload.client_request_id else None,
            )
        except Exception:
            if inline_path:
                inline_path.unlink(missing_ok=True)
            raise
        if job_manager is not None:
            if scope == "synthesis":
                job_manager.submit(job.id)
            else:
                job_manager.prepare_subtitle_import(job.id)

    async def accept(job, scope, payload, fingerprint, inline_path):
        task = asyncio.create_task(
            commit_and_dispatch(job, scope, payload, fingerprint, inline_path)
        )
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Also drain short-lived pipe event loops before they shut down.
            with CancelScope(shield=True):
                await asyncio.shield(asyncio.gather(task, return_exceptions=True))
            raise

    @router.post("/capabilities/batch/clear")
    async def clear_batch_capability_cache() -> dict[str, object]:
        if batch_capability_cache is not None:
            batch_capability_cache.clear()
        return {"cleared": True}

    @router.post("/jobs/preflight")
    async def job_preflight(payload: JobPreflightPayload) -> dict[str, object]:
        request = PreflightRequest(
            language=payload.language,
            input_path=payload.input_path,
            input_text=payload.input_text,
            account_id=payload.account_id,
            voice_short_name=payload.voice.short_name if payload.voice is not None else None,
            output_format=payload.voice.output_format if payload.voice is not None else None,
            mode=payload.mode,
            output_dir=payload.output_dir,
            task_name=payload.task_name,
            subtitle_requested=payload.subtitle_requested,
        )
        try:
            return await asyncio.to_thread(preflight_diagnostics.inspect, request)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @router.get("/job-requests/lookup")
    async def lookup_job_request(
        scope: str,
        client_request_id: str,
    ) -> dict[str, object]:
        if scope not in {"synthesis", "subtitle"}:
            raise HTTPException(status_code=422, detail="unsupported job request scope")
        job_id = _idempotent_job_id(scope, client_request_id)
        if job_id is None:
            return {"found": False, "job": None}
        try:
            job = await database_executor.run(repository.get_job, job_id)
        except KeyError:
            return {"found": False, "job": None}
        return {
            "found": True,
            "job": await _serialize_job_async(
                job,
                repository,
                batch_capability_cache,
                include_chunks=False,
                include_quality=False,
            ),
        }

    @router.post("/jobs", status_code=status.HTTP_201_CREATED)
    async def create_job(payload: CreateJobPayload) -> dict[str, object]:
        payload_fingerprint = _payload_fingerprint(payload)
        idempotent_job_id = _idempotent_job_id(
            "synthesis",
            payload.client_request_id,
        )
        if idempotent_job_id is not None:
            existing_by_command = await database_executor.run(
                _check_existing_command,
                repository,
                scope="synthesis",
                client_request_id=payload.client_request_id,
                payload_fingerprint=payload_fingerprint,
            )
            if existing_by_command is not None:
                return await _serialize_job_async(
                    existing_by_command,
                    repository,
                    batch_capability_cache,
                    include_chunks=False,
                    include_quality=False,
                )
            try:
                existing_job = await database_executor.run(
                    repository.get_job,
                    idempotent_job_id,
                )
            except KeyError:
                pass
            else:
                return await _serialize_job_async(
                    existing_job,
                    repository,
                    batch_capability_cache,
                    include_chunks=False,
                    include_quality=False,
                )
        capabilities = voice_capabilities(payload.voice.short_name)
        try:
            account = await database_executor.run(repository.get_account, payload.account_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="account not found") from exc
        if not account.enabled:
            raise HTTPException(
                status_code=422,
                detail="当前 Azure 账号已停用；请启用账号或切换其他账号后再提交任务。",
            )
        account_scope = account.credential_id
        effective_region = account.region
        if batch_capability_cache is not None:
            cached = batch_capability_cache.lookup(
                effective_region,
                payload.voice.short_name,
                payload.voice.output_format.value,
                account_scope=account_scope,
            )
            if cached and cached.state == "unsupported":
                capabilities = replace(
                    capabilities,
                    supports_batch=False,
                    batch_state="unsupported",
                    batch_warning=cached.reason,
                )
            elif cached and cached.state == "auth_failed":
                capabilities = replace(
                    capabilities,
                    supports_batch=False,
                    batch_state="auth_failed",
                    batch_warning=cached.reason,
                )
            elif cached and cached.state in {
                "supported",
                "live_supported",
                "static_supported",
            }:
                capabilities = replace(
                    capabilities,
                    supports_batch=True,
                    recommended_mode="batch",
                    batch_state="live_supported" if cached.state == "supported" else cached.state,
                    batch_warning=cached.reason,
                )
        if (
            payload.mode == TtsMode.REST
            and _is_cjk_language(payload.language)
            and payload.input_text is not None
            and payload.input_text.strip()
        ):
            validation_text = payload.input_text
            if _should_block_long_cjk_rest(
                payload=payload,
                text=validation_text,
                capabilities=capabilities,
            ):
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "中文长文当前账号和音色已验证支持 Batch。REST 长连接更容易在 "
                        "10MB 左右断流并反复重试，请切换 Batch 后提交；如果 Batch "
                        "明确不支持该组合，请改用 REST、其他音色或其他账号。"
                    ),
                )
        if payload.mode == TtsMode.BATCH and not capabilities.supports_batch:
            if capabilities.batch_state == "auth_failed":
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "Current key/region cannot access the Azure Batch endpoint; "
                        "REST and voice-list endpoints may still work. Switch to REST or "
                        "use another account/region for Batch."
                    ),
                )
            if capabilities.voice_family.startswith("MAI-Voice"):
                detail = (
                    f"{capabilities.voice_family} 音色的 Batch 支持取决于当前区域和音色；"
                    "请切换 REST 或更换已验证的普通 Neural 音色。"
                )
            else:
                detail = (
                    f"{capabilities.voice_family} 音色仅支持实时 REST；"
                    "请切换 REST 或更换普通 Neural 音色。"
                )
            raise HTTPException(
                status_code=422,
                detail=detail,
            )
        voice = VoiceSettings(
            short_name=payload.voice.short_name,
            output_format=payload.voice.output_format,
            rate=payload.voice.rate,
            pitch_hz=payload.voice.pitch_hz,
            volume=payload.voice.volume,
            style=payload.voice.style,
            style_degree=payload.voice.style_degree,
        )
        inline_input_path: Path | None = None
        subtitle_source_path: Path | None = None
        if payload.input_text is not None and payload.input_text.strip():
            inline_input_path = await database_executor.run(
                _persist_inline_input,
                repository,
                display_name=payload.display_name,
                text=payload.input_text,
            )
            input_path = inline_input_path
        elif payload.input_path is not None:
            input_path = payload.input_path
        else:
            raise HTTPException(
                status_code=422,
                detail="请选择稿件文件或粘贴文稿正文。",
            )
        job = Job.new(
            JobCreate(
                display_name=payload.display_name,
                mode=payload.mode,
                language=payload.language,
                account_id=payload.account_id,
                region=effective_region,
                voice=voice,
                input_path=input_path,
                output_dir=payload.output_dir,
                subtitle_source_path=subtitle_source_path,
                subtitle_requested=payload.subtitle_requested,
            )
        )
        if idempotent_job_id is not None:
            job.id = idempotent_job_id
        job.transition(JobStatus.QUEUED)
        try:
            await accept(job, "synthesis", payload, payload_fingerprint, inline_input_path)
        except sqlite3.IntegrityError as exc:
            if idempotent_job_id is None:
                raise
            existing_job = await database_executor.run(
                _check_existing_command,
                repository,
                scope="synthesis",
                client_request_id=payload.client_request_id,
                payload_fingerprint=payload_fingerprint,
            )
            if existing_job is None:
                raise HTTPException(
                    status_code=409,
                    detail="提交请求发生幂等冲突，但关联记录不可读，请先刷新任务列表。",
                ) from exc
            return await _serialize_job_async(
                existing_job,
                repository,
                batch_capability_cache,
                include_chunks=False,
                include_quality=False,
            )
        return await _serialize_job_async(
            job,
            repository,
            batch_capability_cache,
            include_chunks=False,
            include_quality=False,
        )

    @router.post("/subtitle-imports/preview")
    async def preview_subtitle_bundle(payload: SubtitleBundlePreviewPayload) -> dict[str, object]:
        try:
            return await preview_bundle_async(
                payload.bundle_path,
                input_path=payload.input_path,
                input_text=payload.input_text,
            )
        except (OSError, ValueError, zipfile.BadZipFile) as exc:
            raise HTTPException(status_code=422, detail=str(exc)[:500]) from exc

    @router.post("/subtitle-jobs", status_code=status.HTTP_201_CREATED)
    async def create_subtitle_job(payload: CreateSubtitleJobPayload) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        payload_fingerprint = _payload_fingerprint(payload)
        idempotent_job_id = _idempotent_job_id(
            "subtitle",
            payload.client_request_id,
        )
        if idempotent_job_id is not None:
            existing_by_command = await database_executor.run(
                _check_existing_command,
                repository,
                scope="subtitle",
                client_request_id=payload.client_request_id,
                payload_fingerprint=payload_fingerprint,
            )
            if existing_by_command is not None:
                return await _serialize_job_async(
                    existing_by_command,
                    repository,
                    batch_capability_cache,
                )
            try:
                existing_job = await database_executor.run(
                    repository.get_job,
                    idempotent_job_id,
                )
            except KeyError:
                pass
            else:
                return await _serialize_job_async(
                    existing_job,
                    repository,
                    batch_capability_cache,
                )
        bundle_entry = None
        if payload.timing_bundle_path is not None:
            if payload.audio_path is not None or payload.bundle_entry_id is None:
                raise HTTPException(
                    status_code=422, detail="结果包导入需选择一项，且不能同时指定外部音频"
                )
            try:
                bundle_entry = await load_bundle_entry_async(
                    payload.timing_bundle_path, payload.bundle_entry_id,
                    expected_fingerprint=payload.bundle_fingerprint,
                    input_path=payload.input_path, input_text=payload.input_text,
                )
            except (OSError, ValueError, zipfile.BadZipFile) as exc:
                raise HTTPException(status_code=422, detail=str(exc)[:500]) from exc
            audio_path = Path(bundle_entry["_local_audio_path"] or bundle_entry["audio_name"])
        else:
            if (
                payload.audio_path is None
                or payload.bundle_entry_id is not None
                or payload.bundle_fingerprint is not None
            ):
                raise HTTPException(status_code=422, detail="请选择音频文件或有效结果包")
            audio_path = Path(payload.audio_path)
        if bundle_entry is None and not audio_path.is_file():
            raise HTTPException(status_code=422, detail=f"音频文件不存在：{audio_path}")
        output_dir = Path(payload.output_dir)
        inline_input_path: Path | None = None
        input_text = (
            bundle_entry["_source_text"] if bundle_entry is not None else payload.input_text
        )
        if input_text is not None and input_text.strip():
            inline_input_path = await database_executor.run(
                _persist_inline_input,
                repository,
                display_name=payload.display_name,
                text=input_text,
            )
            input_path = inline_input_path
        elif payload.input_path is not None:
            input_path = payload.input_path
            if not input_path.is_file():
                raise HTTPException(status_code=422, detail=f"稿件文件不存在：{input_path}")
        else:
            raise HTTPException(status_code=422, detail="请选择稿件文件或粘贴文稿正文。")
        extension = audio_path.suffix.lower()
        output_format = (
            OutputFormat.WAV_24K_16BIT_MONO if extension == ".wav" else OutputFormat.MP3_24K_160K
        )
        voice = VoiceSettings(
            short_name="local-subtitle-only",
            output_format=output_format,
        )
        job = Job.new(
            JobCreate(
                display_name=payload.display_name,
                mode=TtsMode.REST,
                language=payload.language,
                account_id="local-subtitle",
                region="local",
                voice=voice,
                input_path=input_path,
                output_dir=output_dir,
                subtitle_source_path=input_path,
                subtitle_requested=True,
            )
        )
        if idempotent_job_id is not None:
            job.id = idempotent_job_id
        if bundle_entry is not None and bundle_entry["_local_audio_path"] is None:
            jobs_root = Path(
                getattr(job_manager, "jobs_root", repository.database_path.parent / "jobs")
            )
            audio_path = jobs_root / job.id / ("imported-audio" + extension)
        job.status = JobStatus.COMPLETED
        job.total_chunks = 0
        job.completed_chunks = 0
        job.failed_chunks = 0
        job.input_snapshot_path = input_path
        job.input_sha256 = None
        job.input_characters = len(input_text) if input_text is not None else 0
        job.merged_path = audio_path
        job.srt_path = None
        job.subtitle_source = None
        job.subtitle_status = SubtitleStatus.PENDING
        job.subtitle_pipeline_version = SubtitlePipeline.version
        job.subtitle_timing_source = None
        job.subtitle_quality = {"timing_bundle": {
            "bundle_path": str(payload.timing_bundle_path), "entry_id": payload.bundle_entry_id,
            "fingerprint": bundle_entry["fingerprint"],
            "source_origin": bundle_entry["source_origin"],
            "audio_name": bundle_entry["audio_name"],
            "source_sha256": bundle_entry["source_sha256"],
            "audio_sha256": bundle_entry["audio_sha256"], "word_count": bundle_entry["word_count"],
            "usable_word_count": bundle_entry["usable_word_count"],
            "sentence_count": bundle_entry["sentence_count"],
        }} if bundle_entry is not None else None
        job.error_code = None
        job.error_message = None
        job.revision += 1
        job.updated_at = datetime.now(UTC)
        try:
            await accept(job, "subtitle", payload, payload_fingerprint, inline_input_path)
        except sqlite3.IntegrityError as exc:
            if idempotent_job_id is None:
                raise
            existing_job = await database_executor.run(
                _check_existing_command,
                repository,
                scope="subtitle",
                client_request_id=payload.client_request_id,
                payload_fingerprint=payload_fingerprint,
            )
            if existing_job is None:
                raise HTTPException(
                    status_code=409,
                    detail="提交请求发生幂等冲突，但关联记录不可读，请先刷新任务列表。",
                ) from exc
            return await _serialize_job_async(
                existing_job,
                repository,
                batch_capability_cache,
            )
        return await _serialize_job_async(
            repository.get_job(job.id),
            repository,
            batch_capability_cache,
        )

    @router.get("/jobs")
    async def list_jobs(summary: bool = False) -> list[dict[str, object]]:
        def build_response() -> list[dict[str, object]]:
            jobs = repository.list_jobs()
            commands = repository.list_job_commands(job.id for job in jobs)
            summary_contexts = repository.load_job_summary_context(jobs)
            return [
                _serialize_job(
                    job,
                    repository,
                    batch_capability_cache,
                    include_chunks=not summary,
                    include_quality=not summary,
                    command=commands.get(job.id),
                    command_loaded=True,
                    summary_context=summary_contexts[job.id],
                    feature_flags=feature_flags,
                )
                for job in jobs
            ]

        return await database_executor.run(build_response)

    @router.get("/jobs-page")
    async def list_jobs_page(
        summary: bool = True,
        page: int = 1,
        page_size: int = 80,
        status_filter: str = "all",
        query: str = "",
    ) -> dict[str, object]:
        def build_response() -> dict[str, object]:
            result = repository.list_jobs_page(
                page=page,
                page_size=page_size,
                status_filter=status_filter,
                query=query,
                active_first=True,
            )
            commands = repository.list_job_commands(job.id for job in result["items"])
            summary_contexts = repository.load_job_summary_context(result["items"])
            return {
                "schema_version": 2,
                "page": result["page"],
                "page_size": result["page_size"],
                "total": result["total"],
                "running_count": result["running_count"],
                "queued_count": result["queued_count"],
                "all_count": result["all_count"],
                "items": [
                    _serialize_job(
                        job,
                        repository,
                        batch_capability_cache,
                        include_chunks=not summary,
                        include_quality=not summary,
                        command=commands.get(job.id),
                        command_loaded=True,
                        summary_context=summary_contexts[job.id],
                        feature_flags=feature_flags,
                    )
                    for job in result["items"]
                ],
            }

        return await database_executor.run(build_response)

    @router.get("/jobs/{job_id}/stage-events")
    async def list_job_stage_events(
        job_id: str,
        limit: int = 200,
    ) -> dict[str, object]:
        def build_response() -> dict[str, object]:
            _load_job(repository, job_id)
            return {
                "schema_version": 2,
                "job_id": job_id,
                "items": [
                    _serialize_stage_attempt(stage_attempt)
                    for stage_attempt in repository.list_stage_attempts(
                        job_id,
                        limit=limit,
                    )
                ],
            }

        return await database_executor.run(build_response)

    @router.get("/jobs/{job_id}/timing-candidates")
    async def list_job_timing_candidates(
        job_id: str,
        limit: int = 200,
    ) -> dict[str, object]:
        def build_response() -> dict[str, object]:
            _load_job(repository, job_id)
            return {
                "schema_version": 2,
                "job_id": job_id,
                "items": [
                    _serialize_timing_candidate(candidate)
                    for candidate in repository.list_timing_candidates(
                        job_id,
                        limit=limit,
                    )
                ],
            }

        return await database_executor.run(build_response)

    @router.get("/jobs/{job_id}")
    async def get_job(job_id: str) -> dict[str, object]:
        return await database_executor.run(
            lambda: _serialize_job(
                _load_job(repository, job_id),
                repository,
                batch_capability_cache,
            )
        )

    @router.post("/jobs/{job_id}/pause")
    async def pause_job(job_id: str) -> dict[str, object]:
        if job_manager is not None:
            try:
                return await _serialize_job_async(
                    job_manager.pause(job_id),
                    repository,
                    batch_capability_cache,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail="job not found") from exc
            except InvalidTransition as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        job = await asyncio.to_thread(_load_job, repository, job_id)
        try:
            target = JobStatus.PAUSING if job.status == JobStatus.RUNNING else JobStatus.PAUSED
            job.transition(target)
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await database_executor.run(job_coordinator.persist, job)
        return await _serialize_job_async(job, repository, batch_capability_cache)

    @router.post("/jobs/{job_id}/resume")
    async def resume_job(job_id: str) -> dict[str, object]:
        if job_manager is not None:
            try:
                return await _serialize_job_async(
                    job_manager.resume(job_id),
                    repository,
                    batch_capability_cache,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail="job not found") from exc
            except InvalidTransition as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        job = await asyncio.to_thread(_load_job, repository, job_id)
        try:
            job.transition(JobStatus.QUEUED)
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        await database_executor.run(job_coordinator.persist, job)
        return await _serialize_job_async(job, repository, batch_capability_cache)

    @router.post("/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        try:
            return await _serialize_job_async(
                job_manager.cancel(job_id),
                repository,
                batch_capability_cache,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/jobs/{job_id}/retry")
    async def retry_job(job_id: str) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        try:
            return await _serialize_job_async(
                job_manager.retry(job_id),
                repository,
                batch_capability_cache,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/jobs/{job_id}/recover-missing")
    async def recover_missing_job(job_id: str) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        try:
            return await _serialize_job_async(
                job_manager.recover_missing(job_id),
                repository,
                batch_capability_cache,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/jobs/{job_id}/artifacts/save-as")
    async def save_locked_artifact_as(
        job_id: str,
        payload: ArtifactSaveAsPayload,
    ) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        try:
            return await _serialize_job_async(
                await asyncio.to_thread(
                    job_manager.save_locked_artifact_as, job_id, payload.destination_path
                ),
                repository,
                batch_capability_cache,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/jobs/{job_id}/subtitles")
    async def rebuild_subtitles(
        job_id: str,
        payload: RebuildSubtitlesPayload | None = None,
    ) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        options = payload or RebuildSubtitlesPayload()
        try:
            async_rebuild = getattr(job_manager, "rebuild_subtitles_async", None)
            kwargs = dict(
                force_local=options.force_local,
                clear_cache=options.clear_cache,
                low_confidence_only=options.low_confidence_only,
                relayout_only=options.relayout_only,
            )
            job = (
                await async_rebuild(job_id, **kwargs)
                if callable(async_rebuild)
                else job_manager.rebuild_subtitles(job_id, **kwargs)
            )
            return await _serialize_job_async(
                job,
                repository,
                batch_capability_cache,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/jobs/{job_id}/subtitles/recovery-plan")
    async def preview_subtitle_recovery(
        job_id: str,
        payload: RebuildSubtitlesPayload | None = None,
    ) -> dict[str, object]:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        options = payload or RebuildSubtitlesPayload()
        try:
            async_preview = getattr(job_manager, "preview_subtitle_recovery_async", None)
            if callable(async_preview):
                return await async_preview(
                    job_id,
                    force_local=options.force_local,
                    clear_cache=options.clear_cache,
                    low_confidence_only=options.low_confidence_only,
                    relayout_only=options.relayout_only,
                )
            return await database_executor.run(
                job_manager.preview_subtitle_recovery,
                job_id,
                force_local=options.force_local,
                clear_cache=options.clear_cache,
                low_confidence_only=options.low_confidence_only,
                relayout_only=options.relayout_only,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
    async def delete_job(job_id: str) -> Response:
        if job_manager is None:
            raise HTTPException(status_code=503, detail="job manager is unavailable")
        try:
            delete_async = getattr(job_manager, "delete_async", None)
            if delete_async:
                await delete_async(job_id)
            else:
                job_manager.delete(job_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="job not found") from exc
        except InvalidTransition as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    return router
