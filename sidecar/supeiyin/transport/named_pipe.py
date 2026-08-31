"""A small authenticated Windows named-pipe bridge for the desktop shell.

The pipe is deliberately a transport adapter, not a second API.  Requests are
forwarded to the already constructed FastAPI application through ASGITransport
on the sidecar event loop, so HTTP and pipe callers share authentication,
validation, state transitions and response contracts.

The implementation uses only the Windows kernel API through ``ctypes``.  This
keeps the bootstrap/runtime package independent from pywin32 and lets the
feature remain a no-op on non-Windows development/test hosts.
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import json
import os
import secrets
import threading
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

_MAX_FRAME_BYTES = 8 * 1024 * 1024
_PIPE_BUFFER_BYTES = 64 * 1024
_KERNEL32: Any | None = None
_ADVAPI32: Any | None = None
_KERNEL32_LOCK = threading.Lock()


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", ctypes.c_uint32),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.c_int),
    ]


def pipe_name_for_data_dir(data_dir: Path) -> str:
    """Return a stable, non-sensitive pipe name for one local data directory."""

    digest = hashlib.sha256(str(Path(data_dir).resolve()).encode("utf-8")).hexdigest()[:24]
    return rf"\\.\pipe\supeiyin-{digest}"


class NamedPipeServer:
    """Serve length-prefixed JSON requests over a per-user named pipe."""

    def __init__(
        self,
        app: Any,
        *,
        data_dir: Path,
        session_token: str,
        request_timeout_seconds: float = 30.0,
    ) -> None:
        self.app = app
        self.data_dir = Path(data_dir)
        self.session_token = session_token
        self.name = pipe_name_for_data_dir(self.data_dir)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._handles: set[int] = set()
        self._handles_lock = threading.Lock()
        self._started = False
        self._error: str | None = None
        self._connection_state = "idle"
        self._request_timeout_seconds = max(1.0, float(request_timeout_seconds))
        self._client_threads: set[threading.Thread] = set()
        self._client_threads_lock = threading.Lock()
        self._last_dispatch_error: str | None = None

    @property
    def available(self) -> bool:
        return os.name == "nt" and self._started and self._error is None

    def snapshot(self) -> dict[str, object]:
        return {
            "available": self.available,
            "name": self.name if os.name == "nt" else None,
            "error": self._error,
            "connection_state": self._connection_state,
            "security_scope": "current_user" if os.name == "nt" else None,
            "active_connections": len(self._handles),
            "request_timeout_seconds": self._request_timeout_seconds,
            "last_dispatch_error": self._last_dispatch_error,
        }

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        if os.name != "nt" or self._started:
            return
        self._loop = loop
        self._started = True
        self._thread = threading.Thread(
            target=self._serve,
            name="supeiyin-named-pipe",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if os.name != "nt":
            return
        self._stop.set()
        self._wake_listener()
        with self._handles_lock:
            handles = list(self._handles)
        for handle in handles:
            _close_handle(handle)
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._thread = None
        with self._client_threads_lock:
            client_threads = list(self._client_threads)
        for client_thread in client_threads:
            if client_thread.is_alive():
                client_thread.join(timeout=0.2)
        self._loop = None

    def _serve(self) -> None:
        try:
            while not self._stop.is_set():
                handle = _create_server_pipe(self.name)
                if handle is None:
                    self._error = _last_windows_error()
                    return
                self._remember_handle(handle)
                self._connection_state = "waiting_for_client"
                if not _connect_named_pipe(handle):
                    self._forget_handle(handle)
                    _close_handle(handle)
                    if self._stop.is_set():
                        return
                    self._error = f"ConnectNamedPipe failed: {_last_windows_error()}"
                    continue
                client_thread = threading.Thread(
                    target=self._serve_connected_client,
                    args=(handle,),
                    name="supeiyin-named-pipe-client",
                    daemon=True,
                )
                with self._client_threads_lock:
                    self._client_threads.add(client_thread)
                client_thread.start()
        except Exception as exc:  # pragma: no cover - defensive process boundary
            self._error = f"{type(exc).__name__}: {exc}"[:300]

    def _serve_connected_client(self, handle: int) -> None:
        current_thread = threading.current_thread()
        try:
            self._connection_state = "connected"
            if self._stop.is_set():
                return
            request = _read_frame(handle)
            self._connection_state = "request_read" if request is not None else "request_empty"
            if request is None:
                return
            response = self._dispatch(request)
            if not _write_frame(handle, response):
                self._error = f"response write failed: {_last_windows_error()}"
        except Exception as exc:  # pragma: no cover - kernel failures vary
            if not self._stop.is_set():
                self._error = f"{type(exc).__name__}: {exc}"[:300]
        finally:
            _flush_file_buffers(handle)
            _disconnect_named_pipe(handle)
            _close_handle(handle)
            self._forget_handle(handle)
            with self._client_threads_lock:
                self._client_threads.discard(current_thread)

    def _dispatch(self, request: Mapping[str, Any]) -> dict[str, Any]:
        emergency = self._dispatch_emergency(request)
        if emergency is not None:
            return emergency
        if self._is_independent_business_request(request):
            try:
                return dict(asyncio.run(self._dispatch_async(request)))
            except Exception as exc:
                self._last_dispatch_error = f"{type(exc).__name__}: {exc}"[:300]
                return {
                    "status": 503,
                    "headers": {"content-type": "text/plain; charset=utf-8"},
                    "body": (
                        "independent named pipe request failed: "
                        f"{type(exc).__name__}: {exc}"
                    )[:500],
                }
        loop = self._loop
        if loop is None or loop.is_closed():
            return {"status": 503, "headers": {}, "body": "sidecar event loop unavailable"}
        future = asyncio.run_coroutine_threadsafe(self._dispatch_async(request), loop)
        try:
            return dict(future.result(timeout=self._request_timeout_seconds))
        except Exception as exc:
            self._last_dispatch_error = f"{type(exc).__name__}: {exc}"[:300]
            return {
                "status": 503,
                "headers": {"content-type": "text/plain; charset=utf-8"},
                "body": f"named pipe request failed: {type(exc).__name__}: {exc}"[:500],
            }

    @staticmethod
    def _is_independent_business_request(request: Mapping[str, Any]) -> bool:
        """Choose operations that remain useful when the main ASGI loop is hung."""

        method = str(request.get("method") or "GET").upper()
        path = str(request.get("path") or "/").split("?", 1)[0]
        if method in {"GET", "HEAD"} and path.startswith(
            ("/accounts", "/jobs", "/job-requests/lookup", "/diagnostics")
        ):
            return True
        if path.startswith("/accounts/") and method in {"PATCH", "DELETE", "POST"}:
            # Account mutations and probes are fully awaited by their FastAPI
            # handlers; none attach work to the request loop.  Running them on
            # a temporary ASGI loop keeps account repair/test/delete available
            # when the primary event loop is stalled or WebView loopback is
            # blocked.  Timed-out mutations are still protected by the desktop
            # transport's idempotency rules before reaching this seam.
            return True
        if method == "POST" and path in {
            "/diagnostics/support-bundle",
            "/diagnostics/database/integrity",
            "/diagnostics/alignment-runtime/benchmark",
            "/diagnostics/alignment-runtime/rollback",
        }:
            # These diagnostic commands await their worker before returning and
            # do not leave asyncio tasks attached to the short-lived pipe loop.
            return True
        return method == "POST" and path in {
            "/jobs",
            "/subtitle-jobs",
            "/accounts",
        }

    def _dispatch_emergency(
        self,
        request: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Return process liveness without scheduling work on the ASGI loop."""

        method = str(request.get("method") or "GET").upper()
        path = str(request.get("path") or "/")
        if method != "GET" or path != "/health/ready":
            return None
        raw_headers = request.get("headers")
        headers = raw_headers if isinstance(raw_headers, Mapping) else {}
        authorization = next(
            (
                str(value)
                for key, value in headers.items()
                if str(key).lower() == "authorization"
            ),
            "",
        )
        if not secrets.compare_digest(
            authorization,
            f"Bearer {self.session_token}",
        ):
            return {
                "status": 401,
                "headers": {"content-type": "application/json"},
                "body": json.dumps({"detail": "invalid session token"}),
            }
        payload = {
            "status": "degraded",
            "transport": "named_pipe_emergency",
            "process_responsive": True,
            "asgi_event_loop_verified": False,
            "checked_at": datetime.now(UTC).isoformat(),
            "last_dispatch_error": self._last_dispatch_error,
        }
        return {
            "status": 200,
            "headers": {"content-type": "application/json"},
            "body": json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        }

    async def _dispatch_async(self, request: Mapping[str, Any]) -> dict[str, Any]:
        method = str(request.get("method") or "GET").upper()
        path = str(request.get("path") or "/")
        if not path.startswith("/") or len(path) > 4_096:
            return {"status": 400, "headers": {}, "body": "invalid local path"}
        body_value = request.get("body") or ""
        if not isinstance(body_value, str):
            return {"status": 400, "headers": {}, "body": "invalid request body"}
        body = body_value.encode("utf-8")
        if len(body) > _MAX_FRAME_BYTES:
            return {"status": 413, "headers": {}, "body": "request body too large"}
        headers = {
            str(key): str(value)
            for key, value in (request.get("headers") or {}).items()
            if isinstance(key, str)
        }
        headers.setdefault("authorization", f"Bearer {self.session_token}")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://supeiyin.pipe",
            follow_redirects=False,
        ) as client:
            response = await client.request(method, path, headers=headers, content=body)
            content = await response.aread()
        if len(content) > _MAX_FRAME_BYTES:
            return {"status": 413, "headers": {}, "body": "response body too large"}
        safe_headers = {
            key: value
            for key, value in response.headers.items()
            if key.lower() in {"content-type", "content-disposition", "cache-control"}
        }
        return {
            "status": response.status_code,
            "headers": safe_headers,
            "body": content.decode("utf-8", errors="replace"),
        }

    def _remember_handle(self, handle: int) -> None:
        with self._handles_lock:
            self._handles.add(handle)

    def _forget_handle(self, handle: int) -> None:
        with self._handles_lock:
            self._handles.discard(handle)

    def _wake_listener(self) -> None:
        handle = _connect_as_client(self.name)
        if handle is not None:
            _close_handle(handle)


