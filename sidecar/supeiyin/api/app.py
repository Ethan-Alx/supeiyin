from __future__ import annotations

import secrets
import time
from collections.abc import Callable

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from supeiyin import __version__
from supeiyin.accounts.azure import VoiceCatalogClient
from supeiyin.accounts.credentials import CredentialStore
from supeiyin.accounts.voice_cache import VoiceCatalogCache
from supeiyin.alignment.runtime import AlignmentRuntimeManager, AlignmentRuntimeStatus
from supeiyin.api.context import AppContext
from supeiyin.api.lifecycle import LifecycleRegistry
from supeiyin.api.routers.accounts import build_accounts_router
from supeiyin.api.routers.diagnostics import build_diagnostics_router
from supeiyin.api.routers.jobs import build_jobs_router
from supeiyin.api.schemas import (
    ArtifactSaveAsPayload,
    CreateAccountPayload,
    CreateJobPayload,
    CreateSubtitleJobPayload,
    JobPreflightPayload,
    JobSubmitter,
    PreviewVoicePayload,
    QuotaPeriodResetPayload,
    RebuildSubtitlesPayload,
    RuntimeRepairPayload,
    SubtitleBundlePreviewPayload,
    UpdateAccountPayload,
    UsageAdjustmentPayload,
    VoicePayload,
    _check_existing_command,
    _csv_safe_row,
    _idempotent_job_id,
    _payload_fingerprint,
    _validate_azure_region,
)
from supeiyin.api.serializers import (
    _account_health_payload,
    _audio_artifact_status,
    _capabilities_for_job,
    _file_sha256,
    _is_cjk_language,
    _job_timing_metrics,
    _key_preview,
    _persist_inline_input,
    _serialize_account,
    _serialize_account_detail,
    _serialize_job,
    _serialize_job_async,
    _serialize_stage_attempt,
    _serialize_timing_candidate,
    _serialize_usage_summary,
    _should_block_long_cjk_rest,
    _summarize_subtitle_quality,
)
from supeiyin.api.system_probes import (
    _account_status_summary,
    _artifact_status_summary,
    _classify_runtime_repair_error,
    _cleanup_disposable_cache,
    _database_status,
    _default_preview_text,
    _disk_status,
    _gpu_status,
    _load_account_secret,
    _load_account_secret_sync,
    _load_job,
    _local_service_status,
    _recent_error_summary,
    _recent_log_paths,
    _resource_manifest_status,
    _runtime_benchmark_payload,
    _runtime_status_payload,
)
from supeiyin.config.feature_flags import FeatureFlagRegistry, feature_flags_path
from supeiyin.diagnostics.event_loop import EventLoopLagMonitor
from supeiyin.diagnostics.preflight import PreflightDiagnostics
from supeiyin.diagnostics.startup import StartupTimingRecorder
from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.engine.coordinator import JobCoordinator, StaleJobAggregateError
from supeiyin.engine.rest import RestSynthesizer
from supeiyin.media.audio import validate_audio
from supeiyin.persistence.executor import shared_database_executor
from supeiyin.persistence.repository import ConcurrentUpdateError, Repository

_PROCESS_STARTED_MONOTONIC = time.monotonic()

__all__ = [
    "AlignmentRuntimeManager",
    "AlignmentRuntimeStatus",
    "ArtifactSaveAsPayload",
    "CreateAccountPayload",
    "CreateJobPayload",
    "CreateSubtitleJobPayload",
    "JobPreflightPayload",
    "JobSubmitter",
    "PreviewVoicePayload",
    "QuotaPeriodResetPayload",
    "RebuildSubtitlesPayload",
    "RestSynthesizer",
    "RuntimeRepairPayload",
    "SubtitleBundlePreviewPayload",
    "UpdateAccountPayload",
    "UsageAdjustmentPayload",
    "VoicePayload",
    "create_app",
    "validate_audio",
]


