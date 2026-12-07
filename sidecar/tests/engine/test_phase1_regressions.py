from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree

import httpx
import pytest
from fastapi.testclient import TestClient
from keyring.errors import PasswordDeleteError

from supeiyin.accounts.credentials import CredentialStore
from supeiyin.api.app import create_app
from supeiyin.diagnostics.redaction import redact
from supeiyin.domain.models import (
    AzureAccount,
    Job,
    JobCreate,
    JobDesiredState,
    JobStatus,
    OutputFormat,
    SubtitleStatus,
    TtsMode,
    VoiceSettings,
)
from supeiyin.engine.batch import BatchClient
from supeiyin.engine.errors import BatchSynthesisError
from supeiyin.engine.job_manager import JobManager
from supeiyin.persistence.repository import Repository
from supeiyin.subtitles.canonical import canonicalize_subtitle_text
from supeiyin.text.language_service import LanguageService
from supeiyin.text.ssml import build_ssml


def _seed_account(repo: Repository) -> AzureAccount:
    account = AzureAccount(
        id="acct-1",
        display_name="=SUM(A1:A2)",
        region="eastus",
        credential_id="cred-1",
    )
    repo.create_account(account)
    return account


def test_redact_masks_bearer_tokens_json_secrets_and_query_keys() -> None:
    sample = (
        'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.real-secret '
        '{"api_key": "sk-json-secret-999", "authorization": "Bearer json-tok-888"} '
        "https://example.com/dl?api_key=qsecret1&subscription-key=qsecret2"
    )
    cleaned = redact(sample)
    assert "real-secret" not in cleaned
    assert "sk-json-secret-999" not in cleaned
    assert "json-tok-888" not in cleaned
    assert "qsecret1" not in cleaned
    assert "qsecret2" not in cleaned


class _DummyRunner:
    async def run(self, job_id: str, control):  # pragma: no cover
        raise NotImplementedError


def test_api_rejects_ssrf_region_and_maps_missing_job_actions_to_404(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "jobs.db")
    credentials = CredentialStore()
    manager = JobManager(
        repo,
        rest_runner=_DummyRunner(),
        batch_runner=_DummyRunner(),
        jobs_root=tmp_path / "jobs",
    )
    app = create_app(
        repository=repo,
        session_token="test-token",
        job_manager=manager,
        credential_store=credentials,
    )
    headers = {"Authorization": "Bearer test-token"}
    with TestClient(app) as client:
        bad_region = client.post(
            "/accounts",
            headers=headers,
            json={
                "display_name": "Bad",
                "region": "attacker.com#@",
                "api_key": "secret-key-value",
            },
        )
        assert bad_region.status_code == 422

        for endpoint in (
            "/jobs/missing-id/pause",
            "/jobs/missing-id/resume",
            "/jobs/missing-id/cancel",
            "/jobs/missing-id/retry",
            "/jobs/missing-id/recover-missing",
            "/jobs/missing-id/subtitles",
            "/jobs/missing-id/subtitles/recovery-plan",
        ):
            response = client.post(endpoint, headers=headers)
            assert response.status_code == 404, f"{endpoint} returned {response.status_code}"


def test_usage_ledger_csv_exports_more_than_200_rows_and_neutralizes_formulas(
    tmp_path: Path,
) -> None:
    repo = Repository(tmp_path / "jobs.db")
    account = _seed_account(repo)
    for idx in range(205):
        repo.record_usage_event(
            account_id=account.id,
            job_id=f"job-{idx:04d}",
            scope="job",
            mode="rest",
            region="eastus",
            voice_name="=EVIL()",
            text_characters=100,
            physical_attempt_id=f"attempt-{idx:04d}",
        )
    app = create_app(repository=repo, session_token="test-token")
    headers = {"Authorization": "Bearer test-token"}
    with TestClient(app) as client:
        resp = client.get(f"/accounts/{account.id}/usage-ledger.csv", headers=headers)
        assert resp.status_code == 200
        lines = [line for line in resp.text.splitlines() if line.strip()]
        # 1 header + 205 rows
        assert len(lines) == 206
        assert "'=EVIL()" in resp.text


def test_credential_store_handles_missing_delete_and_strips_whitespace() -> None:
    class FlakyBackend:
        def __init__(self) -> None:
            self.values: dict[tuple[str, str], str] = {}

        def set_password(self, service: str, username: str, password: str) -> None:
            self.values[(service, username)] = password

        def get_password(self, service: str, username: str) -> str | None:
            return self.values.get((service, username))

        def delete_password(self, service: str, username: str) -> None:
            if (service, username) not in self.values:
                raise PasswordDeleteError("missing")
            del self.values[(service, username)]

    store = CredentialStore(backend=FlakyBackend())
    cred_id = store.put("  azure-secret-123  ")
    assert store.get(cred_id) == "azure-secret-123"
    store.delete(cred_id)
    assert store.get(cred_id) is None
    # Deleting again when backend already lacks entry must not raise
    store.delete(cred_id)


