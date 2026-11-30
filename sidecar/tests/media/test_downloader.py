import asyncio
import hashlib
import io
import sys
import time
import zipfile
from pathlib import Path

import httpx
import pytest

from supeiyin.engine.errors import NetworkConnectError, NetworkReadError
from supeiyin.media.downloader import (
    DownloadResult,
    ExternalCommandDownloader,
    MultiStrategyDownloader,
    NativeRangeDownloader,
    SingleConnectionDownloader,
    default_batch_downloader,
)


def make_zip_bytes() -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("001.mp3", b"ID3" + b"a" * 32_000)
        archive.writestr("001.word.json", "[]")
    return stream.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["running", "starting", "timeout"])
async def test_external_download_reaps_process_after_cancellation_or_timeout(
    tmp_path, monkeypatch, phase
):
    created = asyncio.Event()
    processes = []
    spawn = asyncio.create_subprocess_exec

    async def observe_spawn(*args, **kwargs):
        process = await spawn(*args, **kwargs)
        processes.append(process)
        created.set()
        if phase == "starting":
            await asyncio.sleep(0.1)
        return process

    class LocalHelperDownloader(ExternalCommandDownloader):
        def _args(self, executable, *_args, **_kwargs):
            return [executable, "-c", "import time; time.sleep(60)"]

    monkeypatch.setattr("supeiyin.media.downloader.asyncio.create_subprocess_exec", observe_spawn)
    downloader = LocalHelperDownloader(
        sys.executable, method="aria2", timeout_seconds=0.05 if phase == "timeout" else 60
    )
    task = asyncio.create_task(
        downloader.download("https://unused.invalid", tmp_path / "result.zip")
    )
    try:
        await created.wait()
        if phase != "timeout":
            task.cancel()
        with pytest.raises(NetworkReadError if phase == "timeout" else asyncio.CancelledError):
            await task
        await asyncio.wait_for(processes[0].wait(), timeout=1)
        assert processes[0].returncode is not None
        assert not (tmp_path / "result.zip").exists()
    finally:
        for process in processes:
            if process.returncode is None:
                process.kill()
            await process.wait()


@pytest.mark.asyncio
async def test_range_download_reassembles_and_validates_zip(tmp_path: Path) -> None:
    payload = make_zip_bytes()
    ranges: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(payload)),
                    "Accept-Ranges": "bytes",
                    "ETag": '"batch-result-v1"',
                },
            )
        range_header = request.headers["Range"]
        ranges.append(range_header)
        raw_start, raw_end = range_header.removeprefix("bytes=").split("-")
        start, end = int(raw_start), int(raw_end)
        return httpx.Response(
            206,
            content=payload[start : end + 1],
            headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        downloader = NativeRangeDownloader(client=client, max_connections=4)
        output_path = tmp_path / "result.zip"
        result = await downloader.download("https://download.example/result.zip", output_path)

    assert output_path.read_bytes() == payload
    assert zipfile.is_zipfile(output_path)
    assert result.byte_size == len(payload)
    assert result.content_length == len(payload)
    assert result.etag == '"batch-result-v1"'
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert result.connections_used == 4
    assert len(ranges) == 4
    assert not list(tmp_path.glob("*.part*"))


@pytest.mark.asyncio
async def test_range_download_finalization_does_not_block_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = make_zip_bytes()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(payload)),
                    "Accept-Ranges": "bytes",
                },
            )
        raw_start, raw_end = request.headers["Range"].removeprefix("bytes=").split("-")
        start, end = int(raw_start), int(raw_end)
        return httpx.Response(206, content=payload[start : end + 1])

    def slow_disk_flush(_descriptor: int) -> None:
        time.sleep(0.25)

    monkeypatch.setattr("supeiyin.media.downloader.os.fsync", slow_disk_flush)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        downloader = NativeRangeDownloader(client=client, max_connections=2)
        download = asyncio.create_task(
            downloader.download(
                "https://download.example/result.zip",
                tmp_path / "result.zip",
            )
        )
        stop_ticker = False
        tick_times = [time.perf_counter()]

        async def count_event_loop_ticks() -> None:
            while not stop_ticker:
                await asyncio.sleep(0.01)
                tick_times.append(time.perf_counter())

        ticker = asyncio.create_task(count_event_loop_ticks())
        result = await download
        await asyncio.sleep(0.02)
        stop_ticker = True
        await ticker

    max_tick_gap = max(
        later - earlier for earlier, later in zip(tick_times, tick_times[1:], strict=False)
    )
    assert max_tick_gap < 0.15
    assert result.output_path.is_file()


