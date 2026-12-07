from __future__ import annotations

import asyncio
import json
import ssl
import time
from dataclasses import dataclass

import httpx

from supeiyin.engine.errors import (
    AuthenticationError,
    AzureServiceError,
    BatchJobExpiredError,
    BatchRemoteConflictError,
    BatchSynthesisError,
    BatchVoiceUnsupportedError,
    NetworkConnectError,
    NetworkReadError,
    RateLimitError,
)


def _identity_from_description(value: object) -> str | None:
    text = str(value or "")
    parts = text.split("/")
    if len(parts) >= 2 and parts[0] == "SuPeiYin" and parts[1]:
        return parts[1]
    return None


def payload_identity(encoded_payload: bytes) -> str | None:
    try:
        payload = json.loads(encoded_payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return _identity_from_description(payload.get("description"))


@dataclass(frozen=True, slots=True)
class BatchResult:
    synthesis_id: str
    result_url: str
    elapsed_seconds: float
    provider_reported_chars: int | None = None


class BatchClient:
    def __init__(
        self,
        api_key: str,
        region: str,
        *,
        client: httpx.AsyncClient | None = None,
        max_payload_bytes: int = 1_800_000,
        request_attempts: int = 4,
        retry_base_seconds: float = 1.5,
    ) -> None:
        self._api_key = api_key
        self.region = region
        self._client = client
        self.max_payload_bytes = max_payload_bytes
        self.request_attempts = max(1, int(request_attempts))
        self.retry_base_seconds = max(0.0, float(retry_base_seconds))
        self.base_url = (
            f"https://{region}.api.cognitive.microsoft.com/texttospeech/batchsyntheses"
        )

    async def submit(self, synthesis_id: str, payload: dict[str, object]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > self.max_payload_bytes:
            raise ValueError(
                f"Batch payload exceeds local safety limit: {len(encoded)} > "
                f"{self.max_payload_bytes} bytes"
            )
        await self._with_client(self._submit, synthesis_id, encoded)

    async def reconcile(self, synthesis_id: str) -> dict[str, object] | None:
        """Return an existing remote operation, or ``None`` when it is absent.

        This is used after an ambiguous PUT timeout.  A retry first adopts a
        confirmed operation instead of creating a second Azure submission.
        """

        try:
            return await self._with_client(self._get_status, synthesis_id)
        except BatchJobExpiredError:
            return None

    async def wait_for_result(
        self,
        synthesis_id: str,
        *,
        poll_interval_seconds: float = 8,
        timeout_seconds: float = 1_800,
    ) -> BatchResult:
        started = time.monotonic()
        deadline = started + timeout_seconds
        while time.monotonic() < deadline:
            data = await self._with_client(self._get_status, synthesis_id)
            status = str(data.get("status") or "Unknown")
            if status == "Succeeded":
                result_url = str((data.get("outputs") or {}).get("result") or "")
                if not result_url:
                    raise BatchSynthesisError(
                        "Azure Batch succeeded without a result URL",
                        synthesis_id=synthesis_id,
                    )
                return BatchResult(
                    synthesis_id=synthesis_id,
                    result_url=result_url,
                    elapsed_seconds=time.monotonic() - started,
                    provider_reported_chars=self._extract_billing_characters(data),
                )
            if status == "Failed":
                details = self._extract_failure_details(data)
                raise BatchSynthesisError(
                    "Azure Batch synthesis failed",
                    synthesis_id=synthesis_id,
                    provider_code=details["provider_code"],
                    provider_message=details["provider_message"],
                    status=status,
                    request_id=details["request_id"],
                    response_excerpt=details["response_excerpt"],
                )
            await asyncio.sleep(poll_interval_seconds)
        raise TimeoutError(f"Azure Batch 仍在处理中，可稍后继续查询: {synthesis_id}")

    async def _with_client(self, operation, *args):
        if self._client is not None:
            return await operation(self._client, *args)
        timeout = httpx.Timeout(connect=20, read=60, write=60, pool=30)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            return await operation(client, *args)

    async def _submit(
        self,
        client: httpx.AsyncClient,
        synthesis_id: str,
        encoded_payload: bytes,
    ) -> None:
        response = await self._request(
            client,
            "PUT",
            synthesis_id,
            content=encoded_payload,
            headers={"Content-Type": "application/json"},
        )
        if response.status_code == 409:
            # Azure may have accepted the first PUT and return 409 for a
            # duplicate create.  Reconcile the object before deciding whether
            # it is safe to adopt; a visible identity mismatch is a hard stop.
            existing = await self._get_status(client, synthesis_id)
            expected_identity = str(payload_identity(encoded_payload) or "")
            actual_identity = self._remote_identity(existing)
            if expected_identity and actual_identity != expected_identity:
                raise BatchRemoteConflictError(
                    synthesis_id,
                    expected_identity=expected_identity,
                    actual_identity=actual_identity or "missing",
                )
            return
        if response.status_code not in {200, 201, 202}:
            self._raise_for_status(
                response,
                operation="submit",
                synthesis_id=synthesis_id,
            )

    async def _get_status(
        self,
        client: httpx.AsyncClient,
        synthesis_id: str,
    ) -> dict[str, object]:
        response = await self._request(client, "GET", synthesis_id)
        self._raise_for_status(
            response,
            operation="poll",
            synthesis_id=synthesis_id,
        )
        payload = response.json()
        if not isinstance(payload, dict):
            raise BatchSynthesisError(
                "Azure Batch returned an invalid status payload",
                synthesis_id=synthesis_id,
                provider_code="INVALID_STATUS_PAYLOAD",
                provider_message="status response was not a JSON object",
                request_id=self._request_id(response),
                response_excerpt=self._response_excerpt(response),
            )
        # Keep transport evidence alongside the decoded provider payload. The
        # private key is never sent back to Azure and is ignored by billing
        # extraction; it lets a terminal failure retain its request ID.
        payload["_supeiyin_response_meta"] = {
            "request_id": self._request_id(response),
            "response_excerpt": self._response_excerpt(response),
        }
        return payload

    async def _request(
        self,
        client: httpx.AsyncClient,
        method: str,
        synthesis_id: str,
        **kwargs,
    ) -> httpx.Response:
        headers = {"Ocp-Apim-Subscription-Key": self._api_key}
        headers.update(kwargs.pop("headers", {}))
        url = f"{self.base_url}/{synthesis_id}?api-version=2024-04-01"
        last_error: Exception | None = None
        for attempt in range(1, self.request_attempts + 1):
            try:
                response = await client.request(method, url, headers=headers, **kwargs)
            except (
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx.ProxyError,
                httpx.PoolTimeout,
            ) as exc:
                last_error = NetworkConnectError("Unable to connect to Azure Batch API")
                last_error.__cause__ = exc
            except (
                httpx.ReadError,
                httpx.ReadTimeout,
                httpx.WriteError,
                httpx.WriteTimeout,
                httpx.ProtocolError,
                ssl.SSLError,
            ) as exc:
                last_error = NetworkReadError("Azure Batch API response was interrupted")
                last_error.__cause__ = exc
            else:
                retryable_status = (
                    response.status_code in {408, 425, 429}
                    or response.status_code >= 500
                )
                if not retryable_status or attempt >= self.request_attempts:
                    return response
                last_error = None
                retry_after = self._retry_after(response)
                await asyncio.sleep(
                    retry_after
                    if retry_after is not None
                    else self.retry_base_seconds * (2 ** (attempt - 1))
                )
                continue

            if attempt >= self.request_attempts:
                if last_error is None:
                    raise RuntimeError("Azure Batch request failed without an error")
                raise last_error
            await asyncio.sleep(self.retry_base_seconds * (2 ** (attempt - 1)))
        raise RuntimeError("unreachable Batch request retry state")

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        raw = response.headers.get("Retry-After")
        try:
            return min(120.0, max(0.0, float(raw))) if raw is not None else None
        except ValueError:
            return None

    @staticmethod
    def _response_excerpt(response: httpx.Response) -> str:
        try:
            raw = json.dumps(response.json(), ensure_ascii=False, separators=(",", ":"))
        except (ValueError, json.JSONDecodeError):
            raw = response.text
        return raw[:300]

    @staticmethod
    def _remote_identity(payload: dict[str, object]) -> str | None:
        return _identity_from_description(payload.get("description"))

    @staticmethod
    def _request_id(response: httpx.Response) -> str | None:
        return (
            response.headers.get("apim-request-id")
            or response.headers.get("x-ms-request-id")
            or response.headers.get("x-request-id")
        )

    @staticmethod
    def _extract_billing_characters(data: dict[str, object]) -> int | None:
        properties = data.get("properties")
        candidates: list[object] = []
        if isinstance(properties, dict):
            candidates.append(properties.get("billingDetails"))
        candidates.append(data.get("billingDetails"))
        for candidate in candidates:
            if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate > 0:
                return candidate
            if not isinstance(candidate, dict):
                continue
            for key in (
                "billableCharacters",
                "billedCharacters",
                "characters",
                "totalCharacters",
                "textCharacters",
            ):
                value = candidate.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    return value
            numeric_values = [
                value
                for value in candidate.values()
                if isinstance(value, int) and not isinstance(value, bool) and value > 0
            ]
            if len(numeric_values) == 1:
                return numeric_values[0]
        return None

    @staticmethod
    def _extract_failure_details(data: dict[str, object]) -> dict[str, str | None]:
        """Extract bounded, non-secret evidence from a Batch Failed response."""

        candidates: list[object] = [data.get("error")]
        properties = data.get("properties")
        if isinstance(properties, dict):
            candidates.extend(
                [
                    properties.get("error"),
                    properties.get("failure"),
                    properties.get("failureDetails"),
                    properties.get("errors"),
                ]
            )
        provider_code: str | None = None
        provider_message: str | None = None
        for candidate in candidates:
            if isinstance(candidate, list):
                candidate = candidate[0] if candidate else None
            if isinstance(candidate, dict):
                if provider_code is None:
                    for key in ("code", "errorCode", "statusCode", "type"):
                        value = candidate.get(key)
                        if value is not None:
                            provider_code = str(value)[:120]
                            break
                if provider_message is None:
                    for key in ("message", "detail", "details", "errorMessage"):
                        value = candidate.get(key)
                        if value is not None:
                            provider_message = str(value)[:500]
                            break
            elif candidate is not None and provider_message is None:
                provider_message = str(candidate)[:500]
        metadata = data.get("_supeiyin_response_meta")
        request_id = None
        response_excerpt = None
        if isinstance(metadata, dict):
            raw_request_id = metadata.get("request_id")
            request_id = str(raw_request_id)[:160] if raw_request_id else None
            raw_excerpt = metadata.get("response_excerpt")
            response_excerpt = str(raw_excerpt)[:600] if raw_excerpt else None
        return {
            "provider_code": provider_code,
            "provider_message": provider_message,
            "request_id": request_id,
            "response_excerpt": response_excerpt,
        }

    @staticmethod
    def _raise_for_status(
        response: httpx.Response,
        *,
        operation: str,
        synthesis_id: str,
    ) -> None:
        if response.status_code in {401, 403}:
            raise AuthenticationError(
                (
                    "Current key/region cannot access the Azure Batch synthesis endpoint; "
                    "REST and voice-list endpoints may still be available."
                ),
                code="BATCH_AUTH_INVALID",
                status_code=response.status_code,
                request_id=BatchClient._request_id(response),
                response_excerpt=BatchClient._response_excerpt(response),
            )
        if response.status_code == 429:
            raw = response.headers.get("Retry-After")
            try:
                retry_after = float(raw) if raw is not None else None
            except ValueError:
                retry_after = None
            raise RateLimitError(retry_after)
        if response.status_code == 404:
            if operation == "poll":
                raise BatchJobExpiredError(
                    synthesis_id,
                    request_id=BatchClient._request_id(response),
                    response_excerpt=BatchClient._response_excerpt(response),
                )
            raise BatchVoiceUnsupportedError(response.status_code)
        if response.status_code >= 400:
            raise AzureServiceError(response.status_code)
