from __future__ import annotations

import httpx

from supeiyin.domain.models import AzureVoice
from supeiyin.engine.errors import (
    AuthenticationError,
    AzureServiceError,
    NetworkConnectError,
    NetworkReadError,
    RateLimitError,
)


class VoiceCatalogClient:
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
        self.endpoint = (
            f"https://{region}.tts.speech.microsoft.com/cognitiveservices/voices/list"
        )

    async def list_voices(self) -> list[AzureVoice]:
        if self._client is not None:
            return await self._list_with_client(self._client)
        timeout = httpx.Timeout(connect=8, read=20, write=20, pool=20)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            return await self._list_with_client(client)

    async def _list_with_client(self, client: httpx.AsyncClient) -> list[AzureVoice]:
        try:
            response = await client.get(
                self.endpoint,
                headers={"Ocp-Apim-Subscription-Key": self._api_key},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise NetworkConnectError("Unable to connect to the Azure voice catalog") from exc
        except (httpx.ReadError, httpx.ReadTimeout) as exc:
            raise NetworkReadError("Azure voice catalog response was interrupted") from exc
        if response.status_code in {401, 403}:
            raise AuthenticationError()
        if response.status_code == 429:
            raw = response.headers.get("Retry-After")
            try:
                retry_after = float(raw) if raw is not None else None
            except ValueError:
                retry_after = None
            raise RateLimitError(retry_after)
        if response.status_code >= 400:
            raise AzureServiceError(response.status_code)
        voices = []
        for item in response.json():
            short_name = str(item.get("ShortName") or "")
            locale = str(item.get("Locale") or "")
            if not short_name or not locale:
                continue
            try:
                sample_rate_hertz = int(item.get("SampleRateHertz") or 0)
            except (TypeError, ValueError):
                sample_rate_hertz = 0
            voices.append(
                AzureVoice(
                    short_name=short_name,
                    locale=locale,
                    gender=str(item.get("Gender") or "Unknown"),
                    local_name=str(item.get("LocalName") or item.get("DisplayName") or short_name),
                    voice_type=str(item.get("VoiceType") or "Unknown"),
                    sample_rate_hertz=sample_rate_hertz,
                    styles=tuple(str(style) for style in item.get("StyleList") or []),
                )
            )
        return sorted(voices, key=lambda voice: (voice.locale, voice.short_name))
