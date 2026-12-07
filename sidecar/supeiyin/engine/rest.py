from __future__ import annotations

import os
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from supeiyin.domain.models import OutputFormat
from supeiyin.engine.errors import (
    AuthenticationError,
    AzureServiceError,
    NetworkConnectError,
    NetworkReadError,
    RateLimitError,
)
from supeiyin.media.atomic import atomic_replace


@dataclass(frozen=True, slots=True)
class RestResult:
    output_path: Path
    byte_size: int
    request_id: str | None
    elapsed_seconds: float


class RestSynthesizer:
    def __init__(
        self,
        api_key: str,
        region: str,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self.region = region
        self._client = client
        self.endpoint = f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1"

    async def synthesize(
        self,
        *,
        ssml: str,
        output_path: Path,
        output_format: OutputFormat,
        progress_callback: Callable[[int], None] | None = None,
        max_elapsed_seconds: float | None = None,
    ) -> RestResult:
        if max_elapsed_seconds is None:
            max_elapsed_seconds = float(os.environ.get("SUPEIYIN_REST_MAX_CHUNK_SECONDS", "420"))
        if self._client is not None:
            return await self._synthesize_with_client(
                self._client,
                ssml=ssml,
                output_path=output_path,
                output_format=output_format,
                progress_callback=progress_callback,
                max_elapsed_seconds=max_elapsed_seconds,
            )
        timeout = httpx.Timeout(connect=10, read=300, write=30, pool=30)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            return await self._synthesize_with_client(
                client,
                ssml=ssml,
                output_path=output_path,
                output_format=output_format,
                progress_callback=progress_callback,
                max_elapsed_seconds=max_elapsed_seconds,
            )

    async def _synthesize_with_client(
        self,
        client: httpx.AsyncClient,
        *,
        ssml: str,
        output_path: Path,
        output_format: OutputFormat,
        progress_callback: Callable[[int], None] | None = None,
        max_elapsed_seconds: float | None = None,
    ) -> RestResult:
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = output_path.with_suffix(f"{output_path.suffix}.part")
        part_path.unlink(missing_ok=True)
        headers = {
            "Ocp-Apim-Subscription-Key": self._api_key,
            "Content-Type": "application/ssml+xml; charset=utf-8",
            "X-Microsoft-OutputFormat": output_format.value,
            "User-Agent": "SuPeiYin/0.1",
            "Connection": "close",
        }
        started = time.monotonic()
        request_id: str | None = None
        received_bytes = 0
        try:
            async with client.stream(
                "POST",
                self.endpoint,
                headers=headers,
                content=ssml.encode("utf-8"),
            ) as response:
                self._raise_for_status(response)
                request_id = response.headers.get("X-RequestId") or response.headers.get(
                    "X-Microsoft-RequestId"
                )
                try:
                    with part_path.open("wb") as stream:
                        async for data in response.aiter_bytes():
                            if (
                                max_elapsed_seconds is not None
                                and max_elapsed_seconds > 0
                                and time.monotonic() - started > max_elapsed_seconds
                            ):
                                raise NetworkReadError(
                                    "Azure Speech response exceeded "
                                    f"{max_elapsed_seconds:.0f}s wall-clock limit",
                                    request_id=request_id,
                                    received_bytes=received_bytes,
                                )
                            if data:
                                stream.write(data)
                                received_bytes += len(data)
                                if progress_callback is not None:
                                    progress_callback(received_bytes)
                        stream.flush()
                        os.fsync(stream.fileno())
                except (
                    httpx.ReadError,
                    httpx.ReadTimeout,
                    httpx.WriteError,
                    httpx.WriteTimeout,
                    httpx.ProtocolError,
                    ssl.SSLError,
                ) as exc:
                    raise NetworkReadError(
                        f"Azure Speech response stream was interrupted: {exc}",
                        request_id=request_id,
                        received_bytes=received_bytes,
                    ) from exc
            atomic_replace(part_path, output_path)
        except (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.ProxyError,
            httpx.PoolTimeout,
        ) as exc:
            part_path.unlink(missing_ok=True)
            raise NetworkConnectError(
                f"Unable to connect to Azure Speech: {exc}",
                request_id=request_id,
            ) from exc
        except (
            httpx.ReadError,
            httpx.ReadTimeout,
            httpx.WriteError,
            httpx.WriteTimeout,
            httpx.ProtocolError,
            ssl.SSLError,
        ) as exc:
            part_path.unlink(missing_ok=True)
            raise NetworkReadError(
                f"Azure Speech response was interrupted: {exc}",
                request_id=request_id,
                received_bytes=received_bytes,
            ) from exc
        except PermissionError:
            # The response is complete and validated; retain the part for a
            # publish-only retry instead of forcing another Azure request.
            raise
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise
        return RestResult(
            output_path=output_path,
            byte_size=output_path.stat().st_size,
            request_id=request_id,
            elapsed_seconds=time.monotonic() - started,
        )

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        if response.status_code in {401, 403}:
            raise AuthenticationError()
        if response.status_code == 429:
            raw_retry_after = response.headers.get("Retry-After")
            try:
                retry_after = float(raw_retry_after) if raw_retry_after is not None else None
            except ValueError:
                retry_after = None
            raise RateLimitError(retry_after)
        if response.status_code >= 400:
            raise AzureServiceError(response.status_code)