def test_retry_persists_cleared_batch_fields_for_expired_and_conflict(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "jobs.db")
    account = _seed_account(repo)
    manuscript = tmp_path / "sample.txt"
    manuscript.write_text("Hello world.", encoding="utf-8")
    for error_code in ("BATCH_JOB_EXPIRED", "BATCH_REMOTE_CONFLICT"):
        job = Job.new(
            JobCreate(
                display_name=f"batch-{error_code}",
                account_id=account.id,
                region=account.region,
                mode=TtsMode.BATCH,
                language="en-US",
                voice=VoiceSettings(
                    short_name="en-US-JennyNeural",
                    output_format=OutputFormat.MP3_24K_160K,
                ),
                input_path=manuscript,
                output_dir=tmp_path / "out",
            )
        )
        repo.create_job(job)
        job.batch_synthesis_id = f"old-synth-{error_code}"
        job.batch_submitted = True
        job.batch_result_url = "https://example.com/old.zip"
        job.status = JobStatus.RECOVERABLE_FAILED
        job.error_code = error_code
        repo.save_job(job)

        manager = JobManager(
            repo,
            rest_runner=_DummyRunner(),
            batch_runner=_DummyRunner(),
            jobs_root=tmp_path / "jobs",
        )
        # Prevent spawning background runner without event loop
        manager.submit = lambda _job_id: None  # type: ignore[method-assign]
        retried = manager.retry(job.id)
        persisted = repo.get_job(job.id)
        assert retried.batch_synthesis_id is None
        assert persisted.batch_synthesis_id is None
        assert persisted.batch_submitted is False
        assert persisted.batch_result_url is None


def test_recover_after_process_start_preserves_completed_job_with_cancelled_subtitle(
    tmp_path: Path,
) -> None:
    repo = Repository(tmp_path / "jobs.db")
    account = _seed_account(repo)
    manuscript = tmp_path / "zh.txt"
    manuscript.write_text("测试文本。", encoding="utf-8")
    job = Job.new(
        JobCreate(
            display_name="completed-audio",
            account_id=account.id,
            region=account.region,
            mode=TtsMode.REST,
            language="zh-CN",
            voice=VoiceSettings(
                short_name="zh-CN-XiaoxiaoNeural",
                output_format=OutputFormat.MP3_24K_160K,
            ),
            input_path=manuscript,
            output_dir=tmp_path / "out",
        )
    )
    repo.create_job(job)
    job.status = JobStatus.COMPLETED
    job.desired_state = JobDesiredState.CANCEL_AFTER_CURRENT
    job.subtitle_status = SubtitleStatus.NEEDS_REPAIR
    job.merged_path = tmp_path / "out" / "completed.mp3"
    repo.save_job(job)

    repo.recover_after_process_start()
    recovered = repo.get_job(job.id)
    assert recovered.status == JobStatus.COMPLETED


@pytest.mark.asyncio
async def test_batch_client_missing_result_url_raises_batch_synthesis_error() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={"status": "Succeeded", "outputs": {}},
        )
    )
    async with httpx.AsyncClient(transport=transport) as client:
        batch = BatchClient("key", "eastus", client=client)
        with pytest.raises(BatchSynthesisError) as exc_info:
            await batch.wait_for_result("synth-123", poll_interval_seconds=0.01)
    assert exc_info.value.synthesis_id == "synth-123"


def test_batch_billing_ignores_boolean_values() -> None:
    assert BatchClient._extract_billing_characters({"billingDetails": {"ready": True}}) is None
    assert BatchClient._extract_billing_characters({"billingDetails": True}) is None
    assert (
        BatchClient._extract_billing_characters(
            {"billingDetails": {"ready": True, "billableCharacters": 420}}
        )
        == 420
    )


def test_boundary_graph_caches_legal_indices_and_ssml_sanitizes_control_chars() -> None:
    graph = LanguageService().analyze("第一段内容。\n\n第二段内容。", "zh-CN")
    assert graph.legal_indices is graph.legal_indices
    ssml = build_ssml(
        "Hello\x0bWorld\x0cTest\x00OK\nLine2",
        language="en-US",
        settings=VoiceSettings(
            short_name="en-US-JennyNeural",
            output_format=OutputFormat.MP3_24K_160K,
        ),
    )
    # Must parse cleanly as strict XML 1.0
    parsed = ElementTree.fromstring(ssml)
    assert parsed is not None
    assert "\x0b" not in ssml
    assert "\x00" not in ssml


def test_cjk_canonicalization_preserves_latin_word_spaces() -> None:
    assert (
        canonicalize_subtitle_text("使用 OpenAI Whisper 模型测试", "zh-CN")
        == "使用OpenAI Whisper模型测试"
    )
    assert canonicalize_subtitle_text("New York に行く", "ja-JP") == "New Yorkに行く"
