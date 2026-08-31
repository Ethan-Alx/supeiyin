from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from fastapi import FastAPI, Request

from supeiyin.transport.named_pipe import (
    NamedPipeServer,
    _close_handle,
    _connect_as_client,
    _read_frame,
    _write_frame,
    pipe_name_for_data_dir,
)


def test_named_pipe_name_is_stable_without_exposing_data_path(tmp_path: Path) -> None:
    first = pipe_name_for_data_dir(tmp_path)
    second = pipe_name_for_data_dir(tmp_path)

    assert first == second
    assert first.startswith(r"\\.\pipe\supeiyin-")
    assert str(tmp_path) not in first


def test_emergency_health_probe_does_not_require_event_loop(tmp_path: Path) -> None:
    server = NamedPipeServer(object(), data_dir=tmp_path, session_token="secret")

    response = server._dispatch(
        {
            "method": "GET",
            "path": "/health/ready",
            "headers": {"Authorization": "Bearer secret"},
        }
    )

    assert response["status"] == 200
    payload = json.loads(str(response["body"]))
    assert payload["transport"] == "named_pipe_emergency"
    assert payload["process_responsive"] is True
    assert payload["asgi_event_loop_verified"] is False


def test_emergency_health_probe_still_requires_session_token(tmp_path: Path) -> None:
    server = NamedPipeServer(object(), data_dir=tmp_path, session_token="secret")

    response = server._dispatch(
        {"method": "GET", "path": "/health/ready", "headers": {}}
    )

    assert response["status"] == 401


def test_job_business_request_runs_without_the_owner_event_loop(tmp_path: Path) -> None:
    app = FastAPI()

    @app.get("/jobs")
    async def jobs() -> dict[str, object]:
        return {"items": [], "transport": "independent"}

    server = NamedPipeServer(app, data_dir=tmp_path, session_token="secret")
    assert server._loop is None

    response = server._dispatch(
        {
            "method": "GET",
            "path": "/jobs",
            "headers": {"authorization": "Bearer secret"},
        }
    )

    assert response["status"] == 200
    assert '"transport":"independent"' in response["body"]


def test_idempotent_job_creation_runs_without_the_owner_event_loop(tmp_path: Path) -> None:
    app = FastAPI()

    @app.post("/jobs")
    async def create_job(request: Request) -> dict[str, object]:
        payload = await request.json()
        return {"accepted": True, "client_request_id": payload["client_request_id"]}

    server = NamedPipeServer(app, data_dir=tmp_path, session_token="secret")

    response = server._dispatch(
        {
            "method": "POST",
            "path": "/jobs",
            "body": '{"client_request_id":"request-safe-retry"}',
            "headers": {
                "authorization": "Bearer secret",
                "content-type": "application/json",
            },
        }
    )

    assert response["status"] == 200
    assert '"client_request_id":"request-safe-retry"' in response["body"]


def test_account_and_diagnostic_operations_run_without_the_owner_event_loop(
    tmp_path: Path,
) -> None:
    app = FastAPI()

    @app.patch("/accounts/account-1")
    async def update_account() -> dict[str, object]:
        return {"updated": True}

    @app.delete("/accounts/account-1", status_code=204, response_model=None)
    async def delete_account() -> None:
        return None

    @app.post("/accounts/account-1/test")
    async def test_account() -> dict[str, object]:
        return {"tested": True}

    @app.get("/diagnostics/support")
    async def support() -> dict[str, object]:
        return {"diagnostic": True}

    @app.post("/diagnostics/support-bundle")
    async def support_bundle() -> dict[str, object]:
        return {"bundle_path": "diagnostic.zip"}

    server = NamedPipeServer(app, data_dir=tmp_path, session_token="secret")
    assert server._loop is None

    requests = (
        ("PATCH", "/accounts/account-1", '{"note":"updated"}', 200),
        ("POST", "/accounts/account-1/test", "{}", 200),
        ("GET", "/diagnostics/support", "", 200),
        ("POST", "/diagnostics/support-bundle", "{}", 200),
        ("DELETE", "/accounts/account-1", "", 204),
    )
    for method, path, body, expected_status in requests:
        response = server._dispatch(
            {
                "method": method,
                "path": path,
                "body": body,
                "headers": {
                    "authorization": "Bearer secret",
                    "content-type": "application/json",
                },
            }
        )
        assert response["status"] == expected_status, response


@pytest.mark.asyncio
async def test_named_pipe_dispatch_uses_the_same_asgi_app() -> None:
    app = FastAPI()

    @app.post("/echo")
    async def echo(request: Request) -> dict[str, str]:
        return {"body": (await request.body()).decode("utf-8")}

    server = NamedPipeServer(
        app,
        data_dir=Path("C:/SuPeiYin-Test"),
        session_token="test-token",
    )
    server._loop = asyncio.get_running_loop()

    response = await server._dispatch_async(
        {
            "method": "POST",
            "path": "/echo",
            "body": '{"ok":true}',
            "headers": {"authorization": "Bearer test-token"},
        }
    )

    assert response["status"] == 200
    assert '"body":"{\\"ok\\":true}"' in response["body"]


@pytest.mark.skipif(os.name != "nt", reason="Windows named-pipe kernel transport")
@pytest.mark.asyncio
async def test_named_pipe_kernel_roundtrip() -> None:
    app = FastAPI()

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    server = NamedPipeServer(
        app,
        data_dir=Path("C:/SuPeiYin-Kernel-Test"),
        session_token="test-token",
    )
    server.start(asyncio.get_running_loop())
    handle = None
    try:
        for _ in range(50):
            handle = _connect_as_client(server.name)
            if handle is not None:
                break
            await asyncio.sleep(0.02)
        assert handle is not None
        assert _write_frame(
            handle,
            {
                "method": "GET",
                "path": "/health",
                "headers": {"authorization": "Bearer test-token"},
            },
        )
        response = await asyncio.to_thread(_read_frame, handle)
        assert response is not None
        assert response["status"] == 200
        assert '"status":"ok"' in response["body"]
    finally:
        if handle is not None:
            _close_handle(handle)
        server.stop()