def create_app(
    *,
    repository: Repository,
    session_token: str,
    credential_store: CredentialStore | None = None,
    voice_catalog_factory: Callable[[str, str], VoiceCatalogClient] | None = None,
    voice_catalog_cache: VoiceCatalogCache | None = None,
    job_manager: JobSubmitter | None = None,
    batch_capability_cache: BatchCapabilityCache | None = None,
    feature_flags: FeatureFlagRegistry | None = None,
    startup_timings: StartupTimingRecorder | None = None,
) -> FastAPI:
    if not session_token:
        raise ValueError("session_token cannot be empty")
    lifecycle = LifecycleRegistry()
    app = FastAPI(
        title="SuPeiYin Sidecar",
        version=__version__,
        lifespan=lifecycle.lifespan,
    )
    app.state.lifecycle = lifecycle
    database_executor = shared_database_executor()
    app.state.started_monotonic = _PROCESS_STARTED_MONOTONIC
    app_created_monotonic = time.perf_counter()
    job_coordinator = JobCoordinator(repository)

    @app.exception_handler(StaleJobAggregateError)
    @app.exception_handler(ConcurrentUpdateError)
    async def handle_stale_job_aggregate(
        _request: Request,
        exc: Exception,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc)},
        )

    repository.interrupt_active_maintenance_tasks()
    event_loop_lag = EventLoopLagMonitor()
    app.state.event_loop_lag = event_loop_lag
    lifecycle.add_startup(event_loop_lag.start)
    lifecycle.add_shutdown(event_loop_lag.stop)
    timing_recorder = startup_timings or StartupTimingRecorder()
    if startup_timings is None:
        with timing_recorder.measure("local_accounts_read"):
            repository.list_accounts()
    app.state.startup_timings = timing_recorder
    feature_flags = feature_flags or FeatureFlagRegistry(
        feature_flags_path(repository.database_path.parent)
    )
    app.state.feature_flags = feature_flags
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=(
            r"^(tauri|http|https)://"
            r"(localhost|127\.0\.0\.1|tauri\.localhost)"
            r"(:\d+)?$"
        ),
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["authorization", "content-type"],
        max_age=600,
    )
    credentials = credential_store or CredentialStore()
    preflight_diagnostics = PreflightDiagnostics(
        repository=repository,
        credential_store=credentials,
    )
    catalog_factory = voice_catalog_factory or (
        lambda api_key, region: VoiceCatalogClient(api_key, region)
    )
    catalog_cache = voice_catalog_cache or VoiceCatalogCache(
        repository.database_path.parent / "voice-catalog-cache.json"
    )

    @app.middleware("http")
    async def require_session_token(request: Request, call_next):
        if request.method == "OPTIONS" and request.headers.get("access-control-request-method"):
            return await call_next(request)
        authorization = request.headers.get("Authorization", "")
        if not secrets.compare_digest(authorization, f"Bearer {session_token}"):
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "invalid local session token"},
            )
        first_request = (
            request.url.path not in {"/health", "/health/ready"}
            and timing_recorder.claim_first_request()
        )
        if first_request:
            timing_recorder.record(
                "frontend_first_api_wait",
                (time.perf_counter() - app_created_monotonic) * 1000,
            )
        request_started = time.perf_counter()
        response = await call_next(request)
        if first_request:
            timing_recorder.record(
                "frontend_first_api_request",
                (time.perf_counter() - request_started) * 1000,
            )
        return response

    ctx = AppContext(
        app=app,
        repository=repository,
        database_executor=database_executor,
        lifecycle=lifecycle,
        job_coordinator=job_coordinator,
        job_manager=job_manager,
        credentials=credentials,
        preflight_diagnostics=preflight_diagnostics,
        catalog_factory=catalog_factory,
        catalog_cache=catalog_cache,
        batch_capability_cache=batch_capability_cache,
        feature_flags=feature_flags,
        event_loop_lag=event_loop_lag,
        timing_recorder=timing_recorder,
    )
    app.include_router(build_diagnostics_router(ctx))
    app.include_router(build_jobs_router(ctx))
    app.include_router(build_accounts_router(ctx))
    return app
