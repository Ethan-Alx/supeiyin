from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import shutil
import subprocess
import time
import uuid
import zipfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

import httpx

from supeiyin.engine.errors import AzureServiceError, NetworkConnectError, NetworkReadError
from supeiyin.media.atomic import atomic_replace


@dataclass(frozen=True, slots=True)
class DownloadResult:
    output_path: Path
    byte_size: int
    connections_used: int
    elapsed_seconds: float
    method: str
    etag: str | None = None
    content_length: int | None = None
    sha256: str | None = None


class BatchDownloader(Protocol):
    async def download(
        self,
        url: str,
        output_path: Path,
        *,
        max_connections: int | None = None,
        resume_manifest_path: Path | None = None,
    ) -> DownloadResult: ...


class NativeRangeDownloader:
    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        max_connections: int = 8,
    ) -> None:
        if max_connections < 1:
            raise ValueError("max_connections must be positive")
        self._client = client
        self.max_connections = max_connections

    async def download(
        self,
        url: str,
        output_path: Path,
        *,
        max_connections: int | None = None,
        resume_manifest_path: Path | None = None,
    ) -> DownloadResult:
        effective_connections = self.max_connections if max_connections is None else max_connections
        if effective_connections < 1:
            raise ValueError("max_connections must be positive")
        if self._client is not None:
            return await self._download_with_client(
                self._client,
                url,
                Path(output_path),
                max_connections=effective_connections,
                resume_manifest_path=resume_manifest_path,
            )
        timeout = httpx.Timeout(connect=30, read=300, write=30, pool=30)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            return await self._download_with_client(
                client,
                url,
                Path(output_path),
                max_connections=effective_connections,
                resume_manifest_path=resume_manifest_path,
            )

    async def _download_with_client(
        self,
        client: httpx.AsyncClient,
        url: str,
        output_path: Path,
        *,
        max_connections: int,
        resume_manifest_path: Path | None,
    ) -> DownloadResult:
        started = time.monotonic()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path = (
            Path(resume_manifest_path)
            if resume_manifest_path
            else output_path.with_name(f".{output_path.name}.download.json")
        )
        final_part = output_path.with_name(f".{output_path.name}.assembled.part")
        try:
            head = await client.head(url)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise NetworkConnectError("Batch result HEAD connection failed") from exc
        except (httpx.ReadError, httpx.ReadTimeout, httpx.ProtocolError) as exc:
            raise NetworkReadError("Batch result HEAD was interrupted") from exc
        if head.status_code >= 400:
            raise AzureServiceError(head.status_code)
        content_length = int(head.headers.get("Content-Length") or 0)
        etag = head.headers.get("ETag") or None
        accepts_ranges = "bytes" in head.headers.get("Accept-Ranges", "").lower()
        if content_length <= 0:
            raise NetworkReadError("Download did not provide a valid Content-Length")
        connections = min(max_connections, content_length) if accepts_ranges else 1
        ranges = self._split_ranges(content_length, connections)
        piece_paths = [
            output_path.with_name(f".{output_path.name}.range.{index}.part")
            for index in range(connections)
        ]
        manifest = self._load_resume_manifest(
            manifest_path,
            url=url,
            content_length=content_length,
            etag=head.headers.get("ETag", ""),
            accepts_ranges=accepts_ranges,
            ranges=ranges,
            piece_paths=piece_paths,
        )
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_lock = asyncio.Lock()
        completed = False

        async def save_manifest() -> None:
            async with manifest_lock:
                await asyncio.to_thread(self._write_resume_manifest, manifest_path, manifest)

        await save_manifest()
        try:
            if connections == 1 and not accepts_ranges:
                if not self._piece_is_complete(piece_paths[0], content_length):
                    await self._download_single(client, url, piece_paths[0], content_length)
                manifest["ranges"][0]["status"] = "complete"
                manifest["ranges"][0]["received_bytes"] = content_length
                await save_manifest()
            else:
                pending = [
                    (index, path, start, end)
                    for index, (path, (start, end)) in enumerate(
                        zip(piece_paths, ranges, strict=True)
                    )
                    if not self._piece_is_complete(path, end - start + 1)
                ]

                async def download_one(index: int, path: Path, start: int, end: int) -> None:
                    manifest["ranges"][index]["status"] = "running"
                    await save_manifest()
                    try:
                        await self._download_range(client, url, path, start, end)
                    except BaseException:
                        manifest["ranges"][index]["status"] = "failed"
                        manifest["ranges"][index]["received_bytes"] = (
                            path.stat().st_size if path.exists() else 0
                        )
                        await save_manifest()
                        raise
                    manifest["ranges"][index]["status"] = "complete"
                    manifest["ranges"][index]["received_bytes"] = end - start + 1
                    await save_manifest()

                results = await asyncio.gather(
                    *(download_one(index, path, start, end) for index, path, start, end in pending),
                    return_exceptions=True,
                )
                failures = [result for result in results if isinstance(result, BaseException)]
                if failures:
                    raise failures[0]
            await asyncio.to_thread(
                self._assemble_and_validate,
                piece_paths,
                final_part,
                output_path,
                content_length,
            )
            await _unlink_best_effort(manifest_path)
            completed = True
        except BaseException:
            await _unlink_best_effort(final_part)
            raise
        finally:
            if completed:
                for path in piece_paths:
                    await _unlink_best_effort(path)
        return DownloadResult(
            output_path=output_path,
            byte_size=output_path.stat().st_size,
            connections_used=connections,
            elapsed_seconds=time.monotonic() - started,
            method="range" if accepts_ranges else "single",
            etag=etag,
            content_length=content_length,
            sha256=await asyncio.to_thread(_sha256_file, output_path),
        )

    @staticmethod
    def _assemble_and_validate(
        piece_paths: list[Path],
        final_part: Path,
        output_path: Path,
        content_length: int,
    ) -> None:
        with final_part.open("wb") as destination:
            for piece_path in piece_paths:
                with piece_path.open("rb") as source:
                    while block := source.read(1024 * 1024):
                        destination.write(block)
            destination.flush()
            os.fsync(destination.fileno())
        if final_part.stat().st_size != content_length:
            raise NetworkReadError("Downloaded file size does not match Content-Length")
        if output_path.suffix.lower() == ".zip" and not zipfile.is_zipfile(final_part):
            raise NetworkReadError("Downloaded Batch result is not a valid ZIP file")
        atomic_replace(final_part, output_path)

    @staticmethod
    def _piece_is_complete(path: Path, expected_size: int) -> bool:
        try:
            return path.stat().st_size == expected_size
        except OSError:
            return False

    @staticmethod
    def _load_resume_manifest(
        manifest_path: Path,
        *,
        url: str,
        content_length: int,
        etag: str,
        accepts_ranges: bool,
        ranges: list[tuple[int, int]],
        piece_paths: list[Path],
    ) -> dict[str, object]:
        url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()
        existing: dict[str, object] | None = None
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError, TypeError):
            existing = None
        compatible = bool(
            existing
            and existing.get("version") == 1
            and existing.get("url_sha256") == url_hash
            and existing.get("content_length") == content_length
            and existing.get("etag", "") == etag
            and existing.get("accepts_ranges") == accepts_ranges
            and len(existing.get("ranges", [])) == len(ranges)
        )
        if compatible:
            manifest = existing
            assert manifest is not None
            for index, ((start, end), path) in enumerate(zip(ranges, piece_paths, strict=True)):
                entry = manifest["ranges"][index]
                if (
                    not isinstance(entry, dict)
                    or entry.get("start") != start
                    or entry.get("end") != end
                ):
                    compatible = False
                    break
                entry["path"] = str(path)
                expected = end - start + 1
                if not NativeRangeDownloader._piece_is_complete(path, expected):
                    entry["status"] = "pending"
                    entry["received_bytes"] = path.stat().st_size if path.exists() else 0
                elif entry.get("status") != "complete":
                    entry["status"] = "complete"
                    entry["received_bytes"] = expected
            if compatible:
                return manifest
        for path in piece_paths:
            with suppress(OSError):
                path.unlink(missing_ok=True)
        return {
            "version": 1,
            "url_sha256": url_hash,
            "content_length": content_length,
            "etag": etag,
            "accepts_ranges": accepts_ranges,
            "connections": len(ranges),
            "updated_at": time.time(),
            "ranges": [
                {
                    "index": index,
                    "start": start,
                    "end": end,
                    "path": str(path),
                    "status": "complete"
                    if NativeRangeDownloader._piece_is_complete(path, end - start + 1)
                    else "pending",
                    "received_bytes": end - start + 1
                    if NativeRangeDownloader._piece_is_complete(path, end - start + 1)
                    else (path.stat().st_size if path.exists() else 0),
                }
                for index, ((start, end), path) in enumerate(zip(ranges, piece_paths, strict=True))
            ],
        }

    @staticmethod
    def _write_resume_manifest(path: Path, manifest: dict[str, object]) -> None:
        manifest["updated_at"] = time.time()
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        atomic_replace(temporary, path)

    @staticmethod
    def _split_ranges(content_length: int, connections: int) -> list[tuple[int, int]]:
        base, remainder = divmod(content_length, connections)
        ranges: list[tuple[int, int]] = []
        start = 0
        for index in range(connections):
            size = base + (1 if index < remainder else 0)
            end = start + size - 1
            ranges.append((start, end))
            start = end + 1
        return ranges

    @staticmethod
    async def _download_range(
        client: httpx.AsyncClient,
        url: str,
        output_path: Path,
        start: int,
        end: int,
    ) -> None:
        try:
            headers = {"Range": f"bytes={start}-{end}"}
            async with client.stream("GET", url, headers=headers) as response:
                if response.status_code != 206:
                    raise AzureServiceError(response.status_code)
                with output_path.open("wb") as destination:
                    async for data in response.aiter_bytes():
                        destination.write(data)
            if output_path.stat().st_size != end - start + 1:
                raise NetworkReadError("Range response length did not match the requested bytes")
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise NetworkConnectError("Range download connection failed") from exc
        except (httpx.ReadError, httpx.ReadTimeout, httpx.ProtocolError) as exc:
            raise NetworkReadError("Range download was interrupted") from exc

    @staticmethod
    async def _download_single(
        client: httpx.AsyncClient,
        url: str,
        output_path: Path,
        expected_size: int,
    ) -> None:
        try:
            async with client.stream("GET", url) as response:
                if response.status_code >= 400:
                    raise AzureServiceError(response.status_code)
                with output_path.open("wb") as destination:
                    async for data in response.aiter_bytes():
                        destination.write(data)
            if output_path.stat().st_size != expected_size:
                raise NetworkReadError("Download length did not match Content-Length")
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise NetworkConnectError("Download connection failed") from exc
        except (httpx.ReadError, httpx.ReadTimeout, httpx.ProtocolError) as exc:
            raise NetworkReadError("Download was interrupted") from exc


