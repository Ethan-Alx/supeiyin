import httpx
import pytest

from supeiyin.accounts.azure import VoiceCatalogClient
from supeiyin.engine.errors import AuthenticationError


@pytest.mark.asyncio
async def test_voice_catalog_parses_live_azure_response() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "southeastasia.tts.speech.microsoft.com"
        assert request.headers["Ocp-Apim-Subscription-Key"] == "secret-key"
        return httpx.Response(
            200,
            json=[
                {
                    "ShortName": "zh-CN-XiaoqiuNeural",
                    "Locale": "zh-CN",
                    "Gender": "Female",
                    "LocalName": "晓秋",
                    "VoiceType": "Neural",
                    "SampleRateHertz": "48000",
                    "StyleList": ["chat"],
                }
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        catalog = VoiceCatalogClient("secret-key", "southeastasia", client=client)
        voices = await catalog.list_voices()

    assert len(voices) == 1
    assert voices[0].short_name == "zh-CN-XiaoqiuNeural"
    assert voices[0].local_name == "晓秋"
    assert voices[0].sample_rate_hertz == 48_000
    assert voices[0].styles == ("chat",)


@pytest.mark.asyncio
async def test_voice_catalog_401_is_authentication_error() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        catalog = VoiceCatalogClient("expired-key", "eastus", client=client)
        with pytest.raises(AuthenticationError):
            await catalog.list_voices()