@pytest.mark.asyncio
async def test_single_download_finalization_does_not_block_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = make_zip_bytes()

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=payload)

    def slow_disk_flush(_descriptor: int) -> None:
        time.sleep(0.25)

    monkeypatch.setattr("supeiyin.media.downloader.os.fsync", slow_disk_flush)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        download = asyncio.create_task(
            SingleConnectionDownloader(client=client).download(
                "https://download.example/result.zip",
                tmp_path / "result.zip",
            )
        )
        stop_ticker = False
        tick_times = [time.perf_counter()]

        async def count_event_loop_ticks() -> None:
            while not stop_ticker:
                await asyncio.sleep(0.01)
                tick_times.append(time.perf_counter())

        ticker = asyncio.create_task(count_event_loop_ticks())
        result = await download
        await asyncio.sleep(0.02)
        stop_ticker = True
        await ticker

    max_tick_gap = max(
        later - earlier for earlier, later in zip(tick_times, tick_times[1:], strict=False)
    )
    assert max_tick_gap < 0.15
    assert result.output_path.is_file()


@pytest.mark.asyncio
async def test_download_can_use_runtime_connection_grant(tmp_path: Path) -> None:
    payload = make_zip_bytes()
    ranges: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(payload)),
                    "Accept-Ranges": "bytes",
                },
            )
        ranges.append(request.headers["Range"])
        raw_start, raw_end = request.headers["Range"].removeprefix("bytes=").split("-")
        start, end = int(raw_start), int(raw_end)
        return httpx.Response(206, content=payload[start : end + 1])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        downloader = NativeRangeDownloader(client=client, max_connections=8)
        result = await downloader.download(
            "https://download.example/result.zip",
            tmp_path / "result.zip",
            max_connections=2,
        )

    assert result.connections_used == 2
    assert len(ranges) == 2


@pytest.mark.asyncio
async def test_range_download_ignores_locked_stale_piece_files(tmp_path: Path) -> None:
    payload = make_zip_bytes()
    stale_piece = tmp_path / "result.zip.part.0"
    stale_piece.write_bytes(b"stale")
    locked = stale_piece.open("rb")

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(payload)),
                    "Accept-Ranges": "bytes",
                },
            )
        raw_start, raw_end = request.headers["Range"].removeprefix("bytes=").split("-")
        start, end = int(raw_start), int(raw_end)
        return httpx.Response(206, content=payload[start : end + 1])

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            downloader = NativeRangeDownloader(client=client, max_connections=2)
            output_path = tmp_path / "result.zip"
            result = await downloader.download("https://download.example/result.zip", output_path)
    finally:
        locked.close()

    assert output_path.read_bytes() == payload
    assert result.connections_used == 2


@pytest.mark.asyncio
async def test_range_download_does_not_fail_when_temp_cleanup_is_locked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = make_zip_bytes()
    original_unlink = Path.unlink

    def flaky_unlink(self: Path, *args, **kwargs) -> None:
        if ".part." in self.name:
            raise PermissionError("simulated antivirus lock")
        original_unlink(self, *args, **kwargs)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(payload)),
                    "Accept-Ranges": "bytes",
                },
            )
        raw_start, raw_end = request.headers["Range"].removeprefix("bytes=").split("-")
        start, end = int(raw_start), int(raw_end)
        return httpx.Response(206, content=payload[start : end + 1])

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        downloader = NativeRangeDownloader(client=client, max_connections=2)
        output_path = tmp_path / "result.zip"
        result = await downloader.download("https://download.example/result.zip", output_path)

    assert output_path.read_bytes() == payload
    assert result.connections_used == 2


