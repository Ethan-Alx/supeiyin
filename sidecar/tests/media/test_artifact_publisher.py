import json
from pathlib import Path

import pytest

from supeiyin.domain.models import (
    Job,
    JobCreate,
    JobStatus,
    OutputFormat,
    TtsMode,
    VoiceSettings,
)
from supeiyin.media.publisher import ArtifactPublisher
from supeiyin.persistence.repository import Repository


def _stored_job(repository: Repository, tmp_path: Path) -> Job:
    job = Job.new(
        JobCreate(
            display_name="publication-recovery",
            mode=TtsMode.REST,
            language="en-US",
            account_id="account-1",
            region="southeastasia",
            voice=VoiceSettings(
                short_name="en-US-JennyNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=tmp_path / "story.txt",
            output_dir=tmp_path / "output",
        )
    )
    job.transition(JobStatus.QUEUED)
    return repository.create_job(job)


def test_publisher_recovers_a_verified_artifact_after_process_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_path = tmp_path / "jobs.db"
    repository = Repository(database_path)
    job = _stored_job(repository, tmp_path)
    prepared = tmp_path / "output" / ".story.part.mp3"
    destination = tmp_path / "output" / "story.mp3"
    prepared.parent.mkdir(parents=True)
    prepared.write_bytes(b"verified-audio")

    with monkeypatch.context() as context:
        context.setattr(
            "supeiyin.media.publisher.atomic_replace",
            lambda _source, _destination: (_ for _ in ()).throw(
                PermissionError("destination is locked")
            ),
        )
        with pytest.raises(PermissionError, match="destination is locked"):
            ArtifactPublisher(repository, retry_delays=()).publish(
                job_id=job.id,
                artifact_kind="audio",
                prepared_path=prepared,
                destination_path=destination,
                validator=lambda path: path.read_bytes(),
            )

    reopened = Repository(database_path)
    result = ArtifactPublisher(reopened).recover_pending()

    assert result["completed"] == 1
    assert result["destination_locked"] == 0
    assert result["failed"] == 0
    assert result["completed_job_ids"] == [job.id]
    assert destination.read_bytes() == b"verified-audio"
    assert not prepared.exists()
    publication = reopened.list_artifact_publications(job.id)[0]
    assert publication["state"] == "completed"


def test_publisher_recognizes_a_completed_replace_after_ledger_write_was_lost(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "jobs.db"
    repository = Repository(database_path)
    job = _stored_job(repository, tmp_path)
    prepared = tmp_path / "output" / ".story.part.srt"
    destination = tmp_path / "output" / "story.srt"
    prepared.parent.mkdir(parents=True)
    prepared.write_bytes(b"1\n00:00:00,000 --> 00:00:01,000\nHello\n")
    publication = repository.create_artifact_publication(
        publication_id="publication-crash-window",
        job_id=job.id,
        artifact_kind="subtitle",
        prepared_path=prepared,
        destination_path=destination,
        state="prepared",
        byte_size=prepared.stat().st_size,
        sha256=ArtifactPublisher.sha256(prepared),
    )
    prepared.replace(destination)

    reopened = Repository(database_path)
    result = ArtifactPublisher(reopened).recover_pending()

    assert result["completed"] == 1
    assert reopened.list_artifact_publications(job.id)[0]["id"] == publication["id"]
    assert reopened.list_artifact_publications(job.id)[0]["state"] == "completed"


def test_publisher_records_a_global_diagnostic_artifact_without_a_job(
    tmp_path: Path,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    prepared = tmp_path / "diagnostics" / ".support.publish.zip"
    destination = tmp_path / "diagnostics" / "support.zip"
    prepared.parent.mkdir(parents=True)
    prepared.write_bytes(b"diagnostic")

    ArtifactPublisher(repository).publish(
        job_id=None,
        artifact_kind="diagnostic_bundle",
        prepared_path=prepared,
        destination_path=destination,
        validator=lambda path: path.read_bytes(),
    )

    publications = repository.list_artifact_publications(None)
    assert len(publications) == 1
    assert publications[0]["job_id"] is None
    assert publications[0]["state"] == "completed"


def test_publisher_retries_a_transient_windows_destination_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = _stored_job(repository, tmp_path)
    prepared = tmp_path / "output" / ".audio.publish.mp3"
    destination = tmp_path / "output" / "audio.mp3"
    prepared.parent.mkdir(parents=True)
    prepared.write_bytes(b"verified-audio")
    original_replace = Path.replace
    attempts = 0
    delays: list[float] = []

    def flaky_replace(source: Path, target: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("antivirus scan still owns destination")
        original_replace(source, target)

    monkeypatch.setattr("supeiyin.media.publisher.atomic_replace", flaky_replace)
    publisher = ArtifactPublisher(
        repository,
        retry_delays=(0.01, 0.02, 0.03),
        sleeper=delays.append,
    )

    publisher.publish(
        job_id=job.id,
        artifact_kind="audio",
        prepared_path=prepared,
        destination_path=destination,
        validator=lambda path: path.read_bytes(),
    )

    assert attempts == 3
    assert delays == [0.01, 0.02]
    assert destination.read_bytes() == b"verified-audio"
    assert repository.list_artifact_publications(job.id)[0]["state"] == "completed"


def test_recovery_scans_every_publication_across_bounded_pages(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    for index in range(5):
        prepared = tmp_path / f".{index}.publish.bin"
        destination = tmp_path / f"{index}.bin"
        prepared.write_bytes(f"artifact-{index}".encode())
        repository.create_artifact_publication(
            publication_id=f"publication-{index}",
            job_id=None,
            artifact_kind="diagnostic_bundle",
            prepared_path=prepared,
            destination_path=destination,
            state="prepared",
            byte_size=prepared.stat().st_size,
            sha256=ArtifactPublisher.sha256(prepared),
        )

    report = ArtifactPublisher(repository).recover_pending(limit=2)

    assert report["completed"] == 5
    assert not repository.list_recoverable_artifact_publications(limit=10)
    assert [path.read_text() for path in sorted(tmp_path.glob("[0-9].bin"))] == [
        f"artifact-{index}" for index in range(5)
    ]


def test_staging_paths_are_unique_for_same_named_concurrent_jobs(tmp_path: Path) -> None:
    destination = tmp_path / "same-name.mp3"

    first = ArtifactPublisher.staging_path(destination)
    second = ArtifactPublisher.staging_path(destination)

    assert first != second
    assert first.parent == destination.parent
    assert second.parent == destination.parent


def test_different_jobs_do_not_overwrite_same_named_artifact(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    first_job = _stored_job(repository, tmp_path)
    second_job = _stored_job(repository, tmp_path)
    publisher = ArtifactPublisher(repository)
    requested = tmp_path / "output" / "same_full.mp3"
    first_prepared = publisher.staging_path(requested)
    second_prepared = publisher.staging_path(requested)
    first_prepared.parent.mkdir(parents=True, exist_ok=True)
    first_prepared.write_bytes(b"first")
    second_prepared.write_bytes(b"second")

    first_path = publisher.publish(
        job_id=first_job.id,
        artifact_kind="audio",
        prepared_path=first_prepared,
        destination_path=requested,
        validator=lambda path: path.read_bytes(),
    )
    second_path = publisher.publish(
        job_id=second_job.id,
        artifact_kind="audio",
        prepared_path=second_prepared,
        destination_path=requested,
        validator=lambda path: path.read_bytes(),
    )

    assert first_path == requested
    assert second_path != requested
    assert first_path.read_bytes() == b"first"
    assert second_path.read_bytes() == b"second"


def test_locked_destination_records_actionable_path_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = _stored_job(repository, tmp_path)
    destination = tmp_path / "output" / "locked.mp3"
    prepared = ArtifactPublisher.staging_path(destination)
    prepared.parent.mkdir(parents=True)
    prepared.write_bytes(b"audio")
    monkeypatch.setattr(
        "supeiyin.media.publisher.atomic_replace",
        lambda _source, _destination: (_ for _ in ()).throw(PermissionError("locked")),
    )
    monkeypatch.setattr(
        "supeiyin.media.publisher.windows_locking_processes",
        lambda _path: [
            {"pid": 4812, "application_name": "MusicPlayer", "restartable": True}
        ],
    )

    with pytest.raises(PermissionError):
        ArtifactPublisher(repository, retry_delays=()).publish(
            job_id=job.id,
            artifact_kind="audio",
            prepared_path=prepared,
            destination_path=destination,
            validator=lambda path: path.read_bytes(),
        )

    publication = repository.list_artifact_publications(job.id)[0]
    diagnostics = json.loads(str(publication["error_message"]))
    assert diagnostics["destination"] == str(destination)
    assert diagnostics["parent_writable"] is True
    assert diagnostics["locking_processes"] == [
        {"pid": 4812, "application_name": "MusicPlayer", "restartable": True}
    ]


def test_locked_publication_can_be_saved_to_a_different_directory(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    job = _stored_job(repository, tmp_path)
    prepared = tmp_path / "output" / ".locked.publish.mp3"
    prepared.parent.mkdir(parents=True)
    prepared.write_bytes(b"verified-audio")
    publication = repository.create_artifact_publication(
        publication_id="publication-save-as",
        job_id=job.id,
        artifact_kind="audio",
        prepared_path=prepared,
        destination_path=tmp_path / "output" / "locked.mp3",
        state="destination_locked",
        byte_size=prepared.stat().st_size,
        sha256=ArtifactPublisher.sha256(prepared),
    )

    saved = ArtifactPublisher(repository).recover_to(
        str(publication["id"]),
        tmp_path / "alternate" / "saved.mp3",
    )

    assert saved.read_bytes() == b"verified-audio"
    assert not prepared.exists()
    current = repository.get_artifact_publication(str(publication["id"]))
    assert current["state"] == "completed"
    assert current["destination_path"] == str(saved)


def test_locked_subtitle_cannot_replace_audio(tmp_path):
    from supeiyin.domain.models import InvalidTransition

    repo = Repository(tmp_path / "jobs.db")
    job = _stored_job(repo, tmp_path)
    audio = tmp_path / "track.wav"
    audio.write_bytes(b"completed audio")
    source = tmp_path / "locked.srt"
    source.write_bytes(b"verified subtitle")
    for kind, path, target, state in [
        ("audio", audio, audio, "completed"),
        ("subtitle", source, audio.with_suffix(".srt"), "destination_locked"),
    ]:
        repo.create_artifact_publication(
            publication_id=kind, job_id=job.id, artifact_kind=kind,
            prepared_path=path, destination_path=target, state=state,
            byte_size=path.stat().st_size, sha256=ArtifactPublisher.sha256(path),
        )
    publisher = ArtifactPublisher(repo)
    alias = tmp_path / "alias.srt"
    targets = [audio, source]
    try:
        alias.hardlink_to(audio)
    except PermissionError:
        pass  # Restricted Windows test environments may disallow hard links.
    else:
        targets.append(alias)
    for path in targets:
        with pytest.raises(InvalidTransition):
            publisher.recover_to("subtitle", path)
        assert audio.read_bytes() == b"completed audio"
        assert source.read_bytes() == b"verified subtitle"
        assert repo.get_artifact_publication("subtitle")["state"] == "destination_locked"
    saved = publisher.recover_to("subtitle", tmp_path / "alternate.srt")
    assert saved.read_bytes() == b"verified subtitle"