def _kernel() -> Any:
    global _KERNEL32
    with _KERNEL32_LOCK:
        if _KERNEL32 is not None:
            return _KERNEL32
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateNamedPipeW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        kernel.CreateNamedPipeW.restype = ctypes.c_void_p
        kernel.CreateFileW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        kernel.CreateFileW.restype = ctypes.c_void_p
        kernel.ConnectNamedPipe.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel.ConnectNamedPipe.restype = ctypes.c_int
        kernel.DisconnectNamedPipe.argtypes = [ctypes.c_void_p]
        kernel.DisconnectNamedPipe.restype = ctypes.c_int
        kernel.ReadFile.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.c_void_p,
        ]
        kernel.ReadFile.restype = ctypes.c_int
        kernel.WriteFile.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.c_void_p,
        ]
        kernel.WriteFile.restype = ctypes.c_int
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel.CloseHandle.restype = ctypes.c_int
        kernel.FlushFileBuffers.argtypes = [ctypes.c_void_p]
        kernel.FlushFileBuffers.restype = ctypes.c_int
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        kernel.LocalFree.restype = ctypes.c_void_p
        _KERNEL32 = kernel
        return kernel


def _advapi() -> Any:
    global _ADVAPI32
    with _KERNEL32_LOCK:
        if _ADVAPI32 is not None:
            return _ADVAPI32
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_uint32),
        ]
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = ctypes.c_int
        _ADVAPI32 = advapi
        return advapi


