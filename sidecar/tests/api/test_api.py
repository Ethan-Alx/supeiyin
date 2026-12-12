import asyncio
import os
import threading
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from supeiyin.accounts.credentials import CredentialStore
from supeiyin.api.app import create_app
from supeiyin.domain.batch_capability_cache import BatchCapabilityCache
from supeiyin.domain.models import AzureAccount, AzureVoice, Chunk, ChunkStatus, JobStatus
from supeiyin.engine.errors import AuthenticationError, NetworkConnectError
from supeiyin.engine.rest import RestResult
from supeiyin.persistence.repository import Repository


class MemoryKeyring:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        return self.values.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        self.values.pop((service, username), None)


def make_client(
    tmp_path: Path,
    voice_catalog_factory=None,
    job_manager=None,
    batch_capability_cache: BatchCapabilityCache | None = None,
) -> tuple[TestClient, dict[str, str], Repository, MemoryKeyring]:
    repository = Repository(tmp_path / "jobs.db")
    backend = MemoryKeyring()
    credential_store = CredentialStore(service="SuPeiYin-Test", backend=backend)
    app = create_app(
        repository=repository,
        session_token="session-secret",
        credential_store=credential_store,
        voice_catalog_factory=voice_catalog_factory,
        job_manager=job_manager,
        batch_capability_cache=batch_capability_cache,
    )
    if not repository.list_accounts():
        repository.create_account(
            AzureAccount(
                id="account-1",
                display_name="默认测试账号",
                region="southeastasia",
                credential_id="credential-account-1",
            )
        )
    backend.set_password("SuPeiYin-Test", "credential-account-1", "azure-secret")
    return TestClient(app), {"Authorization": "Bearer session-secret"}, repository, backend


def job_payload(tmp_path: Path) -> dict[str, object]:
    return {
        "display_name": "测试任务",
        "mode": "rest",
        "language": "zh-CN",
        "account_id": "account-1",
        "region": "southeastasia",
        "voice": {
            "short_name": "zh-CN-XiaoqiuNeural",
            "output_format": "audio-24khz-160kbitrate-mono-mp3",
            "rate": 1.0,
            "pitch_hz": 0,
            "volume": 1.0,
            "style": "default",
            "style_degree": 1.0,
        },
        "input_path": str(tmp_path / "story.txt"),
        "output_dir": str(tmp_path / "output"),
    }


def test_request_without_session_token_is_401(tmp_path: Path) -> None:
    client, _headers, _repository, _backend = make_client(tmp_path)

    response = client.get("/health")

    assert response.status_code == 401


def test_account_creation_is_idempotent_for_http_pipe_timeout_reconciliation(
    tmp_path: Path,
) -> None:
    client, headers, repository, backend = make_client(tmp_path)
    payload = {
        "display_name": "幂等账号",
        "region": "southeastasia",
        "api_key": "same-azure-secret",
        "client_request_id": "account-request-safe-001",
    }

    first = client.post("/accounts", headers=headers, json=payload)
    second = client.post("/accounts", headers=headers, json=payload)

    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["id"] == first.json()["id"]
    created = repository.get_account(first.json()["id"])
    assert backend.get_password("SuPeiYin-Test", created.credential_id) == (
        "same-azure-secret"
    )
    assert len([account for account in repository.list_accounts() if account.id == created.id]) == 1


def test_account_idempotency_key_rejects_changed_payload_without_overwriting_secret(
    tmp_path: Path,
) -> None:
    client, headers, repository, backend = make_client(tmp_path)
    payload = {
        "display_name": "原账号",
        "region": "southeastasia",
        "api_key": "original-secret",
        "client_request_id": "account-request-conflict-001",
    }
    first = client.post("/accounts", headers=headers, json=payload)
    changed = {**payload, "api_key": "replacement-must-not-win"}

    conflict = client.post("/accounts", headers=headers, json=changed)

    assert first.status_code == 201
    assert conflict.status_code == 409
    account = repository.get_account(first.json()["id"])
    assert backend.get_password("SuPeiYin-Test", account.credential_id) == (
        "original-secret"
    )


def test_health_and_feature_flag_diagnostics_are_versioned(tmp_path: Path) -> None:
    class ReadyManager:
        def submit(self, _job_id: str) -> None:
            return None

        @staticmethod
        def activity_snapshot() -> dict[str, int]:
            return {
                "active_jobs": 0,
                "active_subtitles": 0,
                "active_pauses": 0,
                "retained_job_tasks": 0,
                "retained_subtitle_tasks": 0,
                "retained_pause_tasks": 0,
                "retained_controls": 0,
            }

    client, headers, _repository, _backend = make_client(
        tmp_path,
        job_manager=ReadyManager(),
    )

    health = client.get("/health", headers=headers)
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["feature_flags_schema"] == 1
    ready = client.get("/health/ready", headers=headers)
    assert ready.status_code == 200
    assert ready.json()["status"] == "ready"
    assert ready.json()["database"] == "ok"
    assert ready.json()["job_manager"] == "ready"
    assert ready.json()["job_activity"]["retained_controls"] == 0

    flags = client.get("/diagnostics/feature-flags", headers=headers)
    assert flags.status_code == 200
    body = flags.json()
    assert body["schema_version"] == 1
    assert body["flags"] == {}