class SingleConnectionDownloader:
    def __init__(self, *, client: httpx.AsyncClient | None = None) -> None:
        self._client = client

    async def download(
        self,
        url: str,
        output_path: Path,
        *,
        max_connections: int | None = None,
        resume_manifest_path: Path | None = None,
    ) -> DownloadResult:
        if self._client is not None:
            return await self._download_with_client(self._client, url, Path(output_path))
        timeout = httpx.Timeout(connect=30, read=900, write=30, pool=30)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            return await self._download_with_client(client, url, Path(output_path))

    @staticmethod
    async def _download_with_client(
        client: httpx.AsyncClient,
        url: str,
        output_path: Path,
    ) -> DownloadResult:
        started = time.monotonic()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        run_id = f"{os.getpid()}-{time.monotonic_ns()}-{uuid.uuid4().hex[:8]}"
        part_path = output_path.with_name(f".{output_path.name}.single.{run_id}.part")
        etag: str | None = None
        content_length: int | None = None
        try:
            async with client.stream("GET", url) as response:
                if response.status_code >= 400:
                    raise AzureServiceError(response.status_code)
                etag = response.headers.get("ETag") or None
                raw_content_length = response.headers.get("Content-Length")
                if raw_content_length:
                    with suppress(ValueError):
                        content_length = int(raw_content_length)
                with part_path.open("wb") as destination:
                    async for data in response.aiter_bytes():
                        destination.write(data)
                    await asyncio.to_thread(
                        SingleConnectionDownloader._flush_and_sync,
                        destination,
                    )
            await asyncio.to_thread(
                SingleConnectionDownloader._validate_and_activate,
                part_path,
                output_path,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            part_path.unlink(missing_ok=True)
            raise NetworkConnectError("Single connection download connection failed") from exc
        except (httpx.ReadError, httpx.ReadTimeout, httpx.ProtocolError) as exc:
            part_path.unlink(missing_ok=True)
            raise NetworkReadError("Single connection download was interrupted") from exc
        except BaseException:
            part_path.unlink(missing_ok=True)
            raise
        return DownloadResult(
            output_path=output_path,
            byte_size=output_path.stat().st_size,
            connections_used=1,
            elapsed_seconds=time.monotonic() - started,
            method="single",
            etag=etag,
            content_length=content_length or output_path.stat().st_size,
            sha256=await asyncio.to_thread(_sha256_file, output_path),
        )

    @staticmethod
    def _flush_and_sync(destination: BinaryIO) -> None:
        destination.flush()
        os.fsync(destination.fileno())

    @staticmethod
    def _validate_and_activate(part_path: Path, output_path: Path) -> None:
        if not part_path.exists() or part_path.stat().st_size <= 0:
            raise NetworkReadError("Single connection download produced no output")
        if output_path.suffix.lower() == ".zip" and not zipfile.is_zipfile(part_path):
            raise NetworkReadError("Single connection output is not a valid ZIP file")
        atomic_replace(part_path, output_path)


async def _unlink_best_effort(path: Path, *, attempts: int = 3) -> None:
    """Remove temporary download files without masking the real download outcome."""
    for attempt in range(attempts):
        try:
            path.unlink(missing_ok=True)
            return
        except OSError:
            if attempt == attempts - 1:
                return
            await asyncio.sleep(0.05 * (attempt + 1))


class ExternalCommandDownloader:
    def __init__(
        self,
        command: str,
        *,
        method: str,
        timeout_seconds: float = 1800,
    ) -> None:
        self.command = command
        self.method = method
        self.timeout_seconds = timeout_seconds

    async def download(
        self,
        url: str,
        output_path: Path,
        *,
        max_connections: int | None = None,
        resume_manifest_path: Path | None = None,
    ) -> DownloadResult:
        started = time.monotonic()
        executable = shutil.which(self.command)
        if not executable:
            raise NetworkReadError(f"{self.command} is not installed")
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        run_id = f"{os.getpid()}-{time.monotonic_ns()}-{uuid.uuid4().hex[:8]}"
        part_path = output_path.with_name(f".{output_path.name}.{self.method}.{run_id}.part")
        args = self._args(executable, url, part_path, max_connections=max_connections)
        process = None
        spawn_task = asyncio.create_task(
            asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}),
            )
        )
        try:
            # Keep ownership of a process created concurrently with cancellation.
            process = await asyncio.shield(spawn_task)
            try:
                stdout, stderr = await asyncio.wait_for(
                    process.communicate(),
                    timeout=self.timeout_seconds,
                )
            except TimeoutError as exc:
                raise NetworkReadError(f"{self.method} timed out") from exc
            if process.returncode != 0:
                message = (stderr or stdout or b"").decode("utf-8", errors="replace")[-500:]
                raise NetworkReadError(f"{self.method} failed: {message}")
            await asyncio.to_thread(
                self._validate_and_activate,
                part_path,
                output_path,
            )
        except BaseException as error:
            try:
                if process is None:
                    process = await asyncio.shield(spawn_task)
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        process.kill()
                await asyncio.wait_for(process.communicate(), timeout=5)
            except Exception as cleanup_error:
                error.add_note(f"external downloader cleanup: {type(cleanup_error).__name__}")
            await _unlink_best_effort(part_path)
            raise
        return DownloadResult(
            output_path=output_path,
            byte_size=output_path.stat().st_size,
            connections_used=max_connections or 1,
            elapsed_seconds=time.monotonic() - started,
            method=self.method,
            content_length=output_path.stat().st_size,
            sha256=await asyncio.to_thread(_sha256_file, output_path),
        )

    def _validate_and_activate(self, part_path: Path, output_path: Path) -> None:
        if not part_path.exists() or part_path.stat().st_size <= 0:
            raise NetworkReadError(f"{self.method} produced no output")
        if output_path.suffix.lower() == ".zip" and not zipfile.is_zipfile(part_path):
            raise NetworkReadError(f"{self.method} output is not a valid ZIP file")
        atomic_replace(part_path, output_path)

    def _args(
        self,
        executable: str,
        url: str,
        part_path: Path,
        *,
        max_connections: int | None,
    ) -> list[str]:
        if self.method == "aria2":
            connections = str(max(1, max_connections or 8))
            return [
                executable,
                "-x",
                connections,
                "-s",
                connections,
                "--allow-overwrite=true",
                "--auto-file-renaming=false",
                "-d",
                str(part_path.parent),
                "-o",
                part_path.name,
                url,
            ]
        if self.method == "azcopy":
            return [executable, "copy", url, str(part_path), "--overwrite=true"]
        raise ValueError(f"unsupported downloader method: {self.method}")