def _current_user_security_attributes() -> tuple[_SecurityAttributes, ctypes.c_void_p] | None:
    """Build an owner-only DACL and fail closed if Windows rejects it."""

    descriptor = ctypes.c_void_p()
    if not _advapi().ConvertStringSecurityDescriptorToSecurityDescriptorW(
        "D:P(A;;GA;;;OW)",
        1,  # SDDL_REVISION_1
        ctypes.byref(descriptor),
        None,
    ):
        return None
    attributes = _SecurityAttributes(
        ctypes.sizeof(_SecurityAttributes),
        descriptor,
        0,
    )
    return attributes, descriptor


def _last_windows_error() -> str:
    error = ctypes.get_last_error()
    try:
        return f"WinError {error}: {ctypes.FormatError(error)}"[:300]
    except (AttributeError, OSError):
        return f"WinError {error}"


def _create_server_pipe(name: str) -> int | None:
    kernel = _kernel()
    security = _current_user_security_attributes()
    if security is None:
        ctypes.set_last_error(5)  # ERROR_ACCESS_DENIED; fail closed.
        return None
    attributes, descriptor = security
    try:
        handle = kernel.CreateNamedPipeW(
            ctypes.c_wchar_p(name),
            0x00000003,  # PIPE_ACCESS_DUPLEX
            0x00000000,  # byte stream + blocking mode
            8,  # PIPE_UNLIMITED_INSTANCES is 255; a small bound is sufficient here.
            _PIPE_BUFFER_BYTES,
            _PIPE_BUFFER_BYTES,
            0,
            ctypes.byref(attributes),
        )
    finally:
        _kernel().LocalFree(descriptor)
    invalid = ctypes.c_void_p(-1).value
    if handle in (None, invalid):
        return None
    return int(handle)