class FailingDownloader:
    async def download(
        self,
        url: str,
        output_path: Path,
        *,
        max_connections: int | None = None,
    ) -> DownloadResult:
        raise NetworkReadError("planned failure")


class SucceedingDownloader:
    async def download(
        self,
        url: str,
        output_path: Path,
        *,
        max_connections: int | None = None,
    ) -> DownloadResult:
        output_path.write_bytes(make_zip_bytes())
        return DownloadResult(
            output_path,
            output_path.stat().st_size,
            max_connections or 1,
            0.01,
            "fake",
        )


@pytest.mark.asyncio
async def test_multi_strategy_downloader_falls_back_to_next_strategy(tmp_path: Path) -> None:
    output_path = tmp_path / "result.zip"
    downloader = MultiStrategyDownloader([FailingDownloader(), SucceedingDownloader()])

    result = await downloader.download(
        "https://download.example/result.zip",
        output_path,
        max_connections=3,
    )

    assert result.method == "fake"
    assert result.connections_used == 3
    assert zipfile.is_zipfile(output_path)


@pytest.mark.asyncio
async def test_range_download_head_connect_timeout_is_retryable(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "HEAD"
        raise httpx.ConnectTimeout("planned connect timeout", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        downloader = NativeRangeDownloader(client=client, max_connections=4)
        with pytest.raises(NetworkConnectError, match="connect"):
            await downloader.download(
                "https://download.example/result.zip",
                tmp_path / "result.zip",
            )


@pytest.mark.asyncio
async def test_range_download_protocol_error_is_retryable(tmp_path: Path) -> None:
    payload = make_zip_bytes()

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(payload)),
                    "Accept-Ranges": "bytes",
                },
            )
        raise httpx.RemoteProtocolError("planned incomplete body", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        downloader = NativeRangeDownloader(client=client, max_connections=4)
        with pytest.raises(NetworkReadError, match="Range download"):
            await downloader.download(
                "https://download.example/result.zip",
                tmp_path / "result.zip",
            )


@pytest.mark.asyncio
async def test_range_download_resumes_completed_pieces_after_interruption(tmp_path: Path) -> None:
    payload = make_zip_bytes()
    requests: list[str] = []
    failed_once = True

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal failed_once
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(payload)),
                    "Accept-Ranges": "bytes",
                },
            )
        range_header = request.headers["Range"]
        requests.append(range_header)
        raw_start, raw_end = range_header.removeprefix("bytes=").split("-")
        start, end = int(raw_start), int(raw_end)
        if failed_once and start > 0:
            failed_once = False
            raise httpx.ReadError("planned interruption", request=request)
        return httpx.Response(206, content=payload[start : end + 1])

    output_path = tmp_path / "result.zip"
    manifest_path = tmp_path / "download.json"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        downloader = NativeRangeDownloader(client=client, max_connections=3)
        with pytest.raises(NetworkReadError):
            await downloader.download(
                "https://download.example/result.zip",
                output_path,
                resume_manifest_path=manifest_path,
            )
        first_attempt_count = len(requests)
        assert manifest_path.exists()
        assert list(tmp_path.glob(".result.zip.range.*.part"))

        result = await downloader.download(
            "https://download.example/result.zip",
            output_path,
            resume_manifest_path=manifest_path,
        )

    assert output_path.read_bytes() == payload
    assert result.method == "range"
    assert len(requests) < first_attempt_count + 3
    assert not manifest_path.exists()
    assert not list(tmp_path.glob(".result.zip.range.*.part"))


class ConnectFailingDownloader:
    async def download(
        self,
        url: str,
        output_path: Path,
        *,
        max_connections: int | None = None,
    ) -> DownloadResult:
        raise NetworkConnectError("planned connect failure")


class RawConnectFailingDownloader:
    async def download(
        self,
        url: str,
        output_path: Path,
        *,
        max_connections: int | None = None,
    ) -> DownloadResult:
        raise httpx.ConnectTimeout("raw planned connect timeout")


