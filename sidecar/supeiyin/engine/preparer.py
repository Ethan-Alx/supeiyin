from __future__ import annotations

import hashlib
import json
from pathlib import Path

from supeiyin.config.feature_flags import FeatureFlagRegistry
from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.domain.models import Chunk, Job, JobStatus, TtsMode
from supeiyin.domain.voice_capabilities import voice_capabilities
from supeiyin.engine.coordinator import CoordinatedRepository, JobCoordinator
from supeiyin.media.atomic import atomic_replace
from supeiyin.persistence.repository import Repository
from supeiyin.text.ingest import SnapshotResult, snapshot_document
from supeiyin.text.language_service import default_language_service
from supeiyin.text.source_document import SourceDocument
from supeiyin.text.splitter import SplitProfile, split_text


class JobPreparer:
    def __init__(
        self,
        repository: Repository,
        jobs_root: Path,
        *,
        coordinator: JobCoordinator | None = None,
        feature_flags: FeatureFlagRegistry | None = None,
        batch_capability_cache: BatchCapabilityCache | None = None,
    ) -> None:
        self.coordinator = coordinator or JobCoordinator(repository)
        self.repository = CoordinatedRepository(repository, self.coordinator)
        self.jobs_root = Path(jobs_root)
        self.feature_flags = feature_flags or FeatureFlagRegistry()
        self.batch_capability_cache = batch_capability_cache

    def prepare(self, job_id: str) -> Job:
        job = self.repository.get_job(job_id)
        existing_chunks = self.repository.list_chunks(job_id)
        job_dir = self.jobs_root / job.id
        snapshot_path = (
            Path(job.input_snapshot_path) if job.input_snapshot_path and job.input_sha256
            else job_dir / "input.txt"
        )
        try:
            metadata = self.repository.get_source_document_metadata(job.id)
        except KeyError:
            metadata = {}
        expected_hashes = {
            value for value in (job.input_sha256, metadata.get("raw_sha256")) if value
        }
        if existing_chunks and not snapshot_path.exists() and not expected_hashes:
            # Legacy chunk-only jobs have no recoverable original snapshot.
            # Preserve their existing chunks; never replace them from an external file.
            return job
        if snapshot_path.exists() or expected_hashes:
            data = snapshot_path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            if expected_hashes and expected_hashes != {digest}:
                raise ValueError("preparation source snapshot identity mismatch")
            snapshot = SnapshotResult(snapshot_path, digest, len(data.decode("utf-8")))
        else:
            snapshot = snapshot_document(job.input_path, snapshot_path)
        if existing_chunks and job.input_snapshot_path and job.input_sha256:
            return job
        if job.status == JobStatus.QUEUED:
            job.transition(JobStatus.PREPARING)
        text = snapshot.path.read_text(encoding="utf-8")
        if not existing_chunks:
            self._enforce_deferred_mode_policy(job, text)
        source_document = SourceDocument.from_text(
            text,
            language=job.language,
            document_id=f"source_{job.id}",
        )
        boundary_graph = default_language_service.analyze(
            source_document.speech_text,
            job.language,
        )
        speech_text = source_document.speech_text
        profile = self._profile(job)
        settings_hash = self._settings_hash(job)
        text_chunks = split_text(
            speech_text,
            profile,
            boundary_graph=boundary_graph,
        )
        chunks = existing_chunks or [
            Chunk.from_text(job.id, chunk.sequence, chunk.text, settings_hash)
            for chunk in text_chunks
        ]
        if existing_chunks and "".join(chunk.text for chunk in existing_chunks) != speech_text:
            raise ValueError("preparation chunk/source identity mismatch")
        job.input_snapshot_path = snapshot.path
        job.input_sha256 = snapshot.sha256
        job.input_characters = snapshot.character_count
        job.total_chunks = len(chunks)
        self.repository.save_source_document(
            job_id=job.id,
            document=source_document,
            raw_path=snapshot.path,
            metadata_extra={
                "language_profile": boundary_graph.profile.code,
                "language_unit_count": len(boundary_graph.units),
                "legal_boundary_count": len(boundary_graph.boundaries),
                "source_document_path": str(job_dir / "source-document.json"),
                "feature_flags": self.feature_flags.snapshot(
                    job.id,
                    account_id=job.account_id,
                ),
            },
        )
        write_source_document_snapshot(job_dir / "source-document.json", source_document)
        if not existing_chunks:
            self.repository.add_chunks(job.id, chunks)
        self.coordinator.persist(job)
        return job

    def _enforce_deferred_mode_policy(self, job: Job, text: str) -> None:
        if (
            self.batch_capability_cache is None
            or job.mode != TtsMode.REST
            or not job.language.lower().startswith(("zh", "ja", "ko"))
            or len(text) <= 10_000
        ):
            return
        try:
            account = self.repository.get_account_snapshot_for_job(job.id)
        except KeyError:
            return
        cached = self.batch_capability_cache.lookup(
            account.region,
            job.voice.short_name,
            job.voice.output_format.value,
            account_scope=account.credential_id,
        )
        if cached is None or cached.state not in {"supported", "live_supported"}:
            return
        raise ValueError(
            "中文、日语或韩语长文当前账号和音色已验证支持 Batch；"
            "请切换 Batch 后重新提交，避免 REST 长连接断流。"
        )

    @staticmethod
    def _profile(job: Job) -> SplitProfile:
        language_root = job.language.lower().replace("_", "-").split("-", 1)[0]
        is_zh = language_root == "zh"
        is_ja_ko = language_root in {"ja", "ko"}
        if is_zh and job.mode == TtsMode.BATCH:
            return SplitProfile.ZH_BATCH
        if is_zh:
            return SplitProfile.ZH_REST
        if is_ja_ko and job.mode == TtsMode.BATCH:
            return SplitProfile.JA_KO_BATCH
        if is_ja_ko:
            return SplitProfile.JA_KO_REST
        capabilities = voice_capabilities(job.voice.short_name)
        is_mai = capabilities.voice_family.startswith("MAI-Voice")
        if job.mode == TtsMode.BATCH:
            if is_mai:
                return SplitProfile.EN_MAI_BATCH
            return SplitProfile.EN_BATCH
        if capabilities.voice_family.startswith("DragonHD"):
            return SplitProfile.EN_DRAGON_HD_REST
        if is_mai:
            return SplitProfile.EN_MAI_REST
        return SplitProfile.EN_REST

    @staticmethod
    def _settings_hash(job: Job) -> str:
        payload = {
            "mode": job.mode.value,
            "language": job.language,
            "short_name": job.voice.short_name,
            "output_format": job.voice.output_format.value,
            "rate": job.voice.rate,
            "pitch_hz": job.voice.pitch_hz,
            "volume": job.voice.volume,
            "style": job.voice.style,
            "style_degree": job.voice.style_degree,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def write_source_document_snapshot(path: Path, document: SourceDocument) -> None:
    payload = {
        "id": document.id,
        "language": document.language,
        "raw_text": document.raw_text,
        "speech_text": document.speech_text,
        "subtitle_text": document.subtitle_text,
        "alignment_text": document.alignment_text,
        "raw_sha256": document.raw_sha256,
        "canonical_sha256": document.canonical_sha256,
        "speech_sha256": document.speech_sha256,
        "subtitle_sha256": document.subtitle_sha256,
        "alignment_sha256": document.alignment_sha256,
        "text_characters": document.text_characters,
        "azure_billable_chars": document.azure_billable_chars,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".part")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    atomic_replace(temporary, path)
