from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime

from supeiyin.domain.models import (
    Job,
    JobDesiredState,
    JobStatus,
    UserIntent,
)
from supeiyin.persistence.repository import ConcurrentUpdateError, Repository


class StaleJobAggregateError(RuntimeError):
    """A worker attempted to persist state based on an obsolete aggregate."""


class JobCoordinator:
    """Single write boundary for job, artifact, and user-intent state."""

    def __init__(self, repository: Repository) -> None:
        self.repository = repository

    def persist(
        self,
        job: Job,
        *,
        command_state: Mapping[str, object | None] | None = None,
    ) -> Job:
        current = self.repository.get_job(job.id)
        expected = job.persisted_revision
        if expected != current.revision:
            raise StaleJobAggregateError(
                f"job {job.id} is stale (loaded {expected}, current {current.revision})"
            )
        previous_status = current.status
        prev_revision = job.revision
        prev_updated_at = job.updated_at
        if job.revision <= expected:
            job.revision += 1
            job.updated_at = datetime.now(UTC)
        try:
            self.repository.commit_job_aggregate(
                job,
                expected_revision=expected,
                previous_status=previous_status,
                command_state=command_state,
            )
        except ConcurrentUpdateError as exc:
            job.revision = prev_revision
            job.updated_at = prev_updated_at
            raise StaleJobAggregateError(str(exc)) from exc
        except BaseException:
            job.revision = prev_revision
            job.updated_at = prev_updated_at
            raise
        return job

    def update_command(
        self,
        job_id: str,
        **command_state: object | None,
    ) -> None:
        """Route command-only queue observations through the domain boundary."""

        self.repository.update_job_command_state(job_id, **command_state)

    def transition(self, job: Job, target: JobStatus) -> Job:
        job.transition(target)
        return self.persist(job)

    def set_user_intent(
        self,
        job_id: str,
        desired_state: JobDesiredState,
    ) -> UserIntent:
        job = self.repository.get_job(job_id)
        job.desired_state = desired_state
        self.persist(job)
        return self.repository.get_user_intent(job_id)

class CoordinatedRepository:
    """Repository view that routes aggregate writes through JobCoordinator."""

    _FORBIDDEN_AGGREGATE_WRITES = frozenset(
        {
            "commit_job_aggregate",
            "save_audio_artifact",
            "save_subtitle_artifact",
            "save_user_intent",
        }
    )

    def __init__(
        self,
        repository: Repository,
        coordinator: JobCoordinator | None = None,
    ) -> None:
        self._repository = repository
        self._coordinator = coordinator or JobCoordinator(repository)

    @property
    def base_repository(self) -> Repository:
        return self._repository

    def save_job(
        self,
        job: Job,
        *,
        expected_revision: int | None = None,
        command_state: Mapping[str, object | None] | None = None,
    ) -> None:
        if expected_revision is not None and int(expected_revision) != int(
            job.persisted_revision
        ):
            raise ValueError(
                "expected_revision must match the aggregate persisted revision"
            )
        self._coordinator.persist(job, command_state=command_state)

    def update_job_command_state(self, job_id: str, **command_state: object | None) -> None:
        self._coordinator.update_command(job_id, **command_state)

    def __getattr__(self, name: str):
        if name in self._FORBIDDEN_AGGREGATE_WRITES:
            raise AttributeError(
                f"{name} is an aggregate write; use JobCoordinator instead"
            )
        return getattr(self._repository, name)
