import asyncio
import ssl
from pathlib import Path

import httpx
import pytest

from supeiyin.domain.models import OutputFormat
from supeiyin.engine.errors import AuthenticationError, NetworkReadError, RateLimitError
from supeiyin.engine.rest import RestSynthesizer


class BrokenStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"ID3" + b"x" * 256
        raise httpx.ReadError("connection cut")


class ProtocolBrokenStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"ID3" + b"x" * 256
        raise httpx.RemoteProtocolError(
            "peer closed connection without sending complete message body"
        )


class TlsBrokenStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"ID3" + b"x" * 256
        raise ssl.SSLError("record layer failure")


@pytest.mark.asyncio
async def test_stream_failure_never_commits_partial_file(tmp_path: Path) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=BrokenStream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        synthesizer = RestSynthesizer(
            api_key="secret-key",
            region="eastus",
            client=client,
        )
        output_path = tmp_path / "001.mp3"

        with pytest.raises(NetworkReadError):
            await synthesizer.synthesize(
                ssml="<speak>hello</speak>",
                output_path=output_path,
                output_format=OutputFormat.MP3_24K_160K,
            )

    assert not output_path.exists()
    assert not (tmp_path / "001.mp3.part").exists()


@pytest.mark.asyncio
async def test_remote_protocol_failure_is_retryable_and_never_commits_partial_file(
    tmp_path: Path,
) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=ProtocolBrokenStream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        synthesizer = RestSynthesizer("secret-key", "eastus", client=client)
        output_path = tmp_path / "001.mp3"

        with pytest.raises(NetworkReadError) as caught:
            await synthesizer.synthesize(
                ssml="<speak>hello</speak>",
                output_path=output_path,
                output_format=OutputFormat.MP3_24K_160K,
            )

    assert caught.value.retryable is True
    assert not output_path.exists()
    assert not (tmp_path / "001.mp3.part").exists()


@pytest.mark.asyncio
async def test_tls_record_layer_failure_is_retryable_and_never_commits_partial_file(
    tmp_path: Path,
) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=TlsBrokenStream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        synthesizer = RestSynthesizer("secret-key", "eastus", client=client)
        output_path = tmp_path / "001.mp3"

        with pytest.raises(NetworkReadError) as caught:
            await synthesizer.synthesize(
                ssml="<speak>hello</speak>",
                output_path=output_path,
                output_format=OutputFormat.MP3_24K_160K,
            )

    assert caught.value.retryable is True
    assert "record layer failure" in str(caught.value)
    assert caught.value.received_bytes > 0
    assert not output_path.exists()
    assert not (tmp_path / "001.mp3.part").exists()


@pytest.mark.asyncio
async def test_401_is_terminal(tmp_path: Path) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid key")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        synthesizer = RestSynthesizer("secret-key", "eastus", client=client)
        with pytest.raises(AuthenticationError) as caught:
            await synthesizer.synthesize(
                ssml="<speak>hello</speak>",
                output_path=tmp_path / "001.mp3",
                output_format=OutputFormat.MP3_24K_160K,
            )

    assert caught.value.retryable is False


@pytest.mark.asyncio
async def test_429_exposes_retry_after(tmp_path: Path) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "7"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        synthesizer = RestSynthesizer("secret-key", "eastus", client=client)
        with pytest.raises(RateLimitError) as caught:
            await synthesizer.synthesize(
                ssml="<speak>hello</speak>",
                output_path=tmp_path / "001.mp3",
                output_format=OutputFormat.MP3_24K_160K,
            )

    assert caught.value.retry_after_seconds == 7
    assert caught.value.retryable is True


@pytest.mark.asyncio
async def test_success_is_atomically_committed(tmp_path: Path) -> None:
    audio = b"ID3" + b"a" * 2_048

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Ocp-Apim-Subscription-Key"] == "secret-key"
        assert request.headers["X-Microsoft-OutputFormat"] == OutputFormat.MP3_24K_160K.value
        return httpx.Response(
            200,
            content=audio,
            headers={"X-RequestId": "request-123", "Content-Type": "audio/mpeg"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        synthesizer = RestSynthesizer("secret-key", "eastus", client=client)
        output_path = tmp_path / "001.mp3"
        result = await synthesizer.synthesize(
            ssml="<speak>hello</speak>",
            output_path=output_path,
            output_format=OutputFormat.MP3_24K_160K,
        )

    assert output_path.read_bytes() == audio
    assert not (tmp_path / "001.mp3.part").exists()
    assert result.request_id == "request-123"
    assert result.byte_size == len(audio)


@pytest.mark.asyncio
async def test_success_reports_streaming_progress_bytes(tmp_path: Path) -> None:
    class TwoChunkStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"ID3" + b"a" * 10
            yield b"b" * 20

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=TwoChunkStream(), headers={"X-RequestId": "request-456"})

    progress: list[int] = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        synthesizer = RestSynthesizer("secret-key", "eastus", client=client)
        result = await synthesizer.synthesize(
            ssml="<speak>hello</speak>",
            output_path=tmp_path / "001.mp3",
            output_format=OutputFormat.MP3_24K_160K,
            progress_callback=lambda received: progress.append(received),
        )

    assert progress == [13, 33]
    assert result.byte_size == 33


@pytest.mark.asyncio
async def test_wall_clock_timeout_is_retryable_and_cleans_partial_file(tmp_path: Path) -> None:
    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(0.02)
            yield b"ID3" + b"a" * 10

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=SlowStream())

    output_path = tmp_path / "001.mp3"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        synthesizer = RestSynthesizer("secret-key", "eastus", client=client)
        with pytest.raises(NetworkReadError) as caught:
            await synthesizer.synthesize(
                ssml="<speak>hello</speak>",
                output_path=output_path,
                output_format=OutputFormat.MP3_24K_160K,
                max_elapsed_seconds=0.001,
            )

    assert caught.value.retryable is True
    assert "wall-clock limit" in str(caught.value)
    assert not output_path.exists()
    assert not (tmp_path / "001.mp3.part").exists()