class RawProtocolFailingDownloader:
    async def download(
        self,
        url: str,
        output_path: Path,
        *,
        max_connections: int | None = None,
    ) -> DownloadResult:
        raise httpx.RemoteProtocolError("raw planned protocol error")


@pytest.mark.asyncio
async def test_multi_strategy_downloader_falls_back_after_connect_failure(
    tmp_path: Path,
) -> None:
    output_path = tmp_path / "result.zip"
    downloader = MultiStrategyDownloader([ConnectFailingDownloader(), SucceedingDownloader()])

    result = await downloader.download(
        "https://download.example/result.zip",
        output_path,
        max_connections=3,
    )

    assert result.method == "fake"
    assert zipfile.is_zipfile(output_path)


@pytest.mark.asyncio
async def test_multi_strategy_downloader_falls_back_after_raw_httpx_connect_timeout(
    tmp_path: Path,
) -> None:
    output_path = tmp_path / "result.zip"
    downloader = MultiStrategyDownloader([RawConnectFailingDownloader(), SucceedingDownloader()])

    result = await downloader.download(
        "https://download.example/result.zip",
        output_path,
        max_connections=3,
    )

    assert result.method == "fake"
    assert zipfile.is_zipfile(output_path)


@pytest.mark.asyncio
async def test_multi_strategy_downloader_falls_back_after_raw_httpx_protocol_error(
    tmp_path: Path,
) -> None:
    output_path = tmp_path / "result.zip"
    downloader = MultiStrategyDownloader([RawProtocolFailingDownloader(), SucceedingDownloader()])

    result = await downloader.download(
        "https://download.example/result.zip",
        output_path,
        max_connections=3,
    )

    assert result.method == "fake"
    assert zipfile.is_zipfile(output_path)


@pytest.mark.asyncio
async def test_single_connection_downloader_streams_zip_without_head(tmp_path: Path) -> None:
    payload = make_zip_bytes()
    seen_methods: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen_methods.append(request.method)
        assert request.method == "GET"
        return httpx.Response(200, content=payload, headers={"Content-Length": str(len(payload))})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        downloader = SingleConnectionDownloader(client=client)
        output_path = tmp_path / "result.zip"
        result = await downloader.download("https://download.example/result.zip", output_path)

    assert seen_methods == ["GET"]
    assert result.method == "single"
    assert result.connections_used == 1
    assert output_path.read_bytes() == payload


@pytest.mark.asyncio
async def test_single_connection_protocol_error_is_retryable(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        raise httpx.RemoteProtocolError("planned incomplete body", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        downloader = SingleConnectionDownloader(client=client)
        with pytest.raises(NetworkReadError, match="Single connection download"):
            await downloader.download(
                "https://download.example/result.zip",
                tmp_path / "result.zip",
            )


@pytest.mark.asyncio
async def test_multi_strategy_downloader_reports_all_failures(tmp_path: Path) -> None:
    downloader = MultiStrategyDownloader([FailingDownloader(), FailingDownloader()])

    with pytest.raises(NetworkReadError, match="all download strategies failed"):
        await downloader.download("https://download.example/result.zip", tmp_path / "result.zip")


def test_default_batch_downloader_skips_missing_external_tools(monkeypatch) -> None:
    monkeypatch.setattr("supeiyin.media.downloader.shutil.which", lambda _command: None)

    downloader = default_batch_downloader(max_connections=8)

    assert [type(strategy) for strategy in downloader.downloaders] == [
        NativeRangeDownloader,
        SingleConnectionDownloader,
    ]


def test_default_batch_downloader_keeps_available_external_tools(monkeypatch) -> None:
    def fake_which(command: str) -> str | None:
        if command == "aria2c":
            return "C:/tools/aria2c.exe"
        return None

    monkeypatch.setattr("supeiyin.media.downloader.shutil.which", fake_which)

    downloader = default_batch_downloader(max_connections=8)

    external = [
        strategy
        for strategy in downloader.downloaders
        if isinstance(strategy, ExternalCommandDownloader)
    ]
    assert [strategy.command for strategy in external] == ["aria2c"]
