import json
from pathlib import Path

from fastapi.testclient import TestClient

from supeiyin.api.main import build_listening_event, build_runtime, reserve_loopback_socket


def test_sidecar_reserves_random_loopback_port() -> None:
    socket = reserve_loopback_socket()
    try:
        host, port = socket.getsockname()
        assert host == "127.0.0.1"
        assert port > 0
    finally:
        socket.close()


def test_listening_event_contains_port_but_never_claims_readiness_or_exposes_token() -> None:
    event = json.loads(build_listening_event(49152))

    assert event["event"] == "listening"
    assert event["port"] == 49152
    assert "token" not in event


def test_runtime_wires_health_api_and_single_repository(tmp_path: Path) -> None:
    runtime = build_runtime(tmp_path, session_token="session-secret")
    client = TestClient(runtime.app)

    response = client.get(
        "/health",
        headers={"Authorization": "Bearer session-secret"},
    )

    assert response.status_code == 200
    assert runtime.repository.database_path == tmp_path / "jobs.db"
    assert runtime.manager.repository.base_repository is runtime.repository
    assert runtime.manager.rest_runner.gates.per_key_requests_limit == 5

    accounts = client.get(
        "/accounts",
        headers={"Authorization": "Bearer session-secret"},
    )
    assert accounts.status_code == 200

    diagnostics = client.get(
        "/diagnostics/support",
        headers={"Authorization": "Bearer session-secret"},
    ).json()
    stages = diagnostics["startup_timings"]["stages"]
    assert stages["database_open"]["count"] == 1
    # Account reads happen after authenticated API readiness and must not
    # delay the sidecar's startup probe.
    assert "local_accounts_read" not in stages
    assert stages["frontend_first_api_wait"]["count"] == 1
    assert stages["frontend_first_api_request"]["count"] == 1


def test_runtime_discovers_ffmpeg_next_to_sidecar_data_dir(tmp_path: Path) -> None:
    data_dir = tmp_path / "app-local-data" / "sidecar"
    ffmpeg_path = tmp_path / "app-local-data" / "resources" / "ffmpeg" / "ffmpeg.exe"
    ffmpeg_path.parent.mkdir(parents=True)
    ffmpeg_path.write_bytes(b"fake exe")

    runtime = build_runtime(data_dir, session_token="session-secret")

    assert runtime.manager.rest_runner.ffmpeg_path == ffmpeg_path
    assert runtime.manager.batch_runner.ffmpeg_path == ffmpeg_path


def test_runtime_discovers_shared_subtitle_aligner_ffmpeg(
    tmp_path: Path,
    monkeypatch,
) -> None:
    local_app_data = tmp_path / "local-app-data"
    ffmpeg_path = local_app_data / "InkForgeSubtitleAligner" / "bin" / "ffmpeg.exe"
    ffmpeg_path.parent.mkdir(parents=True)
    ffmpeg_path.write_bytes(b"fake exe")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))

    runtime = build_runtime(
        local_app_data / "com.inkforge.supeiyin" / "sidecar",
        session_token="session-secret",
    )

    assert runtime.manager.rest_runner.ffmpeg_path == ffmpeg_path
    assert runtime.manager.batch_runner.ffmpeg_path == ffmpeg_path