class MultiStrategyDownloader:
    def __init__(self, downloaders: list[BatchDownloader]) -> None:
        if not downloaders:
            raise ValueError("at least one downloader is required")
        self.downloaders = downloaders

    async def download(
        self,
        url: str,
        output_path: Path,
        *,
        max_connections: int | None = None,
        resume_manifest_path: Path | None = None,
    ) -> DownloadResult:
        errors: list[str] = []
        for downloader in self.downloaders:
            try:
                kwargs: dict[str, object] = {"max_connections": max_connections}
                if "resume_manifest_path" in inspect.signature(downloader.download).parameters:
                    kwargs["resume_manifest_path"] = resume_manifest_path
                result = await downloader.download(url, output_path, **kwargs)
                if resume_manifest_path:
                    await _cleanup_resume_artifacts(Path(output_path), Path(resume_manifest_path))
                return result
            except (
                AzureServiceError,
                NetworkConnectError,
                NetworkReadError,
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx.ReadError,
                httpx.ReadTimeout,
                httpx.ProtocolError,
                OSError,
                subprocess.SubprocessError,
            ) as exc:
                errors.append(f"{type(downloader).__name__}: {exc}")
        raise NetworkReadError("all download strategies failed: " + " | ".join(errors))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


async def _cleanup_resume_artifacts(output_path: Path, manifest_path: Path) -> None:
    await _unlink_best_effort(manifest_path)
    await _unlink_best_effort(manifest_path.with_name(f".{manifest_path.name}.tmp"))
    for path in output_path.parent.glob(f".{output_path.name}.range.*.part"):
        await _unlink_best_effort(path)


def default_batch_downloader(*, max_connections: int = 8) -> MultiStrategyDownloader:
    strategies: list[BatchDownloader] = [NativeRangeDownloader(max_connections=max_connections)]
    if shutil.which("aria2c"):
        strategies.append(ExternalCommandDownloader("aria2c", method="aria2"))
    if shutil.which("azcopy"):
        strategies.append(ExternalCommandDownloader("azcopy", method="azcopy"))
    strategies.append(SingleConnectionDownloader())
    return MultiStrategyDownloader(strategies)
