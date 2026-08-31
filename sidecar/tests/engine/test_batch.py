import httpx
import pytest

from supeiyin.engine.batch import BatchClient
from supeiyin.engine.errors import (
    AuthenticationError,
    BatchJobExpiredError,
    BatchRemoteConflictError,
    BatchSynthesisError,
    BatchVoiceUnsupportedError,
)


@pytest.mark.asyncio
async def test_existing_batch_id_is_resumed_without_new_submission() -> None:
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "PUT":
            raise AssertionError("resume must not submit a new synthesis")
        return httpx.Response(
            200,
            json={
                "id": "existing-id",
                "status": "Succeeded",
                "outputs": {"result": "https://download.example/result.zip?sig=secret"},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient("secret-key", "eastus", client=client)
        result = await batch.wait_for_result(
            "existing-id",
            poll_interval_seconds=0,
            timeout_seconds=1,
        )

    assert methods == ["GET"]
    assert result.synthesis_id == "existing-id"
    assert result.result_url.startswith("https://download.example/result.zip")


@pytest.mark.asyncio
async def test_reconcile_adopts_existing_operation_and_returns_none_for_missing() -> None:
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit("/", 1)[-1])
        if request.url.path.endswith("missing"):
            return httpx.Response(404, json={"error": {"message": "not found"}})
        return httpx.Response(200, json={"id": "adopt-me", "status": "Running"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient("secret-key", "eastus", client=client)
        adopted = await batch.reconcile("adopt-me")
        missing = await batch.reconcile("missing")

    assert adopted is not None
    assert adopted["status"] == "Running"
    assert missing is None
    assert calls == ["adopt-me", "missing"]


@pytest.mark.asyncio
async def test_batch_result_extracts_provider_reported_billing_characters() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "billing-id",
                "status": "Succeeded",
                "outputs": {"result": "https://download.example/result.zip?sig=secret"},
                "properties": {"billingDetails": {"billableCharacters": 12345}},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient("secret-key", "eastus", client=client)
        result = await batch.wait_for_result(
            "billing-id",
            poll_interval_seconds=0,
            timeout_seconds=1,
        )

    assert result.provider_reported_chars == 12_345


@pytest.mark.asyncio
async def test_batch_remote_failure_preserves_provider_diagnostics() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"apim-request-id": "batch-poll-123"},
            json={
                "id": "failed-id",
                "status": "Failed",
                "properties": {
                    "error": {
                        "code": "BadRequest",
                        "message": "Bad MAI Request: missing_speaker_a USP state: TurnStarted",
                    }
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient("secret-key", "eastus", client=client)

        with pytest.raises(BatchSynthesisError) as exc_info:
            await batch.wait_for_result(
                "failed-id",
                poll_interval_seconds=0,
                timeout_seconds=1,
            )

    error = exc_info.value
    assert error.code == "BATCH_REMOTE_FAILED"
    assert error.synthesis_id == "failed-id"
    assert error.provider_code == "BadRequest"
    assert "missing_speaker_a" in error.provider_message
    assert error.request_id == "batch-poll-123"
    assert "missing_speaker_a" in str(error)


@pytest.mark.asyncio
async def test_submit_rejects_payload_over_local_safety_limit() -> None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: None)) as client:
        batch = BatchClient("secret-key", "eastus", client=client, max_payload_bytes=128)

        with pytest.raises(ValueError, match="payload exceeds"):
            await batch.submit("new-id", {"inputs": [{"content": "x" * 500}]})


@pytest.mark.asyncio
async def test_submit_retries_transient_connection_failures() -> None:
    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise httpx.ConnectError("temporary route failure", request=request)
        return httpx.Response(201)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient(
            "secret-key",
            "canadacentral",
            client=client,
            request_attempts=3,
            retry_base_seconds=0,
        )
        await batch.submit("retry-id", {"inputs": [{"content": "hello"}]})

    assert attempts == 3


@pytest.mark.asyncio
async def test_duplicate_batch_create_adopts_same_identity_after_409() -> None:
    methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "PUT":
            return httpx.Response(409, json={"error": {"message": "already exists"}})
        return httpx.Response(
            200,
            json={
                "id": "same-id",
                "status": "Running",
                "description": "SuPeiYin/identity-a/job-1/name",
            },
        )

    payload = {"description": "SuPeiYin/identity-a/job-1/name", "inputs": []}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient("secret-key", "eastus", client=client)
        await batch.submit("same-id", payload)

    assert methods == ["PUT", "GET"]


@pytest.mark.asyncio
async def test_duplicate_batch_create_rejects_visible_identity_conflict() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(409, json={"error": {"message": "already exists"}})
        return httpx.Response(
            200,
            json={
                "id": "same-id",
                "status": "Running",
                "description": "SuPeiYin/identity-b/job-1/name",
            },
        )

    payload = {"description": "SuPeiYin/identity-a/job-1/name", "inputs": []}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient("secret-key", "eastus", client=client)
        with pytest.raises(BatchRemoteConflictError):
            await batch.submit("same-id", payload)


@pytest.mark.asyncio
async def test_duplicate_batch_create_rejects_missing_remote_identity() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            return httpx.Response(409, json={"error": {"message": "already exists"}})
        return httpx.Response(
            200,
            json={"id": "same-id", "status": "Running"},
        )

    payload = {"description": "SuPeiYin/identity-a/job-1/name", "inputs": []}
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient("secret-key", "eastus", client=client)
        with pytest.raises(BatchRemoteConflictError):
            await batch.submit("same-id", payload)


@pytest.mark.asyncio
async def test_submit_404_reports_batch_voice_region_unsupported() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "not found"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient("secret-key", "westus3", client=client)

        with pytest.raises(BatchVoiceUnsupportedError) as exc_info:
            await batch.submit("missing-combo", {"inputs": [{"content": "hello"}]})

    assert exc_info.value.code == "BATCH_VOICE_UNSUPPORTED"
    assert "当前 region/音色不支持 Batch" in str(exc_info.value)


@pytest.mark.asyncio
async def test_poll_404_reports_expired_job_not_unsupported_voice() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            headers={"apim-request-id": "expired-request"},
            json={"error": {"message": "synthesis not found"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient("secret-key", "westus3", client=client)

        with pytest.raises(BatchJobExpiredError) as exc_info:
            await batch.wait_for_result(
                "expired-synthesis",
                poll_interval_seconds=0,
                timeout_seconds=1,
            )

    assert exc_info.value.code == "BATCH_JOB_EXPIRED"
    assert exc_info.value.request_id == "expired-request"
    assert "expired-synthesis" in str(exc_info.value)


@pytest.mark.asyncio
async def test_submit_403_preserves_batch_auth_diagnostics() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"apim-request-id": "request-403"},
            json={"error": {"code": "Forbidden", "message": "resource disabled"}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient("secret-key", "southeastasia", client=client)

        with pytest.raises(AuthenticationError) as exc_info:
            await batch.submit("auth-failed", {"inputs": [{"content": "hello"}]})

    assert exc_info.value.status_code == 403
    assert exc_info.value.request_id == "request-403"
    assert "resource disabled" in exc_info.value.response_excerpt
    assert "HTTP 403" in str(exc_info.value)


@pytest.mark.asyncio
async def test_polling_timeout_is_retryable_batch_pending_error() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "slow-id", "status": "Running"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        batch = BatchClient("secret-key", "eastus", client=client)

        with pytest.raises(TimeoutError, match="仍在处理中"):
            await batch.wait_for_result(
                "slow-id",
                poll_interval_seconds=0,
                timeout_seconds=0.01,
            )
