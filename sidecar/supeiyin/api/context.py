from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI

from supeiyin.accounts.azure import VoiceCatalogClient
from supeiyin.accounts.credentials import CredentialStore
from supeiyin.accounts.voice_cache import VoiceCatalogCache
from supeiyin.api.lifecycle import LifecycleRegistry
from supeiyin.api.schemas import JobSubmitter
from supeiyin.config.feature_flags import FeatureFlagRegistry
from supeiyin.diagnostics.event_loop import EventLoopLagMonitor
from supeiyin.diagnostics.preflight import PreflightDiagnostics
from supeiyin.diagnostics.startup import StartupTimingRecorder
from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.engine.coordinator import JobCoordinator
from supeiyin.persistence.executor import DatabaseExecutor
from supeiyin.persistence.repository import Repository


@dataclass
class AppContext:
    app: FastAPI
    repository: Repository
    database_executor: DatabaseExecutor
    lifecycle: LifecycleRegistry
    job_coordinator: JobCoordinator
    job_manager: JobSubmitter | None
    credentials: CredentialStore
    preflight_diagnostics: PreflightDiagnostics
    catalog_factory: Callable[[str, str], VoiceCatalogClient]
    catalog_cache: VoiceCatalogCache
    batch_capability_cache: BatchCapabilityCache | None
    feature_flags: FeatureFlagRegistry
    event_loop_lag: EventLoopLagMonitor
    timing_recorder: StartupTimingRecorder
    account_create_lock: threading.Lock = field(default_factory=threading.Lock)
    cache_cleanup_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cache_cleanup_dispatch_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cache_cleanup_task: asyncio.Task[dict[str, object]] | None = None
    cache_cleanup_state: dict[str, object] | None = None
    runtime_repair_dispatch_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    runtime_repair_task: asyncio.Task[dict[str, object]] | None = None
    runtime_repair_state: dict[str, object] | None = None
    extra: dict[str, Any] = field(default_factory=dict)
