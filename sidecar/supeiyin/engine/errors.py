from __future__ import annotations


class TtsError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class AuthenticationError(TtsError):
    def __init__(
        self,
        message: str = "Azure Speech key or region is invalid",
        *,
        code: str = "AUTH_INVALID",
        status_code: int | None = None,
        request_id: str | None = None,
        response_excerpt: str | None = None,
    ) -> None:
        details: list[str] = []
        if status_code is not None:
            details.append(f"HTTP {status_code}")
        if request_id:
            details.append(f"request_id={request_id}")
        if response_excerpt:
            details.append(f"response={response_excerpt}")
        full_message = f"{message} ({'; '.join(details)})" if details else message
        super().__init__(code, full_message, retryable=False)
        self.status_code = status_code
        self.request_id = request_id
        self.response_excerpt = response_excerpt or ""


class RateLimitError(TtsError):
    def __init__(self, retry_after_seconds: float | None) -> None:
        super().__init__("RATE_LIMITED", "Azure Speech rate limit reached", retryable=True)
        self.retry_after_seconds = retry_after_seconds


class NetworkConnectError(TtsError):
    def __init__(
        self,
        message: str = "Unable to connect to Azure Speech",
        *,
        request_id: str | None = None,
    ) -> None:
        super().__init__("NETWORK_CONNECT", message, retryable=True)
        self.request_id = request_id


class NetworkReadError(TtsError):
    def __init__(
        self,
        message: str = "Azure Speech response was interrupted",
        *,
        request_id: str | None = None,
        received_bytes: int = 0,
    ) -> None:
        super().__init__("NETWORK_READ", message, retryable=True)
        self.request_id = request_id
        self.received_bytes = max(0, int(received_bytes))


class AzureServiceError(TtsError):
    def __init__(self, status_code: int) -> None:
        retryable = status_code >= 500 or status_code in {408, 409, 425}
        super().__init__(
            "AZURE_SERVICE",
            f"Azure Speech returned HTTP {status_code}",
            retryable=retryable,
        )
        self.status_code = status_code


class BatchVoiceUnsupportedError(TtsError):
    def __init__(self, status_code: int = 404) -> None:
        super().__init__(
            "BATCH_VOICE_UNSUPPORTED",
            (
                "当前 region/音色不支持 Batch，请切换 REST 或更换普通 Neural 音色"
                f"（Azure HTTP {status_code}）"
            ),
            retryable=False,
        )
        self.status_code = status_code


class BatchRemoteConflictError(TtsError):
    """The requested synthesis ID belongs to a different remote payload."""

    def __init__(
        self,
        synthesis_id: str,
        *,
        expected_identity: str | None = None,
        actual_identity: str | None = None,
    ) -> None:
        details = [f"synthesis_id={synthesis_id}"]
        if expected_identity:
            details.append(f"expected={expected_identity[:120]}")
        if actual_identity:
            details.append(f"actual={actual_identity[:120]}")
        super().__init__(
            "BATCH_REMOTE_CONFLICT",
            "Azure Batch synthesis ID already belongs to a different payload ("
            + "; ".join(details)
            + ")",
            retryable=False,
        )
        self.synthesis_id = synthesis_id
        self.expected_identity = expected_identity
        self.actual_identity = actual_identity


class BatchJobExpiredError(TtsError):
    def __init__(
        self,
        synthesis_id: str,
        *,
        request_id: str | None = None,
        response_excerpt: str | None = None,
    ) -> None:
        details = [f"synthesis_id={synthesis_id}"]
        if request_id:
            details.append(f"request_id={request_id}")
        if response_excerpt:
            details.append(f"response={response_excerpt}")
        super().__init__(
            "BATCH_JOB_EXPIRED",
            (
                "Azure Batch 远端任务已过期或不存在，需要重新提交；"
                + "; ".join(details)
            ),
            retryable=True,
        )
        self.synthesis_id = synthesis_id
        self.request_id = request_id
        self.response_excerpt = response_excerpt or ""


class BatchSynthesisError(TtsError):
    """A terminal failure reported by an already-created Azure Batch job.

    The provider's status response is the only reliable evidence for failures
    such as MAI/Dragon voices being rejected after the Batch request was
    accepted. Keep the stable provider fields separately so callers can show
    an actionable diagnosis without parsing a localized message string.
    """

    def __init__(
        self,
        message: str,
        *,
        synthesis_id: str,
        provider_code: str | None = None,
        provider_message: str | None = None,
        status: str = "Failed",
        request_id: str | None = None,
        response_excerpt: str | None = None,
        retryable: bool = False,
    ) -> None:
        details = [f"synthesis_id={synthesis_id}", f"status={status}"]
        if provider_code:
            details.append(f"provider_code={provider_code}")
        if provider_message:
            details.append(f"provider_message={provider_message[:500]}")
        if request_id:
            details.append(f"request_id={request_id}")
        full_message = f"{message} ({'; '.join(details)})"
        super().__init__("BATCH_REMOTE_FAILED", full_message[:1200], retryable=retryable)
        self.synthesis_id = synthesis_id
        self.provider_code = provider_code
        self.provider_message = provider_message or ""
        self.status = status
        self.request_id = request_id
        self.response_excerpt = (response_excerpt or "")[:600]
