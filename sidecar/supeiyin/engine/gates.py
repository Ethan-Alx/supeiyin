from __future__ import annotations

import asyncio
import statistics
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class _EndpointHealthState:
    initial_limit: int
    current_limit: int
    active: int = 0
    consecutive_failures: int = 0
    successes: int = 0
    success_count: int = 0
    failures: int = 0
    blocked_until: float = 0.0
    last_error: str | None = None
    durations: deque[float] = field(default_factory=lambda: deque(maxlen=32))
    first_byte_durations: deque[float] = field(default_factory=lambda: deque(maxlen=32))
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)


class EndpointHealthRegistry:
    """Share a small adaptive request budget across jobs using one endpoint.

    The registry deliberately controls only retryable provider/network pressure.
    It never cancels an in-flight request and never changes completed chunks. This
    makes the behavior safe for REST jobs while preventing each job from making
    an independent concurrency decision against the same Azure endpoint.
    """

    def __init__(
        self,
        *,
        failure_threshold: int = 2,
        recovery_successes: int = 4,
        cooldown_seconds: float = 2.0,
        max_cooldown_seconds: float = 60.0,
    ) -> None:
        if failure_threshold < 1 or recovery_successes < 1:
            raise ValueError("health thresholds must be positive")
        self.failure_threshold = failure_threshold
        self.recovery_successes = recovery_successes
        self.cooldown_seconds = max(0.0, cooldown_seconds)
        self.max_cooldown_seconds = max(self.cooldown_seconds, max_cooldown_seconds)
        self._states: dict[str, _EndpointHealthState] = {}

    def _state(self, key: str, initial_limit: int) -> _EndpointHealthState:
        if initial_limit < 1:
            raise ValueError("endpoint concurrency limit must be positive")
        state = self._states.get(key)
        if state is None:
            state = _EndpointHealthState(initial_limit, initial_limit)
            self._states[key] = state
        elif initial_limit > state.initial_limit:
            # A later caller may know a higher ceiling, but never jump over a
            # health downgrade already observed for this endpoint.
            state.initial_limit = initial_limit
        return state

    @asynccontextmanager
    async def slot(self, key: str, initial_limit: int) -> AsyncIterator[None]:
        state = self._state(key, initial_limit)
        async with state.condition:
            while True:
                now = time.monotonic()
                if state.blocked_until > now:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(
                            state.condition.wait(),
                            timeout=state.blocked_until - now,
                        )
                    continue
                if state.active < state.current_limit:
                    state.active += 1
                    break
                await state.condition.wait()
        try:
            yield
        finally:
            async with state.condition:
                state.active -= 1
                state.condition.notify_all()

    @staticmethod
    def _notify_waiters(state: _EndpointHealthState) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _wake() -> None:
            async with state.condition:
                state.condition.notify_all()

        loop.create_task(_wake())

    def record_success(
        self,
        key: str,
        *,
        duration_seconds: float | None = None,
        first_byte_seconds: float | None = None,
    ) -> None:
        state = self._states.get(key)
        if state is None:
            return
        state.consecutive_failures = 0
        state.successes += 1
        state.success_count += 1
        state.last_error = None
        state.blocked_until = 0.0
        if duration_seconds is not None and duration_seconds >= 0:
            state.durations.append(float(duration_seconds))
        if first_byte_seconds is not None and first_byte_seconds >= 0:
            state.first_byte_durations.append(float(first_byte_seconds))
        if state.successes >= self.recovery_successes:
            state.current_limit = min(state.initial_limit, state.current_limit + 1)
            state.successes = 0
        self._notify_waiters(state)

    def record_failure(
        self,
        key: str,
        *,
        error: str,
        retry_after_seconds: float | None = None,
    ) -> None:
        state = self._states.get(key)
        if state is None:
            return
        state.consecutive_failures += 1
        state.failures += 1
        state.successes = 0
        state.last_error = error[:240]
        if state.consecutive_failures >= self.failure_threshold:
            state.current_limit = max(1, (state.current_limit + 1) // 2)
        exponent = max(0, state.consecutive_failures - self.failure_threshold)
        cooldown = min(self.max_cooldown_seconds, self.cooldown_seconds * (2**exponent))
        if retry_after_seconds is not None:
            cooldown = max(cooldown, min(self.max_cooldown_seconds, retry_after_seconds))
        state.blocked_until = max(state.blocked_until, time.monotonic() + cooldown)
        self._notify_waiters(state)

    def snapshot(self, key: str) -> dict[str, Any]:
        state = self._states.get(key)
        if state is None:
            return {
                "endpoint_key": key,
                "current_limit": None,
                "active_requests": 0,
                "success_rate": None,
                "p50_request_seconds": None,
                "p95_request_seconds": None,
                "p50_first_byte_seconds": None,
                "retry_after_until": None,
                "last_error": None,
            }
        total = state.success_count + state.failures
        now = time.monotonic()
        return {
            "endpoint_key": key,
            "current_limit": state.current_limit,
            "initial_limit": state.initial_limit,
            "active_requests": state.active,
            # `successes` is the recovery streak and is reset after an
            # adaptive increase. Use the monotonic counter for this metric.
            "success_rate": (state.success_count / total) if total else None,
            "p50_request_seconds": _percentile(state.durations, 0.50),
            "p95_request_seconds": _percentile(state.durations, 0.95),
            "p50_first_byte_seconds": _percentile(state.first_byte_durations, 0.50),
            "retry_after_until": state.blocked_until if state.blocked_until > now else None,
            "last_error": state.last_error,
        }


def _percentile(values: deque[float], fraction: float) -> float | None:
    if not values:
        return None
    if len(values) == 1:
        return float(values[0])
    index = max(0, min(98, round(fraction * 100) - 1))
    return float(statistics.quantiles(list(values), n=100, method="inclusive")[index])


class SchedulerGates:
    def __init__(
        self,
        *,
        global_jobs: int = 5,
        per_key_jobs: int = 5,
        per_key_requests: int = 5,
    ) -> None:
        if min(global_jobs, per_key_jobs, per_key_requests) < 1:
            raise ValueError("scheduler limits must be positive")
        self._global_jobs = asyncio.Semaphore(global_jobs)
        self._per_key_jobs_limit = per_key_jobs
        self._per_key_requests_limit = per_key_requests
        self._job_gates: dict[str, asyncio.Semaphore] = {}
        self._request_gates: dict[str, asyncio.Semaphore] = {}
        self._job_waiters: deque[tuple[object, str]] = deque()
        self.endpoint_health = EndpointHealthRegistry()

    @property
    def per_key_requests_limit(self) -> int:
        return self._per_key_requests_limit

    def _job_gate(self, key_id: str) -> asyncio.Semaphore:
        return self._job_gates.setdefault(
            key_id,
            asyncio.Semaphore(self._per_key_jobs_limit),
        )

    def _request_gate(self, key_id: str) -> asyncio.Semaphore:
        return self._request_gates.setdefault(
            key_id,
            asyncio.Semaphore(self._per_key_requests_limit),
        )

    @asynccontextmanager
    async def job_slot(
        self,
        key_id: str,
        *,
        observer: Callable[[str | None, int], Awaitable[None]] | None = None,
    ) -> AsyncIterator[None]:
        """Acquire a job slot while exposing a user-facing queue hint.

        The position is deliberately a hint: global and per-account gates can
        release independently.  It is nevertheless based on the real waiter
        deque rather than an invented UI counter.
        """

        key_gate = self._job_gate(key_id)
        token = object()
        waiting = self._global_jobs.locked() or key_gate.locked()
        global_acquired = False
        key_acquired = False
        if waiting:
            self._job_waiters.append((token, key_id))
            if observer is not None:
                gate = (
                    "account_job_limit"
                    if key_gate.locked() and not self._global_jobs.locked()
                    else "scheduler_job_slot"
                )
                await observer(gate, len(self._job_waiters))
        try:
            await key_gate.acquire()
            key_acquired = True
            await self._global_jobs.acquire()
            global_acquired = True
            if waiting:
                self._job_waiters = deque(
                    item for item in self._job_waiters if item[0] is not token
                )
            if observer is not None:
                await observer(None, 0)
            yield
        finally:
            if waiting:
                self._job_waiters = deque(
                    item for item in self._job_waiters if item[0] is not token
                )
            if global_acquired:
                self._global_jobs.release()
            if key_acquired:
                key_gate.release()

    @asynccontextmanager
    async def request_slot(self, key_id: str) -> AsyncIterator[None]:
        async with self._request_gate(key_id):
            yield


class ConnectionBudget:
    def __init__(self, total_connections: int) -> None:
        if total_connections < 1:
            raise ValueError("total_connections must be positive")
        self.total_connections = total_connections
        self._available = total_connections
        self._condition = asyncio.Condition()
        self._queue: deque[tuple[object, int]] = deque()

    async def _acquire(self, requested: int) -> int:
        granted = min(max(1, requested), self.total_connections)
        token = object()
        async with self._condition:
            self._queue.append((token, granted))
            try:
                await self._condition.wait_for(
                    lambda: self._queue[0][0] is token and self._available >= granted
                )
            except BaseException:
                self._queue = deque(item for item in self._queue if item[0] is not token)
                self._condition.notify_all()
                raise
            self._queue.popleft()
            self._available -= granted
            self._condition.notify_all()
        return granted

    async def _release(self, granted: int) -> None:
        async with self._condition:
            self._available += granted
            if self._available > self.total_connections:
                raise RuntimeError("connection budget released more than it acquired")
            self._condition.notify_all()

    @asynccontextmanager
    async def lease(self, requested: int) -> AsyncIterator[int]:
        granted = await self._acquire(requested)
        try:
            yield granted
        finally:
            await self._release(granted)