def test_tauri_webview_cors_preflight_is_allowed(tmp_path: Path) -> None:
    client, _headers, _repository, _backend = make_client(tmp_path)

    response = client.options(
        "/accounts",
        headers={
            "Origin": "http://tauri.localhost",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://tauri.localhost"
    assert "authorization" in response.headers["access-control-allow-headers"].lower()


def test_alignment_runtime_diagnostic_reports_status(tmp_path: Path, monkeypatch) -> None:
    class FakeStatus:
        ready = True
        runtime_dir = tmp_path / "runtime"
        python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
        message = "runtime ok; cuda=yes"

    class FakeRuntimeManager:
        def status(self):
            return FakeStatus()

    monkeypatch.setattr(
        "supeiyin.api.app.AlignmentRuntimeManager",
        FakeRuntimeManager,
        raising=False,
    )
    client, headers, _repository, _backend = make_client(tmp_path)

    response = client.get("/diagnostics/alignment-runtime", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert body["runtime_dir"] == str(FakeStatus.runtime_dir)
    assert body["python_path"] == str(FakeStatus.python_path)
    assert body["message"] == "runtime ok; cuda=yes"
    assert "cuda_available" in body
    assert "torch_version" in body
    assert "device_name" in body
    assert "python_version" in body


def test_alignment_runtime_benchmark_reports_actual_runtime(tmp_path: Path, monkeypatch) -> None:
    class FakeBenchmark:
        ok = True
        runtime_dir = tmp_path / "runtime"
        python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
        message = "benchmark ok"
        cuda_available = True
        torch_version = "2.x"
        device_name = "RTX Test"
        python_version = "3.11"
        benchmark_device = "cuda:0"
        benchmark_seconds = 1.25

    class FakeRuntimeManager:
        def benchmark(self):
            return FakeBenchmark()

    monkeypatch.setattr(
        "supeiyin.api.app.AlignmentRuntimeManager",
        FakeRuntimeManager,
        raising=False,
    )
    client, headers, _repository, _backend = make_client(tmp_path)

    response = client.post("/diagnostics/alignment-runtime/benchmark", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["cuda_available"] is True
    assert body["device_name"] == "RTX Test"
    assert body["benchmark_device"] == "cuda:0"
    assert body["benchmark_seconds"] == 1.25


def test_alignment_runtime_repair_runs_as_persisted_background_task(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class FakeStatus:
        ready = True
        runtime_dir = tmp_path / "runtime"
        python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
        message = "runtime ok"
        cuda_available = False
        cuda_usable = False
        alignment_device = "cpu"

    class FakeRuntimeManager:
        def repair(self, *, prefer_cuda, model, progress, cancel_event):
            assert prefer_cuda is False
            assert model == "base"
            progress("创建托管 Python 环境")
            progress("字幕运行环境已验证并原子激活")
            return FakeStatus()

    monkeypatch.setattr(
        "supeiyin.api.app.AlignmentRuntimeManager",
        FakeRuntimeManager,
        raising=False,
    )
    client, headers, repository, _backend = make_client(tmp_path)

    with client:
        response = client.post(
            "/diagnostics/alignment-runtime/repair?client_request_id=repair-once",
            headers=headers,
            json={"prefer_cuda": False, "model": "base"},
        )

        assert response.status_code == 202
        task_id = response.json()["task_id"]
        for _ in range(50):
            status_response = client.get(
                f"/diagnostics/alignment-runtime/repair/{task_id}",
                headers=headers,
            )
            if status_response.json()["status"] == "completed":
                break
            time.sleep(0.01)
        body = status_response.json()
    assert body["status"] == "completed"
    assert body["runtime"]["ready"] is True
    assert body["runtime"]["alignment_device"] == "cpu"
    assert body["progress_messages"][-1] == "字幕运行环境已验证并原子激活"
    persisted = repository.get_maintenance_task(task_id)
    assert persisted["kind"] == "runtime_repair"
    assert persisted["status"] == "completed"


@pytest.mark.parametrize("worker_error", [RuntimeError, TimeoutError])
def test_runtime_repair_shutdown_signals_worker_and_preserves_resumable_state(
    tmp_path, monkeypatch, worker_error
):
    entered = threading.Event()
    stopped = threading.Event()
    observed_cancel = threading.Event()

    class FakeRuntimeManager:
        def repair(self, *, cancel_event=None, **_kwargs):
            entered.set()
            try:
                if cancel_event is not None and cancel_event.wait(2):
                    observed_cancel.set()
                elif cancel_event is None:
                    time.sleep(0.3)
                raise worker_error("isolated runtime preparation stopped")
            finally:
                stopped.set()

    monkeypatch.setattr("supeiyin.api.app.AlignmentRuntimeManager", FakeRuntimeManager)
    client, headers, repository, _backend = make_client(tmp_path)
    with client:
        response = client.post(
            "/diagnostics/alignment-runtime/repair?client_request_id=shutdown-repair",
            headers=headers, json={"prefer_cuda": False, "model": "base"},
        )
        assert response.status_code == 202
        task_id = response.json()["task_id"]
        assert entered.wait(1)
    assert stopped.wait(1)
    assert observed_cancel.is_set()
    assert repository.get_maintenance_task(task_id)["status"] == "interrupted"


def test_alignment_runtime_repair_returns_structured_ensurepip_failure(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class FakeRuntimeManager:
        def repair(self, **_kwargs):
            raise RuntimeError(
                "python.exe -m ensurepip --upgrade returned non-zero exit status 1"
            )

    monkeypatch.setattr(
        "supeiyin.api.app.AlignmentRuntimeManager",
        FakeRuntimeManager,
        raising=False,
    )
    client, headers, _repository, _backend = make_client(tmp_path)

    with client:
        response = client.post(
            "/diagnostics/alignment-runtime/repair?client_request_id=repair-failure",
            headers=headers,
            json={"prefer_cuda": None, "model": "base"},
        )
        task_id = response.json()["task_id"]
        for _ in range(50):
            status_response = client.get(
                f"/diagnostics/alignment-runtime/repair/{task_id}",
                headers=headers,
            )
            if status_response.json()["status"] == "failed":
                break
            time.sleep(0.01)

    body = status_response.json()
    assert body["error_code"] == "ensurepip_blocked"
    assert "安全软件" in body["recovery_action"]


def test_alignment_runtime_rollback_restores_previous_runtime(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class FakeStatus:
        ready = True
        runtime_dir = tmp_path / "runtime"
        python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
        message = "runtime rollback ok"
        cuda_available = False
        cuda_usable = False
        alignment_device = "cpu"

    class FakeRuntimeManager:
        def rollback(self):
            return FakeStatus()

    monkeypatch.setattr(
        "supeiyin.api.app.AlignmentRuntimeManager",
        FakeRuntimeManager,
        raising=False,
    )
    client, headers, _repository, _backend = make_client(tmp_path)

    response = client.post(
        "/diagnostics/alignment-runtime/rollback",
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["ready"] is True
    assert response.json()["message"] == "runtime rollback ok"


def test_fresh_runtime_rollback_returns_actionable_unavailable_error(tmp_path, monkeypatch):
    from supeiyin.alignment.runtime import AlignmentRuntimeManager
    root = tmp_path / 'runtime'
    active = root / 'python_env'
    active.mkdir(parents=True)
    (active / 'preserved.txt').write_text('active', encoding='utf-8')
    (root / 'active-runtime.json').write_text('{"previous_runtime":null}', encoding='utf-8')
    monkeypatch.setattr('supeiyin.api.app.AlignmentRuntimeManager',
                        lambda: AlignmentRuntimeManager(root))
    client, headers, _, _ = make_client(tmp_path)
    response = client.post('/diagnostics/alignment-runtime/rollback', headers=headers)
    assert response.status_code == 409
    assert response.json()['detail']['error_code'] == 'runtime_rollback_unavailable'
    assert '或回滚上一版' not in response.json()['detail']['recovery_action']
    assert (active / 'preserved.txt').read_text(encoding='utf-8') == 'active'


def test_support_diagnostic_reports_release_and_local_state(tmp_path: Path, monkeypatch) -> None:
    class FakeStatus:
        ready = False
        runtime_dir = tmp_path / "runtime"
        python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
        message = "runtime missing"

    class FakeRuntimeManager:
        def status(self):
            return FakeStatus()

    monkeypatch.setattr(
        "supeiyin.api.app.AlignmentRuntimeManager",
        FakeRuntimeManager,
        raising=False,
    )
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    client.post("/jobs", headers=headers, json=payload)

    response = client.get("/diagnostics/support", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["version"]
    assert body["database_path"] == str(repository.database_path)
    assert body["local_service"]["pid"] > 0
    assert body["local_service"]["uptime_seconds"] >= 0
    assert body["local_service"]["data_dir"] == str(repository.database_path.parent)
    assert body["account_count"] == 1
    assert body["account_summary"] == {
        "enabled": 1,
        "disabled": 0,
        "usage_warning": 0,
        "usage_critical": 0,
    }
    assert body["job_count"] == 1
    assert body["artifact_summary"]["audio"]["queued"] == 1
    assert body["artifact_summary"]["subtitle"]["pending"] == 1
    assert body["database"]["probe"] == "ok"
    assert body["database"]["integrity_check"] == "not_run"
    assert body["database"]["journal_mode"]
    assert body["disk"]["free_bytes"] > 0
    assert "available" in body["gpu"]
    assert isinstance(body["gpu"]["devices"], list)
    assert body["recent_errors"]["total"] >= 0
    assert body["recent_errors"]["azure_related"] >= 0
    assert body["alignment_runtime"]["ready"] is False
    assert "resource_manifest" in body
    assert "batch_capability_cache" in body


@pytest.mark.asyncio
async def test_support_diagnostic_does_not_block_health_requests(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class SlowStatus:
        ready = False
        runtime_dir = tmp_path / "runtime"
        python_path = runtime_dir / "python_env" / "Scripts" / "python.exe"
        message = "runtime probe complete"

    class SlowRuntimeManager:
        def status(self):
            time.sleep(0.25)
            return SlowStatus()

    class ReadyManager:
        def submit(self, _job_id: str) -> None:
            return None

        @staticmethod
        def activity_snapshot() -> dict[str, int]:
            return {
                "active_jobs": 0,
                "active_subtitles": 0,
                "active_pauses": 0,
                "retained_job_tasks": 0,
                "retained_subtitle_tasks": 0,
                "retained_pause_tasks": 0,
                "retained_controls": 0,
            }

    monkeypatch.setattr(
        "supeiyin.api.app.AlignmentRuntimeManager",
        SlowRuntimeManager,
        raising=False,
    )
    sync_client, headers, _repository, _backend = make_client(
        tmp_path,
        job_manager=ReadyManager(),
    )
    transport = httpx.ASGITransport(app=sync_client.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers=headers,
    ) as client:
        started = time.perf_counter()
        diagnostic = asyncio.create_task(client.get("/diagnostics/support"))
        health = asyncio.create_task(client.get("/health/ready"))

        health_response = await health
        health_elapsed = time.perf_counter() - started
        diagnostic_response = await diagnostic

    assert health_response.status_code == 200
    assert health_elapsed < 0.15
    assert diagnostic_response.status_code == 200


@pytest.mark.asyncio
async def test_account_secret_read_does_not_block_health_requests(
    tmp_path: Path,
) -> None:
    sync_client, headers, _repository, backend = make_client(tmp_path)
    original_get_password = backend.get_password

    def slow_get_password(service: str, username: str) -> str | None:
        time.sleep(0.25)
        return original_get_password(service, username)

    backend.get_password = slow_get_password  # type: ignore[method-assign]
    transport = httpx.ASGITransport(app=sync_client.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers=headers,
    ) as client:
        started = time.perf_counter()
        account = asyncio.create_task(client.get("/accounts/account-1"))
        await asyncio.sleep(0.02)
        health = await client.get("/health")
        health_elapsed = time.perf_counter() - started
        account_response = await account

    assert health.status_code == 200
    assert health_elapsed < 0.15
    assert account_response.status_code == 200


@pytest.mark.asyncio
async def test_accounts_database_read_does_not_block_health_requests(
    tmp_path: Path,
) -> None:
    sync_client, headers, repository, _backend = make_client(tmp_path)
    original_list_accounts = repository.list_accounts

    def slow_list_accounts():
        time.sleep(0.25)
        return original_list_accounts()

    repository.list_accounts = slow_list_accounts  # type: ignore[method-assign]
    transport = httpx.ASGITransport(app=sync_client.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers=headers,
    ) as client:
        started = time.perf_counter()
        accounts = asyncio.create_task(client.get("/accounts"))
        await asyncio.sleep(0.02)
        health = await client.get("/health")
        health_elapsed = time.perf_counter() - started
        account_response = await accounts

    assert health.status_code == 200
    assert health_elapsed < 0.15
    assert account_response.status_code == 200


def test_support_bundle_generates_redacted_zip(tmp_path: Path, monkeypatch) -> None:
    expected_runtime_dir = tmp_path / "runtime"
    install_log = expected_runtime_dir / "logs" / "install.log"
    install_log.parent.mkdir(parents=True)
    install_log.write_text(
        "stable-install-marker\napi_key=runtime-install-secret",
        encoding="utf-8",
    )

    class FakeStatus:
        ready = False
        runtime_dir = expected_runtime_dir
        python_path = expected_runtime_dir / "python_env" / "Scripts" / "python.exe"
        message = "runtime missing"

    class FakeRuntimeManager:
        def status(self):
            return FakeStatus()

    monkeypatch.setattr(
        "supeiyin.api.app.AlignmentRuntimeManager",
        FakeRuntimeManager,
        raising=False,
    )
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    client.post("/jobs", headers=headers, json=payload)
    log_dir = repository.database_path.parent / "logs"
    log_dir.mkdir()
    (log_dir / "sidecar.log").write_text(
        "request ok\napi_key=azure-secret\nsig=secret-sas",
        encoding="utf-8",
    )

    response = client.post("/diagnostics/support-bundle", headers=headers)

    assert response.status_code == 200
    body = response.json()
    bundle_path = Path(body["bundle_path"])
    assert bundle_path.is_file()
    assert body["byte_size"] == bundle_path.stat().st_size
    with zipfile.ZipFile(bundle_path) as archive:
        names = set(archive.namelist())
        assert {"summary.json", "settings.json", "jobs.json", "accounts.json"}.issubset(names)
        payload_text = "\n".join(
            archive.read(name).decode("utf-8", errors="replace")
            for name in names
        )
    assert "azure-secret" not in payload_text
    assert "secret-sas" not in payload_text
    assert "runtime-install-secret" not in payload_text
    assert "stable-install-marker" in payload_text
    assert "zh-CN-XiaoqiuNeural" in payload_text


def test_diagnostic_cache_cleanup_only_removes_stale_disposable_files(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    data_dir = repository.database_path.parent
    old_timestamp = (datetime.now(UTC) - timedelta(days=45)).timestamp()

    stale_preview = data_dir / "previews" / "preview-old.mp3"
    fresh_preview = data_dir / "previews" / "preview-fresh.mp3"
    stale_diagnostic = data_dir / "diagnostics" / "old.zip"
    stale_part = data_dir / "jobs" / "job-1" / "chunks" / ".chunk.part.mp3"
    final_audio = data_dir / "jobs" / "job-1" / "chunks" / "0001.mp3"
    for path in (
        stale_preview,
        fresh_preview,
        stale_diagnostic,
        stale_part,
        final_audio,
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"cache-data")
    for path in (stale_preview, stale_diagnostic, stale_part):
        os.utime(path, (old_timestamp, old_timestamp))

    preview = client.get("/diagnostics/cache-cleanup/preview", headers=headers)

    assert preview.status_code == 200
    assert preview.json()["dry_run"] is True
    assert preview.json()["files_deleted"] == 3
    assert preview.json()["bytes_reclaimed"] == len(b"cache-data") * 3
    assert stale_preview.exists()
    assert stale_diagnostic.exists()
    assert stale_part.exists()

    response = client.post("/diagnostics/cache-cleanup", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["files_deleted"] == 3
    assert body["bytes_reclaimed"] == len(b"cache-data") * 3
    assert not stale_preview.exists()
    assert not stale_diagnostic.exists()
    assert not stale_part.exists()
    assert fresh_preview.exists()
    assert final_audio.exists()


def test_diagnostic_cache_cleanup_acknowledges_before_slow_jobs_scan(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """The POST must not wait for a locked/large jobs table."""
    client, headers, repository, _backend = make_client(tmp_path)
    original_list_jobs = repository.list_jobs
    release_scan = threading.Event()

    def slow_list_jobs():
        release_scan.wait(timeout=5)
        return original_list_jobs()

    monkeypatch.setattr(repository, "list_jobs", slow_list_jobs)

    async def request() -> tuple[httpx.Response, float]:
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers=headers,
        ) as async_client:
            started = time.perf_counter()
            response = await async_client.post("/diagnostics/cache-cleanup")
            release_scan.set()
            return response, time.perf_counter() - started

    response, elapsed = asyncio.run(request())
    assert response.status_code == 202
    assert elapsed < 1.5
    assert response.json()["task_id"]


def test_diagnostic_cache_cleanup_reuses_timed_out_request_key(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """A transport retry must not start a second cleanup task."""
    client, headers, repository, _backend = make_client(tmp_path)
    original_list_jobs = repository.list_jobs
    release_scan = threading.Event()

    def slow_list_jobs():
        release_scan.wait(timeout=5)
        return original_list_jobs()

    monkeypatch.setattr(repository, "list_jobs", slow_list_jobs)

    async def request_twice() -> tuple[httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            headers=headers,
        ) as async_client:
            first = await async_client.post(
                "/diagnostics/cache-cleanup?client_request_id=retry-key"
            )
            second = await async_client.post(
                "/diagnostics/cache-cleanup?client_request_id=retry-key"
            )
            release_scan.set()
            return first, second

    first, second = asyncio.run(request_twice())
    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["task_id"] == second.json()["task_id"]


def test_interrupted_cache_cleanup_resumes_automatically_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = Repository(tmp_path / "jobs.db")
    repository.create_maintenance_task(
        task_id="cleanup-before-restart",
        kind="cache_cleanup",
        client_request_id="cleanup-restart-key",
        request={"dry_run": False},
    )
    repository.update_maintenance_task("cleanup-before-restart", status="running")
    monkeypatch.setattr(
        "supeiyin.api.app._cleanup_disposable_cache",
        lambda *_args, **_kwargs: {
            "files_deleted": 1,
            "bytes_reclaimed": 10,
            "categories": {"staging": {"files": 1, "bytes": 10}},
            "deleted_paths": [],
        },
    )
    app = create_app(repository=repository, session_token="session-secret")

    with TestClient(app) as client:
        response = client.get(
            "/diagnostics/cache-cleanup/cleanup-before-restart",
            headers={"Authorization": "Bearer session-secret"},
        )
        deadline = time.monotonic() + 2
        while response.json()["status"] != "completed" and time.monotonic() < deadline:
            time.sleep(0.02)
            response = client.get(
                "/diagnostics/cache-cleanup/cleanup-before-restart",
                headers={"Authorization": "Bearer session-secret"},
            )

    assert response.json()["status"] == "completed"
    assert response.json()["files_deleted"] == 1


def test_lifecycle_shutdown_requests_graceful_server_exit(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    backend = MemoryKeyring()
    manager = SimpleNamespace(
        begin_shutdown=lambda: {"active_jobs": 1},
    )
    app = create_app(
        repository=repository,
        session_token="session-secret",
        credential_store=CredentialStore(service="SuPeiYin-Test", backend=backend),
        job_manager=manager,
    )
    server = SimpleNamespace(should_exit=False)
    app.state.uvicorn_server = server
    client = TestClient(app)

    response = client.post(
        "/lifecycle/shutdown",
        headers={"Authorization": "Bearer session-secret"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "stopping"
    assert response.json()["job_activity"] == {"active_jobs": 1}
    assert server.should_exit is True


def test_authorized_client_can_create_and_list_job(tmp_path: Path) -> None:
    client, headers, _repository, _backend = make_client(tmp_path)

    created = client.post("/jobs", headers=headers, json=job_payload(tmp_path))
    listed = client.get("/jobs", headers=headers)

    assert created.status_code == 201
    assert created.json()["status"] == "queued"
    assert created.json()["voice_family"] == "Neural"
    assert created.json()["supports_batch"] is True
    assert created.json()["input_count"] == 0
    assert created.json()["audio_duration_seconds"] is None
    assert created.json()["batch_submitted"] is False
    assert created.json()["subtitle_status"] == "pending"
    assert created.json()["audio_artifact"]["status"] == "queued"
    assert created.json()["audio_artifact"]["merged_path"] is None
    assert created.json()["subtitle_artifact"]["status"] == "pending"
    assert created.json()["subtitle_artifact"]["srt_path"] is None
    assert created.json()["subtitle_pipeline_version"] is None
    assert created.json()["subtitle_timing_source"] is None
    assert created.json()["subtitle_quality"] is None
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()] == [created.json()["id"]]
    assert "api_key" not in created.text.lower()


def test_create_job_can_disable_subtitles(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    payload["subtitle_requested"] = False

    created = client.post("/jobs", headers=headers, json=payload)

    assert created.status_code == 201
    body = created.json()
    assert body["subtitle_requested"] is False
    assert body["subtitle_status"] == "skipped"
    stored = repository.get_job(body["id"])
    assert stored.subtitle_requested is False
    assert stored.subtitle_status.value == "skipped"


def test_completed_repair_metrics_use_runtime_and_do_not_invent_zero(tmp_path):
    client, headers, repository, _ = make_client(tmp_path)
    created = client.post("/jobs", headers=headers, json=job_payload(tmp_path))
    job = repository.get_job(created.json()["id"])
    job.subtitle_quality = {
        "alignment_details": [{"scope": "repair_windows", "elapsed_seconds": 15.2}],
        "alignment_runtime": {"inference_executed": True, "model_load_seconds": .866},
    }
    repository.save_job(job)
    response = client.get(f"/jobs/{job.id}", headers=headers)
    metrics = response.json()["timing_metrics"]
    assert metrics["subtitle_alignment_seconds_sum"] is None
    assert metrics["subtitle_model_load_seconds"] == .866
    job.subtitle_quality["alignment_details"][0]["alignment_seconds"] = 2.549
    repository.save_job(job)
    metrics = client.get(f"/jobs/{job.id}", headers=headers).json()["timing_metrics"]
    assert metrics["subtitle_alignment_seconds_sum"] == 2.549
    job.subtitle_quality["subtitle_execution"] = {
        "alignment_seconds": 222.5, "elapsed_seconds": 725.139, "model_load_seconds": 12.3,
    }
    repository.save_job(job)
    metrics = client.get(f"/jobs/{job.id}", headers=headers).json()["timing_metrics"]
    assert metrics["subtitle_alignment_seconds_sum"] == 222.5
    assert metrics["subtitle_progress_elapsed_seconds"] == 725.139
    assert metrics["subtitle_model_load_seconds"] == 12.3
    from supeiyin.domain.models import SubtitleStatus
    job.subtitle_status = SubtitleStatus.GENERATING
    job.subtitle_quality["alignment_progress"] = {"subtitle_execution": {
        "alignment_seconds": 3., "elapsed_seconds": 7., "model_load_seconds": 1.,
    }}
    repository.save_job(job)
    metrics = client.get(f"/jobs/{job.id}", headers=headers).json()["timing_metrics"]
    assert metrics["subtitle_alignment_seconds_sum"] == 3.
    assert metrics["subtitle_progress_elapsed_seconds"] == 7.


def test_subtitle_only_job_rebuilds_local_subtitles_without_usage(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class FakeAudioInfo:
        byte_size = 1234
        duration_seconds = 12.5

    class FakeManager:
        calls: list[tuple[str, bool]] = []

        def prepare_subtitle_import(self, job_id: str):
            self.calls.append((job_id, True))

        def rebuild_subtitles(self, *_args, **_kwargs):
            raise AssertionError("subtitle import must be prepared after durable acceptance")

    monkeypatch.setattr(
        "supeiyin.api.app.validate_audio",
        lambda _path: FakeAudioInfo(),
        raising=False,
    )
    manager = FakeManager()
    client, headers, repository, _backend = make_client(tmp_path, job_manager=manager)
    audio_path = tmp_path / "audio.mp3"
    source_path = tmp_path / "story.txt"
    output_dir = tmp_path / "output"
    audio_path.write_bytes(b"not-real-audio")
    source_path.write_text("This is a local subtitle rebuild only.", encoding="utf-8")

    response = client.post(
        "/subtitle-jobs",
        headers=headers,
        json={
            "display_name": "local subtitles",
            "language": "de-DE",
            "audio_path": str(audio_path),
            "input_path": str(source_path),
            "output_dir": str(output_dir),
        },
    )

    assert response.status_code == 201
    body = response.json()
    assert body["job_kind"] == "subtitle_only"
    assert body["language"] == "de-DE"
    assert body["account_id"] == "local-subtitle"
    assert body["merged_path"] == str(audio_path)
    assert body["subtitle_status"] == "pending"
    assert manager.calls == [(body["id"], True)]
    assert repository.get_job(body["id"]).language == "de-DE"
    assert repository.account_usage_summary("account-1").total_billable_characters == 0
    with pytest.raises(KeyError):
        repository.get_source_document_metadata(body["id"])


def test_create_job_response_includes_intent_revision(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)

    created = client.post("/jobs", headers=headers, json=payload)

    assert created.status_code == 201
    body = created.json()
    assert body["desired_state"] == "run"
    assert body["revision"] >= 1
    stored = repository.get_job(body["id"])
    assert stored.desired_state.value == "run"


def test_create_job_uses_saved_account_region_over_payload_region(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "region owner",
            "region": "westus3",
            "api_key": "azure-secret",
        },
    ).json()["id"]
    payload = job_payload(tmp_path)
    payload["account_id"] = account_id
    payload["region"] = "southeastasia"

    created = client.post("/jobs", headers=headers, json=payload)

    assert created.status_code == 201
    assert created.json()["region"] == "westus3"
    assert repository.get_job(created.json()["id"]).region == "westus3"


def test_disabled_account_cannot_create_job(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "disabled",
            "region": "southeastasia",
            "api_key": "azure-secret",
        },
    ).json()["id"]
    client.patch(f"/accounts/{account_id}", headers=headers, json={"enabled": False})
    payload = job_payload(tmp_path)
    payload["account_id"] = account_id

    created = client.post("/jobs", headers=headers, json=payload)

    assert created.status_code == 422
    assert "账号已停用" in created.json()["detail"]
    assert repository.list_jobs() == []


def test_job_create_is_idempotent_for_the_same_client_request(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    payload["client_request_id"] = "7ac07f3e-1e27-4df2-877a-e95acb1a26ac"

    first = client.post("/jobs", headers=headers, json=payload)
    second = client.post("/jobs", headers=headers, json=payload)

    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json()["id"] == first.json()["id"]
    assert len(repository.list_jobs()) == 1


def test_job_create_rejects_same_client_request_with_different_payload(
    tmp_path: Path,
) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    payload["client_request_id"] = "7ac07f3e-1e27-4df2-877a-e95acb1a26ad"

    first = client.post("/jobs", headers=headers, json=payload)
    changed = {**payload, "display_name": "另一个任务"}
    second = client.post("/jobs", headers=headers, json=changed)

    assert first.status_code == 201
    assert second.status_code == 409
    assert "client_request_id" in second.json()["detail"]
    assert len(repository.list_jobs()) == 1


def test_job_request_lookup_reconciles_an_ambiguous_submission(tmp_path: Path) -> None:
    client, headers, _repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    payload["client_request_id"] = "44710713-dca1-4ce7-a150-717152f365d8"

    created = client.post("/jobs", headers=headers, json=payload)
    found = client.get(
        "/job-requests/lookup",
        headers=headers,
        params={
            "scope": "synthesis",
            "client_request_id": payload["client_request_id"],
        },
    )
    missing = client.get(
        "/job-requests/lookup",
        headers=headers,
        params={
            "scope": "synthesis",
            "client_request_id": "missing-request",
        },
    )

    assert created.status_code == 201
    assert found.status_code == 200
    assert found.json()["found"] is True
    assert found.json()["job"]["id"] == created.json()["id"]
    assert missing.status_code == 200
    assert missing.json() == {"found": False, "job": None}


def test_missing_account_cannot_create_job(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    payload["account_id"] = "missing-account"

    created = client.post("/jobs", headers=headers, json=payload)

    assert created.status_code == 404
    assert "account not found" in created.json()["detail"]
    assert repository.list_jobs() == []


def test_disabled_account_cannot_preview_or_list_voices(tmp_path: Path) -> None:
    client, headers, _repository, _backend = make_client(tmp_path)
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "disabled-preview",
            "region": "southeastasia",
            "api_key": "azure-secret",
        },
    ).json()["id"]
    client.patch(f"/accounts/{account_id}", headers=headers, json={"enabled": False})

    voices = client.get(f"/accounts/{account_id}/voices", headers=headers)
    preview = client.post(
        f"/accounts/{account_id}/preview",
        headers=headers,
        json={
            "language": "zh-CN",
            "voice": {
                "short_name": "zh-CN-XiaoqiuNeural",
                "output_format": "audio-24khz-160kbitrate-mono-mp3",
                "rate": 1.0,
                "pitch_hz": 0,
                "volume": 1.0,
                "style": "default",
                "style_degree": 1.0,
            },
        },
    )

    assert voices.status_code == 422
    assert "账号已停用" in voices.json()["detail"]
    assert preview.status_code == 422
    assert "账号已停用" in preview.json()["detail"]


def test_serialized_job_includes_retried_chunk_summaries(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    payload["language"] = "en-US"
    payload["voice"]["short_name"] = "en-US-Iris:MAI-Voice-2"
    created = client.post("/jobs", headers=headers, json=payload)
    job = repository.get_job(created.json()["id"])
    chunks = [
        Chunk.from_text(job.id, 1, "First chunk.", "settings"),
        Chunk.from_text(job.id, 2, "Second chunk.", "settings"),
    ]
    chunks[0].status = ChunkStatus.COMPLETED
    chunks[0].attempt = 3
    chunks[0].duration_ms = 12_500
    chunks[0].request_id = "request-retried"
    chunks[0].request_started_at = datetime(2026, 6, 30, 3, 10, tzinfo=UTC)
    chunks[0].first_byte_at = chunks[0].request_started_at + timedelta(seconds=2)
    chunks[0].last_byte_at = chunks[0].request_started_at + timedelta(seconds=8)
    chunks[0].received_bytes = 4096
    chunks[1].status = ChunkStatus.COMPLETED
    chunks[1].attempt = 1
    chunks[1].duration_ms = 10_000
    repository.add_chunks(job.id, chunks)
    job.total_chunks = 2
    job.completed_chunks = 2
    repository.save_job(job)

    listed = client.get("/jobs", headers=headers)

    body = listed.json()[0]
    assert body["request_attempts"] == 4
    assert body["chunk_summaries"] == [
        {
            "sequence": 1,
            "status": "completed",
            "attempt": 3,
            "duration_ms": 12_500,
            "request_id": "request-retried",
            "request_started_at": "2026-06-30T03:10:00+00:00",
            "first_byte_at": "2026-06-30T03:10:02+00:00",
            "last_byte_at": "2026-06-30T03:10:08+00:00",
            "received_bytes": 4096,
            "active_elapsed_seconds": 8.0,
            "error_code": None,
        },
        {
            "sequence": 2,
            "status": "completed",
            "attempt": 1,
            "duration_ms": 10_000,
            "request_id": None,
            "request_started_at": None,
            "first_byte_at": None,
            "last_byte_at": None,
            "received_bytes": 0,
            "active_elapsed_seconds": None,
            "error_code": None,
        },
    ]


@pytest.mark.parametrize("recorded", [None, 0, 4])
def test_job_summary_distinguishes_unrecorded_and_zero_quality_metrics(tmp_path, recorded):
    client, headers, repository, _backend = make_client(tmp_path)
    created = client.post("/jobs", headers=headers, json=job_payload(tmp_path))
    job = repository.get_job(created.json()["id"])
    fields = ["word_split_count", "overlap_count", "flash_count", "hard_issue_count",
              "large_gap_count", "max_gap_ms", "language_unit_break_count",
              "line_width_violation_count", "flicker_cue_count"]
    job.subtitle_quality = {"quality_level": "review", **dict.fromkeys(fields, recorded)}
    repository.save_job(job)
    response = client.get("/jobs-page", headers=headers)
    assert response.status_code == 200, response.text
    quality = response.json()["items"][0]["subtitle_quality"]
    for field in fields:
        if recorded is None:
            assert field not in quality, f"unrecorded {field} was presented as a measurement"
        else:
            assert quality[field] == recorded


def test_jobs_summary_skips_heavy_details_and_single_job_keeps_them(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    created = client.post("/jobs", headers=headers, json=job_payload(tmp_path))
    job = repository.get_job(created.json()["id"])
    chunks = [Chunk.from_text(job.id, 1, "First chunk.", "settings")]
    chunks[0].status = ChunkStatus.COMPLETED
    chunks[0].attempt = 3
    chunks[0].duration_ms = 12_500
    repository.add_chunks(job.id, chunks)
    job.total_chunks = 1
    job.completed_chunks = 1
    job.subtitle_quality = {
        "quality_level": "review",
        "quality_issues": [
            {"index": index, "code": "reading_speed_guidance"}
            for index in range(100)
        ],
    }
    repository.save_job(job)

    summary = client.get("/jobs?summary=true", headers=headers)
    detail = client.get(f"/jobs/{job.id}", headers=headers)

    assert summary.status_code == 200
    summary_body = summary.json()[0]
    assert summary_body["schema_version"] == 2
    assert "chunk_summaries" not in summary_body
    assert summary_body["request_attempts"] == 3
    assert summary_body["subtitle_quality"] == {
        "quality_level": "review",
        "subtitle_renderer": None,
        "alignment_progress": None,
        "timing_trust": None,
        "timing_candidates": [],
        "alignment_runtime": None,
        "source_coverage": None,
        "mapping_confidence": None,
        "max_chars": None,
        "warnings": [],
            "hard_issues": [],
            "layout_quality": None,
            "short_cue_ratio": None,
            "cue_density_per_minute": None,
        }
    assert detail.status_code == 200
    detail_body = detail.json()
    assert detail_body["schema_version"] == 2
    assert detail_body["chunk_summaries"][0]["sequence"] == 1
    assert len(detail_body["subtitle_quality"]["quality_issues"]) == 100


def test_jobs_page_returns_paged_summary_with_query_filter(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    first_payload = job_payload(tmp_path)
    first_payload["display_name"] = "Alpha running"
    second_payload = job_payload(tmp_path)
    second_payload["display_name"] = "Beta done"
    client.post("/jobs", headers=headers, json=first_payload)
    second = client.post("/jobs", headers=headers, json=second_payload).json()
    second_job = repository.get_job(second["id"])
    second_job.status = JobStatus.COMPLETED
    repository.save_job(second_job)

    page = client.get(
        "/jobs-page?summary=true&page=1&page_size=1&query=Beta",
        headers=headers,
    )

    assert page.status_code == 200
    body = page.json()
    assert body["schema_version"] == 2
    assert body["page"] == 1
    assert body["page_size"] == 1
    assert body["total"] == 1
    assert body["items"][0]["id"] == second["id"]
    assert "chunk_summaries" not in body["items"][0]


def test_jobs_page_summary_uses_bounded_repository_connections(tmp_path: Path) -> None:
    class FakeManager:
        def submit(self, _job_id: str) -> None:
            return None

    client, headers, repository, _backend = make_client(
        tmp_path,
        job_manager=FakeManager(),
    )
    for index in range(8):
        payload = job_payload(tmp_path)
        payload["display_name"] = f"History {index}"
        response = client.post("/jobs", headers=headers, json=payload)
        assert response.status_code == 201

    before = int(repository.metrics_snapshot()["connection_count"])
    page = client.get(
        "/jobs-page?summary=true&page=1&page_size=8",
        headers=headers,
    )
    after = int(repository.metrics_snapshot()["connection_count"])

    assert page.status_code == 200
    assert len(page.json()["items"]) == 8
    # A summary page is one repository projection. Its database work must stay
    # bounded per page rather than opening four more connections for every job.
    assert after - before <= 5


def test_job_stage_events_endpoint_returns_timeline_contract(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    created = client.post("/jobs", headers=headers, json=job_payload(tmp_path))
    job_id = created.json()["id"]
    repository.record_stage_attempt(
        job_id=job_id,
        stage="batch_download",
        attempt=1,
        status="running",
        provider="native_range",
        safe_details={"downloaded_mb": 12.5, "workers": 8},
    )

    response = client.get(f"/jobs/{job_id}/stage-events", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["schema_version"] == 2
    assert body["job_id"] == job_id
    assert body["items"] == [
        {
            "id": body["items"][0]["id"],
            "job_id": job_id,
            "stage": "batch_download",
            "attempt": 1,
            "status": "running",
            "provider": "native_range",
            "started_at": body["items"][0]["started_at"],
            "finished_at": None,
            "elapsed_ms": None,
            "safe_details": {"downloaded_mb": 12.5, "workers": 8},
            "error_code": None,
            "error_message": None,
        }
    ]


def test_job_timing_candidates_endpoint_returns_broker_contract(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    created = client.post("/jobs", headers=headers, json=job_payload(tmp_path))
    job_id = created.json()["id"]
    repository.record_timing_candidate(
        job_id=job_id,
        provider="azure_word_boundary",
        scope="chunk:1",
        language="zh-CN",
        confidence=0.97,
        anchor_count=88,
        max_anchor_chars=14,
        max_anchor_seconds=2.5,
        rejected_reason="non-monotonic anchors",
        quality={"monotonic_violation_count": 2},
    )

    response = client.get(f"/jobs/{job_id}/timing-candidates", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["schema_version"] == 2
    assert body["job_id"] == job_id
    assert body["items"] == [
        {
            "id": body["items"][0]["id"],
            "job_id": job_id,
            "provider": "azure_word_boundary",
            "scope": "chunk:1",
            "language": "zh-CN",
            "confidence": 0.97,
            "anchor_count": 88,
            "max_anchor_chars": 14,
            "max_anchor_seconds": 2.5,
            "rejected_reason": "non-monotonic anchors",
            "quality": {"monotonic_violation_count": 2},
            "artifact_path": None,
            "created_at": body["items"][0]["created_at"],
        }
    ]


def test_authorized_client_can_create_job_from_pasted_text(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    payload.pop("input_path")
    payload["input_text"] = "直接粘贴的原稿。\n第二段必须完整保存。"

    response = client.post("/jobs", headers=headers, json=payload)

    assert response.status_code == 201
    job = repository.get_job(response.json()["id"])
    assert job.input_path.is_file()
    assert job.input_path.read_text(encoding="utf-8") == payload["input_text"]
    assert job.input_path.parent == tmp_path / "text-inputs"


def test_long_cjk_rest_job_is_rejected_when_batch_is_verified_supported(
    tmp_path: Path,
) -> None:
    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")
    cache.mark_supported(
        "southeastasia",
        "zh-CN-XiaoqiuNeural",
        "audio-24khz-160kbitrate-mono-mp3",
        "Batch succeeded with complete word boundary files",
    )
    client, headers, repository, _backend = make_client(
        tmp_path,
        batch_capability_cache=cache,
    )
    payload = job_payload(tmp_path)
    payload["mode"] = "rest"
    payload.pop("input_path")
    payload["input_text"] = "这是中文长文。" * 2000

    response = client.post("/jobs", headers=headers, json=payload)

    assert response.status_code == 422
    assert "中文长文" in response.json()["detail"]
    assert "Batch" in response.json()["detail"]
    assert repository.list_jobs() == []


def test_cleaning_flag_is_ignored_for_pasted_job_text(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    original = "Title: The   Family\n\nCouncil forced the mafia boss to step down."
    payload = job_payload(tmp_path)
    payload.pop("input_path")
    payload["language"] = "en-US"
    payload["input_text"] = original
    payload["clean_redundant_whitespace"] = True

    response = client.post("/jobs", headers=headers, json=payload)

    assert response.status_code == 201
    job = repository.get_job(response.json()["id"])
    assert job.input_path.read_text(encoding="utf-8") == original
    assert job.subtitle_source_path is None


def test_cleaning_flag_is_ignored_for_file_job_text(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    original = "Title: The   Family\n\nCouncil forced the mafia boss to step down."
    source = tmp_path / "source.txt"
    source.write_text(original, encoding="utf-8")
    payload = job_payload(tmp_path)
    payload["input_path"] = str(source)
    payload["language"] = "en-US"
    payload["clean_redundant_whitespace"] = True

    response = client.post("/jobs", headers=headers, json=payload)

    assert response.status_code == 201
    job = repository.get_job(response.json()["id"])
    assert job.input_path == source
    assert job.subtitle_source_path is None


def test_create_job_rejects_missing_file_and_pasted_text(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    payload.pop("input_path")

    response = client.post("/jobs", headers=headers, json=payload)

    assert response.status_code == 422
    assert repository.list_jobs() == []


def test_dragon_hd_batch_job_is_rejected_before_submission(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    payload["mode"] = "batch"
    payload["language"] = "en-US"
    payload["voice"]["short_name"] = "en-US-Jenny:DragonHDLatestNeural"

    response = client.post("/jobs", headers=headers, json=payload)

    assert response.status_code == 422
    assert "仅支持实时 REST" in response.json()["detail"]
    assert repository.list_jobs() == []


def test_mai_voice_batch_job_is_allowed_as_experimental_probe(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    payload = job_payload(tmp_path)
    payload["mode"] = "batch"
    payload["language"] = "en-US"
    payload["voice"]["short_name"] = "en-US-Iris:MAI-Voice-1"

    response = client.post("/jobs", headers=headers, json=payload)

    assert response.status_code == 201
    body = response.json()
    assert body["batch_state"] == "experimental"
    assert body["supports_batch"] is True
    assert repository.list_jobs()


def test_cached_mai_batch_404_rejects_future_job(tmp_path: Path) -> None:
    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")
    cache.mark_unsupported(
        "southeastasia",
        "en-US-Iris:MAI-Voice-1",
        "audio-24khz-160kbitrate-mono-mp3",
        "Azure Speech returned HTTP 404",
    )
    client, headers, repository, _backend = make_client(
        tmp_path,
        batch_capability_cache=cache,
    )
    payload = job_payload(tmp_path)
    payload["mode"] = "batch"
    payload["language"] = "en-US"
    payload["voice"]["short_name"] = "en-US-Iris:MAI-Voice-1"

    response = client.post("/jobs", headers=headers, json=payload)

    assert response.status_code == 422
    assert "Batch 支持取决于当前区域和音色" in response.json()["detail"]
    assert "REST" in response.json()["detail"]
    assert repository.list_jobs() == []


def test_batch_auth_failure_cache_does_not_block_another_account(tmp_path: Path) -> None:
    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")
    client, headers, repository, _backend = make_client(
        tmp_path,
        batch_capability_cache=cache,
    )
    blocked_account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "blocked",
            "region": "southeastasia",
            "api_key": "blocked-secret",
        },
    ).json()["id"]
    healthy_account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "healthy",
            "region": "southeastasia",
            "api_key": "healthy-secret",
        },
    ).json()["id"]
    blocked_credential = repository.get_account(blocked_account_id).credential_id
    cache.mark_auth_failed(
        "southeastasia",
        "en-US-Iris:MAI-Voice-1",
        "audio-24khz-160kbitrate-mono-mp3",
        "HTTP 403",
        account_scope=blocked_credential,
    )
    payload = job_payload(tmp_path)
    payload["mode"] = "batch"
    payload["language"] = "en-US"
    payload["account_id"] = healthy_account_id
    payload["voice"]["short_name"] = "en-US-Iris:MAI-Voice-1"

    response = client.post("/jobs", headers=headers, json=payload)

    assert response.status_code == 201
    assert response.json()["batch_state"] == "experimental"


def test_pause_and_resume_flow(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    job_id = client.post("/jobs", headers=headers, json=job_payload(tmp_path)).json()["id"]

    paused = client.post(f"/jobs/{job_id}/pause", headers=headers)
    resumed = client.post(f"/jobs/{job_id}/resume", headers=headers)

    assert paused.status_code == 200
    assert paused.json()["status"] == "paused"
    assert resumed.status_code == 200
    assert resumed.json()["status"] == "queued"
    stages = repository.list_stage_attempts(job_id)
    assert [attempt.stage for attempt in stages] == ["paused", "queued"]


def test_account_key_is_saved_only_in_credential_store(tmp_path: Path) -> None:
    client, headers, repository, backend = make_client(tmp_path)

    response = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "生产账号",
            "region": "southeastasia",
            "api_key": "azure-secret-value",
        },
    )

    assert response.status_code == 201
    assert "azure-secret-value" not in response.text
    account = repository.get_account(response.json()["id"])
    assert account.display_name == "生产账号"
    assert backend.values[("SuPeiYin-Test", account.credential_id)] == "azure-secret-value"
    assert b"azure-secret-value" not in (tmp_path / "jobs.db").read_bytes()


def test_account_detail_includes_masked_key_and_usage_summary(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "usage account",
            "region": "southeastasia",
            "api_key": "1234567890abcdef",
        },
    ).json()["id"]
    repository.record_usage_event(
        account_id=account_id,
        job_id="job-1",
        scope="batch-submitted",
        characters=1_600_001,
        mode="batch",
        region="southeastasia",
        voice_name="zh-CN-XiaoqiuNeural",
    )

    response = client.get(f"/accounts/{account_id}", headers=headers)

    assert response.status_code == 200
    data = response.json()
    assert data["key_preview"] == "1234****cdef"
    assert data["usage"]["total_characters"] == 1_600_001
    assert data["usage"]["quota_characters"] == 2_000_000
    assert data["usage"]["warning_level"] == "warning"
    assert data["recent_usage"][0]["characters"] == 1_600_001
    assert "1234567890abcdef" not in response.text


def test_account_can_be_edited_and_secret_is_replaced_only_when_provided(tmp_path: Path) -> None:
    client, headers, repository, backend = make_client(tmp_path)
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "old name",
            "region": "eastus",
            "api_key": "old-secret",
        },
    ).json()["id"]
    credential_id = repository.get_account(account_id).credential_id

    renamed = client.patch(
        f"/accounts/{account_id}",
        headers=headers,
        json={
            "display_name": "new name",
            "region": "canadacentral",
            "enabled": False,
            "initial_billable_characters": 800_000,
            "quota_characters": 1_000_000,
            "reset_cycle": "monthly",
            "note": "June quota",
        },
    )
    rotated = client.patch(
        f"/accounts/{account_id}",
        headers=headers,
        json={"api_key": "new-secret"},
    )

    assert renamed.status_code == 200
    assert renamed.json()["display_name"] == "new name"
    assert renamed.json()["region"] == "canadacentral"
    assert renamed.json()["enabled"] is False
    assert renamed.json()["initial_billable_characters"] == 800_000
    assert renamed.json()["quota_characters"] == 1_000_000
    assert renamed.json()["reset_cycle"] == "monthly"
    assert renamed.json()["note"] == "June quota"
    rotated_account = repository.get_account(account_id)
    assert rotated_account.credential_id != credential_id
    assert backend.values[("SuPeiYin-Test", rotated_account.credential_id)] == "new-secret"
    assert ("SuPeiYin-Test", credential_id) not in backend.values
    assert "new-secret" not in rotated.text
    detail = client.get(f"/accounts/{account_id}", headers=headers).json()
    assert detail["usage"]["total_billable_characters"] == 800_000
    assert detail["usage"]["quota_characters"] == 1_000_000
    assert detail["usage"]["warning_level"] == "warning"


def test_account_key_rotation_clears_scoped_batch_capability_cache(tmp_path: Path) -> None:
    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")
    client, headers, repository, backend = make_client(
        tmp_path,
        batch_capability_cache=cache,
    )
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "rotating account",
            "region": "southeastasia",
            "api_key": "old-secret",
        },
    ).json()["id"]
    credential_id = repository.get_account(account_id).credential_id
    cache.mark_auth_failed(
        "southeastasia",
        "en-US-Iris:MAI-Voice-1",
        "audio-24khz-160kbitrate-mono-mp3",
        "HTTP 403",
        account_scope=credential_id,
    )

    response = client.patch(
        f"/accounts/{account_id}",
        headers=headers,
        json={"api_key": "new-secret"},
    )

    assert response.status_code == 200
    rotated_account = repository.get_account(account_id)
    assert rotated_account.credential_id != credential_id
    assert backend.values[("SuPeiYin-Test", rotated_account.credential_id)] == "new-secret"
    assert ("SuPeiYin-Test", credential_id) not in backend.values
    assert (
        cache.lookup(
            "southeastasia",
            "en-US-Iris:MAI-Voice-1",
            "audio-24khz-160kbitrate-mono-mp3",
            account_scope=credential_id,
        )
        is None
    )


def test_account_usage_summary_ledger_events_and_csv_are_available(tmp_path: Path) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "ledger account",
            "region": "southeastasia",
            "api_key": "ledger-secret",
        },
    ).json()["id"]
    payload = job_payload(tmp_path)
    payload["account_id"] = account_id
    job_id = client.post("/jobs", headers=headers, json=payload).json()["id"]
    repository.record_usage_event(
        account_id=account_id,
        job_id=job_id,
        scope="rest-chunk-0001",
        text_characters=10,
        azure_billable_chars=12,
        provider_reported_chars=11,
        mode="rest",
        region="southeastasia",
        voice_name="zh-CN-XiaoqiuNeural",
    )
    repository.record_usage_event(
        account_id=account_id,
        job_id="preview-1",
        scope="preview",
        text_characters=5,
        azure_billable_chars=7,
        mode="preview",
        region="southeastasia",
        voice_name="zh-CN-XiaoqiuNeural",
    )

    summary = client.get(f"/accounts/{account_id}/usage-summary", headers=headers)
    ledger = client.get(f"/accounts/{account_id}/usage-ledger", headers=headers)
    events = client.get(
        f"/accounts/{account_id}/usage-events?job_id={job_id}",
        headers=headers,
    )
    csv_response = client.get(f"/accounts/{account_id}/usage-ledger.csv", headers=headers)

    assert summary.status_code == 200
    assert summary.json()["total_text_characters"] == 15
    assert summary.json()["total_billable_characters"] == 19
    assert summary.json()["provider_reported_characters"] == 11
    assert summary.json()["preview_billable_characters"] == 7
    assert ledger.json()["total"] == 2
    assert ledger.json()["items"][0]["azure_billable_chars"] == 7
    assert ledger.json()["items"][1]["provider_reported_chars"] == 11
    assert events.json()[0]["scope"] == "rest-chunk-0001"
    assert events.json()[0]["provider_reported_chars"] == 11
    assert csv_response.status_code == 200
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert "job_id,job_name,mode" in csv_response.text
    assert "provider_reported_chars" in csv_response.text
    assert "preview-1" in csv_response.text


def test_account_usage_adjustment_and_manual_period_reset_are_available(
    tmp_path: Path,
) -> None:
    client, headers, repository, _backend = make_client(tmp_path)
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "manual ledger",
            "region": "southeastasia",
            "api_key": "ledger-secret",
            "reset_cycle": "manual",
        },
    ).json()["id"]
    payload = job_payload(tmp_path)
    payload["account_id"] = account_id
    job_id = client.post("/jobs", headers=headers, json=payload).json()["id"]
    repository.record_usage_event(
        account_id=account_id,
        job_id=job_id,
        scope="rest-chunk-0001",
        text_characters=100,
        azure_billable_chars=120,
        mode="rest",
        region="southeastasia",
        voice_name="zh-CN-XiaoqiuNeural",
    )

    adjusted = client.post(
        f"/accounts/{account_id}/usage-adjustments",
        headers=headers,
        json={"characters": -20, "note": "portal reconciliation"},
    )
    reset = client.post(
        f"/accounts/{account_id}/quota-periods/reset",
        headers=headers,
        json={"opening_balance": 30, "timezone": "Asia/Shanghai"},
    )
    summary = client.get(f"/accounts/{account_id}/usage-summary", headers=headers)

    assert adjusted.status_code == 201
    assert adjusted.json()["adjustment_characters"] == -20
    assert adjusted.json()["note"] == "portal reconciliation"
    assert reset.status_code == 201
    assert reset.json()["opening_balance"] == 30
    assert reset.json()["timezone"] == "Asia/Shanghai"
    assert summary.json()["quota_period"] == reset.json()["id"]
    assert summary.json()["total_billable_characters"] == 30


def test_job_preflight_ignores_removed_cleaning_flag(tmp_path: Path) -> None:
    client, headers, _repository, _backend = make_client(tmp_path)
    raw_text = "  Hello     world\n\n\n中文  "

    response = client.post(
        "/jobs/preflight",
        headers=headers,
        json={
            "language": "zh-CN",
            "input_text": raw_text,
            "clean_redundant_whitespace": True,
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["raw_text_characters"] == len(raw_text)
    assert body["cleaned_text"] == raw_text
    assert body["cleaned_text_characters"] == len(raw_text)
    assert body["estimated_billable_characters"] == len("  Hello     world\n\n\n  ") + 4
    assert body["estimated_savings"] == 0
    assert body["source_qa_warnings"] == []


def test_job_preflight_checks_output_account_voice_mode_and_runtime(
    tmp_path: Path,
    monkeypatch,
) -> None:
    client, headers, _repository, _backend = make_client(tmp_path)
    monkeypatch.setattr(
        "supeiyin.diagnostics.preflight.AlignmentRuntimeManager.status",
        lambda _self: SimpleNamespace(
            ready=True,
            message="runtime ok",
            alignment_device="cuda",
            device_name="RTX 4060",
        ),
    )
    monkeypatch.setattr(
        "supeiyin.diagnostics.preflight.probe_azure_network",
        lambda region: {
            "status": "ok",
            "detail": f"Azure endpoint reachable; region={region}",
            "region": region,
        },
    )
    output_dir = tmp_path / "output"

    response = client.post(
        "/jobs/preflight",
        headers=headers,
        json={
            "language": "en-US",
            "input_text": "A production preflight sample.",
            "account_id": "account-1",
            "mode": "batch",
            "output_dir": str(output_dir),
            "task_name": "sample",
            "subtitle_requested": True,
            "voice": {
                "short_name": "en-US-Nova:DragonHDLatestNeural",
                "output_format": "audio-24khz-160kbitrate-mono-mp3",
            },
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["checks"]["output"]["status"] == "ok"
    assert body["checks"]["account"]["credential_available"] is True
    assert body["checks"]["voice_mode"]["status"] == "danger"
    assert body["checks"]["subtitle_runtime"]["device"] == "cuda"
    assert body["checks"]["transport"]["status"] == "ok"
    assert body["checks"]["azure_network"]["status"] == "ok"
    assert body["checks"]["azure_network"]["region"] == "southeastasia"
    assert body["ready"] is False


@pytest.mark.asyncio
async def test_job_preflight_does_not_block_health_requests(
    tmp_path: Path,
    monkeypatch,
) -> None:
    input_path = tmp_path / "story.txt"
    input_path.write_text("テスト原稿", encoding="utf-8")

    def slow_read_document(_input_path):
        time.sleep(0.25)
        return "テスト原稿"

    monkeypatch.setattr("supeiyin.diagnostics.preflight.read_document", slow_read_document)
    sync_client, headers, _repository, _backend = make_client(tmp_path)
    transport = httpx.ASGITransport(app=sync_client.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers=headers,
    ) as client:
        started = time.perf_counter()
        preflight = asyncio.create_task(
            client.post(
                "/jobs/preflight",
                json={"language": "ja-JP", "input_path": str(input_path)},
            )
        )
        await asyncio.sleep(0.02)
        event_loop_delay = time.perf_counter() - started
        health_response = await client.get("/health")
        preflight_response = await preflight

    assert health_response.status_code == 200
    assert event_loop_delay < 0.15
    assert preflight_response.status_code == 200


def test_job_preflight_reports_source_qa_warnings(tmp_path: Path) -> None:
    client, headers, _repository, _backend = make_client(tmp_path)

    response = client.post(
        "/jobs/preflight",
        headers=headers,
        json={
            "language": "ja-JP",
            "input_text": "私は1300万元を受け取った。その後、一億三千万円を投資した。“未完",
        },
    )

    assert response.status_code == 200
    warnings = response.json()["source_qa_warnings"]
    assert any("货币单位混用" in item for item in warnings)
    assert any("引号数量不匹配" in item for item in warnings)


def test_delete_account_removes_database_record_and_stored_credential(tmp_path: Path) -> None:
    client, headers, repository, backend = make_client(tmp_path)
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "account to delete",
            "region": "southeastasia",
            "api_key": "delete-secret",
        },
    ).json()["id"]
    credential_id = repository.get_account(account_id).credential_id

    response = client.delete(f"/accounts/{account_id}", headers=headers)
    listed = client.get("/accounts", headers=headers)

    assert response.status_code == 204
    assert all(account["id"] != account_id for account in listed.json())
    assert all(account.id != account_id for account in repository.list_accounts())
    assert ("SuPeiYin-Test", credential_id) not in backend.values


def test_account_connection_and_voice_list_use_stored_credential(tmp_path: Path) -> None:
    seen: list[tuple[str, str]] = []

    class FakeCatalog:
        async def list_voices(self) -> list[AzureVoice]:
            return [
                AzureVoice(
                    short_name="zh-CN-XiaoqiuNeural",
                    locale="zh-CN",
                    gender="Female",
                    local_name="晓秋",
                    voice_type="Neural",
                    styles=("chat",),
                )
            ]

    def factory(api_key: str, region: str):
        seen.append((api_key, region))
        return FakeCatalog()

    client, headers, _repository, _backend = make_client(
        tmp_path,
        voice_catalog_factory=factory,
    )
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "生产账号",
            "region": "southeastasia",
            "api_key": "stored-secret",
        },
    ).json()["id"]

    tested = client.post(f"/accounts/{account_id}/test", headers=headers)
    voices = client.get(f"/accounts/{account_id}/voices", headers=headers)

    assert tested.json() == {
        "ok": True,
        "voice_count": 1,
        "status": "ok",
        "tone": "ok",
        "label": "Azure account available",
        "detail": "1 voices available; quota is normal",
        "last_error": None,
    }
    assert voices.json()[0]["short_name"] == "zh-CN-XiaoqiuNeural"
    assert seen == [
        ("stored-secret", "southeastasia"),
        ("stored-secret", "southeastasia"),
    ]


def test_cached_voice_catalog_returns_before_slow_azure_refresh(tmp_path: Path) -> None:
    azure_calls = 0

    class SlowAfterFirstCatalog:
        async def list_voices(self) -> list[AzureVoice]:
            nonlocal azure_calls
            azure_calls += 1
            await asyncio.sleep(0.25)
            return [
                AzureVoice(
                    short_name="en-US-CachedNeural",
                    locale="en-US",
                    gender="Female",
                    local_name="Cached",
                    voice_type="Neural",
                )
            ]

    client, headers, _repository, _backend = make_client(
        tmp_path,
        voice_catalog_factory=lambda _api_key, _region: SlowAfterFirstCatalog(),
    )

    live = client.get("/accounts/account-1/voices", headers=headers)
    started = time.perf_counter()
    cached = client.get(
        "/accounts/account-1/voices?refresh=false",
        headers=headers,
    )
    elapsed = time.perf_counter() - started

    assert live.status_code == 200
    assert cached.status_code == 200
    assert cached.json() == live.json()
    assert elapsed < 0.1

    diagnostics = client.get("/diagnostics/support", headers=headers).json()
    stages = diagnostics["startup_timings"]["stages"]
    assert stages["credential_decrypt"]["count"] == 1
    assert stages["cached_voices_read"]["count"] == 1
    assert stages["voices_list"]["count"] == 1
    assert stages["voices_list"]["latest_ms"] >= 200
    assert stages["azure_account_health"]["count"] == 1
    assert stages["azure_account_health"]["latest_ms"] >= 200
    assert azure_calls == 1


def test_voice_catalog_cache_survives_restart_and_ignores_malformed_entries(
    tmp_path: Path,
) -> None:
    class LiveCatalog:
        async def list_voices(self) -> list[AzureVoice]:
            return [
                AzureVoice(
                    short_name="en-US-PersistedNeural",
                    locale="en-US",
                    gender="Female",
                    local_name="Persisted",
                    voice_type="Neural",
                )
            ]

    first, headers, _repository, _backend = make_client(
        tmp_path,
        voice_catalog_factory=lambda _api_key, _region: LiveCatalog(),
    )
    assert first.get("/accounts/account-1/voices", headers=headers).status_code == 200

    class AzureMustNotRun:
        async def list_voices(self) -> list[AzureVoice]:
            raise AssertionError("cache-only restart must not call Azure")

    restarted, restarted_headers, _repository, _backend = make_client(
        tmp_path,
        voice_catalog_factory=lambda _api_key, _region: AzureMustNotRun(),
    )
    cached = restarted.get(
        "/accounts/account-1/voices?refresh=false",
        headers=restarted_headers,
    )
    assert cached.status_code == 200
    assert cached.json()[0]["short_name"] == "en-US-PersistedNeural"

    (tmp_path / "voice-catalog-cache.json").write_text(
        '{"schema_version":1,"accounts":[]}',
        encoding="utf-8",
    )
    malformed = restarted.get(
        "/accounts/account-1/voices?refresh=false",
        headers=restarted_headers,
    )
    assert malformed.status_code == 200
    assert malformed.json() == []


def test_account_health_classifies_authentication_and_network_errors(
    tmp_path: Path,
) -> None:
    class AuthCatalog:
        async def list_voices(self) -> list[AzureVoice]:
            raise AuthenticationError()

    class NetworkCatalog:
        async def list_voices(self) -> list[AzureVoice]:
            raise NetworkConnectError("proxy timeout")

    def auth_factory(_api_key: str, _region: str):
        return AuthCatalog()

    client, headers, _repository, _backend = make_client(
        tmp_path,
        voice_catalog_factory=auth_factory,
    )
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "bad key",
            "region": "canadacentral",
            "api_key": "stored-secret",
        },
    ).json()["id"]

    invalid = client.post(f"/accounts/{account_id}/test", headers=headers)

    assert invalid.status_code == 200
    assert invalid.json()["ok"] is False
    assert invalid.json()["status"] == "invalid_key"
    assert invalid.json()["tone"] == "danger"
    assert "key or region" in invalid.json()["last_error"]

    def network_factory(_api_key: str, _region: str):
        return NetworkCatalog()

    client, headers, _repository, _backend = make_client(
        tmp_path,
        voice_catalog_factory=network_factory,
    )
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "network maybe",
            "region": "canadacentral",
            "api_key": "stored-secret",
        },
    ).json()["id"]

    unknown = client.post(f"/accounts/{account_id}/test", headers=headers)

    assert unknown.status_code == 200
    assert unknown.json()["ok"] is False
    assert unknown.json()["status"] == "unreachable"
    assert unknown.json()["tone"] == "warning"
    assert unknown.json()["last_error"] == "proxy timeout"


def test_account_health_preserves_batch_endpoint_auth_message(tmp_path: Path) -> None:
    class BatchAuthCatalog:
        async def list_voices(self) -> list[AzureVoice]:
            raise AuthenticationError(
                "Azure Batch endpoint rejected this key/region; REST voice list may still work"
            )

    def factory(_api_key: str, _region: str):
        return BatchAuthCatalog()

    client, headers, _repository, _backend = make_client(
        tmp_path,
        voice_catalog_factory=factory,
    )
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "batch auth",
            "region": "switzerlandnorth",
            "api_key": "stored-secret",
        },
    ).json()["id"]

    response = client.post(f"/accounts/{account_id}/test", headers=headers)

    assert response.status_code == 200
    assert response.json()["status"] == "invalid_key"
    assert "Batch endpoint" in response.json()["last_error"]


def test_preview_voice_uses_stored_credential_returns_audio_path_and_records_usage(
    tmp_path: Path,
    monkeypatch,
) -> None:
    seen: dict[str, object] = {}

    class FakeSynthesizer:
        def __init__(self, api_key: str, region: str) -> None:
            seen["api_key"] = api_key
            seen["region"] = region

        async def synthesize(self, *, ssml: str, output_path: Path, output_format):
            output_path.write_bytes(b"preview-audio")
            seen["ssml"] = ssml
            seen["output_format"] = output_format.value
            return RestResult(output_path, output_path.stat().st_size, "request-preview", 0.1)

    monkeypatch.setattr("supeiyin.api.app.RestSynthesizer", FakeSynthesizer)
    client, headers, repository, _backend = make_client(tmp_path)
    account_id = client.post(
        "/accounts",
        headers=headers,
        json={
            "display_name": "preview account",
            "region": "eastus",
            "api_key": "preview-secret",
        },
    ).json()["id"]

    response = client.post(
        f"/accounts/{account_id}/preview",
        headers=headers,
        json={
            "language": "en-US",
            "text": "Preview this voice.",
            "voice": {
                "short_name": "en-US-Iris:MAI-Voice-2",
                "output_format": "audio-24khz-160kbitrate-mono-mp3",
                "rate": 1.0,
                "pitch_hz": 0,
                "volume": 1.0,
                "style": "default",
                "style_degree": 1.0,
            },
        },
    )

    payload = response.json()
    assert response.status_code == 200
    assert Path(payload["audio_path"]).is_file()
    assert payload["request_id"] == "request-preview"
    assert seen["api_key"] == "preview-secret"
    assert seen["region"] == "eastus"
    assert "en-US-Iris:MAI-Voice-2" in str(seen["ssml"])
    assert seen["output_format"] == "audio-24khz-160kbitrate-mono-mp3"
    assert "preview-secret" not in response.text
    summary = repository.account_usage_summary(account_id)
    events = repository.list_account_usage_events(account_id, limit=5)
    assert summary.preview_billable_characters == len("Preview this voice.")
    assert events[0].mode == "preview"
    assert events[0].scope == "preview"
    assert events[0].request_id == "request-preview"


def test_preview_voice_rejects_text_over_200_characters(tmp_path: Path) -> None:
    client, headers, _repository, _backend = make_client(tmp_path)

    response = client.post(
        "/accounts/missing-account/preview",
        headers=headers,
        json={
            "language": "zh-CN",
            "text": "试" * 201,
            "voice": {
                "short_name": "zh-CN-XiaoqiuNeural",
                "output_format": "audio-24khz-160kbitrate-mono-mp3",
                "rate": 1.0,
                "pitch_hz": 0,
                "volume": 1.0,
                "style": "default",
                "style_degree": 1.0,
            },
        },
    )

    assert response.status_code == 422


def test_create_job_is_submitted_to_background_manager(tmp_path: Path) -> None:
    submitted: list[str] = []

    class FakeManager:
        def submit(self, job_id: str) -> None:
            submitted.append(job_id)

    client, headers, _repository, _backend = make_client(
        tmp_path,
        job_manager=FakeManager(),
    )

    created = client.post("/jobs", headers=headers, json=job_payload(tmp_path))

    assert submitted == [created.json()["id"]]


def test_selected_file_is_durably_accepted_before_long_cjk_preflight(
    tmp_path: Path,
    monkeypatch,
) -> None:
    class FakeManager:
        def submit(self, _job_id: str) -> None:
            return None

    cache = BatchCapabilityCache(tmp_path / "batch-capabilities.json")
    cache.mark_supported(
        "southeastasia",
        "zh-CN-XiaoqiuNeural",
        "audio-24khz-160kbitrate-mono-mp3",
        "verified Batch support",
        account_scope="credential-account-1",
    )
    client, headers, repository, _backend = make_client(
        tmp_path,
        job_manager=FakeManager(),
        batch_capability_cache=cache,
    )
    source = tmp_path / "story.txt"
    source.write_text("这是后台预检的长文稿。" * 1_000, encoding="utf-8")

    payload = job_payload(tmp_path)
    payload["client_request_id"] = "accepted-before-preflight"

    started = time.perf_counter()
    response = client.post("/jobs", headers=headers, json=payload)
    elapsed = time.perf_counter() - started

    assert response.status_code == 201
    assert elapsed < 0.25
    stored = repository.get_job(response.json()["id"])
    assert stored.status == JobStatus.QUEUED
    command = repository.get_job_command("synthesis", "accepted-before-preflight")
    assert command is not None
    assert command["queue_reason"] == "accepted"
    assert command["queue_since"] == command["accepted_at"]
    response_queue = response.json()["queue"]
    assert response_queue["queue_since"] == command["accepted_at"]
    assert response_queue["local_stage"] == "accepted"
    assert response_queue["remote_stage"] == "not_started"
    assert response_queue["artifact_stage"] == "pending"


def test_cancel_retry_recover_and_subtitle_routes_delegate_to_manager(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "jobs.db")
    backend = MemoryKeyring()
    credentials = CredentialStore(service="SuPeiYin-Test", backend=backend)
    repository.create_account(
        AzureAccount(
            id="account-1",
            display_name="默认测试账号",
            region="southeastasia",
            credential_id="credential-account-1",
        )
    )
    backend.set_password("SuPeiYin-Test", "credential-account-1", "azure-secret")
    calls: list[tuple] = []

    class FakeManager:
        def submit(self, _job_id: str) -> None:
            pass

        def cancel(self, job_id: str):
            calls.append(("cancel", job_id))
            job = repository.get_job(job_id)
            job.status = JobStatus.CANCELLED
            repository.save_job(job)
            return job

        def retry(self, job_id: str):
            calls.append(("retry", job_id))
            job = repository.get_job(job_id)
            job.status = JobStatus.QUEUED
            repository.save_job(job)
            return job

        def recover_missing(self, job_id: str):
            calls.append(("recover_missing", job_id))
            job = repository.get_job(job_id)
            job.status = JobStatus.QUEUED
            repository.save_job(job)
            return job

        def save_locked_artifact_as(self, job_id: str, destination_path: Path):
            calls.append(("save_locked_artifact_as", job_id, str(destination_path)))
            return repository.get_job(job_id)

        def rebuild_subtitles(
            self,
            job_id: str,
            *,
            force_local: bool = False,
            clear_cache: bool = False,
            low_confidence_only: bool = False,
            relayout_only: bool = False,
        ):
            calls.append(
                (
                    "rebuild_subtitles",
                    job_id,
                    force_local,
                    clear_cache,
                    low_confidence_only,
                    relayout_only,
                )
            )
            job = repository.get_job(job_id)
            job.status = JobStatus.SUBTITLING
            repository.save_job(job)
            return job

        def preview_subtitle_recovery(self, job_id: str, **options):
            calls.append(("preview_subtitle_recovery", job_id, options))
            return {
                "failure_class": "mapping_ambiguous",
                "provider_strategy": "local_forced_alignment",
                "mapping_strategy": "windowed_monotonic_mapping_v2",
                "layout_strategy": "language_aware_layout_v2",
                "changed_dimensions": ["provider", "mapping_strategy"],
                "estimated_scope": "仅重做异常分段：#2",
                "retry_sequences": [2],
                "fingerprint": "plan-fingerprint",
            }

        def delete(self, job_id: str) -> None:
            calls.append(("delete", job_id))
            repository.delete_job(job_id)

    app = create_app(
        repository=repository,
        session_token="session-secret",
        credential_store=credentials,
        job_manager=FakeManager(),
    )
    client = TestClient(app)
    headers = {"Authorization": "Bearer session-secret"}
    job_id = client.post("/jobs", headers=headers, json=job_payload(tmp_path)).json()["id"]

    cancelled = client.post(f"/jobs/{job_id}/cancel", headers=headers)
    retried = client.post(f"/jobs/{job_id}/retry", headers=headers)
    recovered = client.post(f"/jobs/{job_id}/recover-missing", headers=headers)
    subtitling = client.post(
        f"/jobs/{job_id}/subtitles",
        headers=headers,
        json={
            "force_local": True,
            "clear_cache": True,
            "low_confidence_only": True,
            "relayout_only": True,
        },
    )
    recovery_plan = client.post(
        f"/jobs/{job_id}/subtitles/recovery-plan",
        headers=headers,
        json={"force_local": True, "low_confidence_only": True},
    )
    saved_as = client.post(
        f"/jobs/{job_id}/artifacts/save-as",
        headers=headers,
        json={"destination_path": str(tmp_path / "alternate" / "audio.mp3")},
    )
    deleted = client.delete(f"/jobs/{job_id}", headers=headers)

    assert cancelled.json()["status"] == "cancelled"
    assert retried.json()["status"] == "queued"
    assert recovered.json()["status"] == "queued"
    assert subtitling.json()["status"] == "subtitling"
    assert recovery_plan.json()["estimated_scope"] == "仅重做异常分段：#2"
    assert saved_as.status_code == 200
    assert deleted.status_code == 204
    assert calls == [
        ("cancel", job_id),
        ("retry", job_id),
        ("recover_missing", job_id),
        ("rebuild_subtitles", job_id, True, True, True, True),
        (
            "preview_subtitle_recovery",
            job_id,
            {
                "force_local": True,
                "clear_cache": False,
                "low_confidence_only": True,
                "relayout_only": False,
            },
        ),
        (
            "save_locked_artifact_as",
            job_id,
            str(tmp_path / "alternate" / "audio.mp3"),
        ),
        ("delete", job_id),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["/jobs", "/subtitle-jobs"])
async def test_disconnected_create_keeps_source_and_dispatches_once(tmp_path, monkeypatch, route):
    dispatched = []

    class Manager:
        def submit(self, job_id):
            dispatched.append(job_id)

        prepare_subtitle_import = submit

    client, headers, repo, _ = make_client(tmp_path, job_manager=Manager())
    payload = job_payload(tmp_path)
    payload.pop("input_path")
    if route == "/subtitle-jobs":
        audio = tmp_path / "local.mp3"
        audio.write_bytes(b"test stub")
        payload = {k: payload[k] for k in ("display_name", "language", "output_dir")}
        payload["audio_path"] = str(audio)
    payload.update(input_text="must survive", client_request_id="cancel-after-commit")
    committed, release = threading.Event(), threading.Event()
    create = repo.create_job

    def gated_create(*args, **kwargs):
        result = create(*args, **kwargs)
        committed.set()
        release.wait(5)
        return result

    monkeypatch.setattr(repo, "create_job", gated_create)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app), base_url="http://test", headers=headers
    ) as http:
        request = asyncio.create_task(http.post(route, json=payload))
        try:
            assert await asyncio.to_thread(committed.wait, 3)
            request.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        replay = await http.post(route, json=payload)
    assert replay.status_code == 201
    job = repo.get_job(replay.json()["id"])
    assert job.input_path.read_text(encoding="utf-8") == "must survive"
    assert dispatched == [job.id]