def _connect_named_pipe(handle: int) -> bool:
    kernel = _kernel()
    result = kernel.ConnectNamedPipe(ctypes.c_void_p(handle), None)
    # Temporary diagnostic output is intentionally avoided in production; the
    # return value is enough for the caller to classify the connection.
    if result:
        return True
    # ERROR_PIPE_CONNECTED means the client connected between CreateNamedPipe
    # and ConnectNamedPipe; treat it as a successful connection.
    return ctypes.get_last_error() == 535


def _connect_as_client(name: str) -> int | None:
    kernel = _kernel()
    handle = kernel.CreateFileW(
        ctypes.c_wchar_p(name),
        0x80000000 | 0x40000000,  # GENERIC_READ | GENERIC_WRITE
        0,
        None,
        3,  # OPEN_EXISTING
        0,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle in (None, invalid):
        return None
    return int(handle)


def _read_exact(handle: int, size: int) -> bytes | None:
    kernel = _kernel()
    result = bytearray()
    while len(result) < size:
        chunk = ctypes.create_string_buffer(min(_PIPE_BUFFER_BYTES, size - len(result)))
        read = ctypes.c_ulong(0)
        ok = kernel.ReadFile(
            ctypes.c_void_p(handle),
            chunk,
            len(chunk),
            ctypes.byref(read),
            None,
        )
        if not ok or read.value == 0:
            return None
        result.extend(chunk.raw[: read.value])
    return bytes(result)


def _read_frame(handle: int) -> dict[str, Any] | None:
    header = _read_exact(handle, 4)
    if header is None:
        return None
    size = int.from_bytes(header, "little")
    if size <= 0 or size > _MAX_FRAME_BYTES:
        return None
    payload = _read_exact(handle, size)
    if payload is None:
        return None
    value = json.loads(payload.decode("utf-8"))
    return value if isinstance(value, dict) else None


def _write_all(handle: int, data: bytes) -> bool:
    kernel = _kernel()
    offset = 0
    while offset < len(data):
        chunk = data[offset : offset + _PIPE_BUFFER_BYTES]
        written = ctypes.c_ulong(0)
        buffer = ctypes.create_string_buffer(chunk)
        ok = kernel.WriteFile(
            ctypes.c_void_p(handle),
            buffer,
            len(chunk),
            ctypes.byref(written),
            None,
        )
        if not ok or written.value == 0:
            return False
        offset += written.value
    return True


def _write_frame(handle: int, value: Mapping[str, Any]) -> bool:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(payload) > _MAX_FRAME_BYTES:
        return False
    return _write_all(handle, len(payload).to_bytes(4, "little") + payload)


def _disconnect_named_pipe(handle: int) -> None:
    try:
        _kernel().DisconnectNamedPipe(ctypes.c_void_p(handle))
    except Exception:
        return


def _flush_file_buffers(handle: int) -> None:
    try:
        _kernel().FlushFileBuffers(ctypes.c_void_p(handle))
    except Exception:
        return


def _close_handle(handle: int) -> None:
    try:
        _kernel().CloseHandle(ctypes.c_void_p(handle))
    except Exception:
        return


__all__ = ["NamedPipeServer", "pipe_name_for_data_dir"]
