use std::{
    collections::HashMap,
    io::{Read, Write},
    net::TcpStream,
    path::{Path, PathBuf},
    process::Child,
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use serde::{Deserialize, Serialize};
use uuid::Uuid;

#[cfg(windows)]
use crate::named_pipe;
use crate::win_process::{
    normalized_windows_path, process_is_alive, query_process_identity, terminate_process_tree,
    ProcessIdentity,
};

#[derive(Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct SidecarResponsePayload {
    pub(crate) status: u16,
    #[serde(default)]
    pub(crate) headers: HashMap<String, String>,
    #[serde(default)]
    pub(crate) body: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct LocalServiceDiagnostic {
    pub(crate) process_alive: bool,
    pub(crate) listening_identity: bool,
    pub(crate) tcp_connected: bool,
    pub(crate) authenticated_http: bool,
    pub(crate) named_pipe_responsive: bool,
    pub(crate) failure_stage: String,
    pub(crate) detail: String,
    pub(crate) port: Option<u16>,
}

#[derive(Debug, Deserialize, Serialize)]
pub(crate) struct SidecarLock {
    pub(crate) pid: u32,
    pub(crate) port: u16,
    pub(crate) token: String,
    pub(crate) version: String,
    pub(crate) started_at_unix: u64,
    #[serde(default)]
    pub(crate) owner_pid: Option<u32>,
    #[serde(default)]
    pub(crate) pipe_name: Option<String>,
    #[serde(default)]
    pub(crate) executable_path: Option<PathBuf>,
    #[serde(default)]
    pub(crate) process_started_at_unix: Option<u64>,
}

pub(crate) fn classify_local_service_probe(
    process_alive: bool,
    listening_identity: bool,
    tcp_connected: bool,
    authenticated_http: bool,
    _named_pipe_responsive: bool,
) -> &'static str {
    if !process_alive {
        "process"
    } else if !listening_identity {
        "bind"
    } else if !tcp_connected {
        "tcp_connect"
    } else if !authenticated_http {
        "application_response"
    } else {
        "ready"
    }
}

pub(crate) fn should_reuse_sidecar(
    lock: &SidecarLock,
    expected_version: &str,
    owner_alive: bool,
    healthy: bool,
) -> bool {
    lock.owner_pid.is_some() && owner_alive && healthy && lock.version == expected_version
}

pub(crate) fn stale_lock_matches_process(
    lock: &SidecarLock,
    expected_sidecar: &Path,
    observed: &ProcessIdentity,
) -> bool {
    let Some(recorded_path) = lock.executable_path.as_deref() else {
        return false;
    };
    let Some(recorded_started_at) = lock.process_started_at_unix else {
        return false;
    };
    normalized_windows_path(recorded_path) == normalized_windows_path(expected_sidecar)
        && normalized_windows_path(&observed.executable_path)
            == normalized_windows_path(expected_sidecar)
        && observed.started_at_unix == recorded_started_at
        && observed.parent_pid == lock.owner_pid
}

pub(crate) fn quarantine_lock(path: &PathBuf) -> std::io::Result<PathBuf> {
    let suffix = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis();
    let quarantined = path.with_file_name(format!(
        "sidecar.lock.stale.{suffix}.{}.json",
        Uuid::new_v4()
    ));
    std::fs::rename(path, &quarantined)?;
    Ok(quarantined)
}

pub(crate) fn retire_stale_lock(
    lock_path: &PathBuf,
    expected_sidecar: &Path,
) -> Result<(), Box<dyn std::error::Error>> {
    let Some(lock) = read_sidecar_lock(lock_path) else {
        return Ok(());
    };
    if !process_is_alive(lock.pid) {
        let _ = quarantine_lock(lock_path)?;
        return Ok(());
    }
    let observed = query_process_identity(lock.pid);
    if observed
        .as_ref()
        .is_some_and(|identity| stale_lock_matches_process(&lock, expected_sidecar, identity))
    {
        terminate_process_tree(lock.pid)?;
        let _ = quarantine_lock(lock_path)?;
        return Ok(());
    }
    let quarantined = quarantine_lock(lock_path)?;
    Err(format!(
        "stale sidecar lock identity could not be verified; quarantined {} and refused to terminate PID {}",
        quarantined.display(),
        lock.pid
    )
    .into())
}

pub(crate) fn read_sidecar_lock(path: &PathBuf) -> Option<SidecarLock> {
    let content = std::fs::read_to_string(path).ok()?;
    serde_json::from_str(&content).ok()
}

pub(crate) fn write_sidecar_lock(
    path: &PathBuf,
    lock: &SidecarLock,
) -> Result<(), Box<dyn std::error::Error>> {
    let part_path = path.with_extension(format!("json.{}.part", Uuid::new_v4()));
    std::fs::write(&part_path, serde_json::to_vec_pretty(lock)?)?;
    let _ = std::fs::remove_file(path);
    std::fs::rename(part_path, path)?;
    Ok(())
}

pub(crate) fn sidecar_is_healthy(port: u16, token: &str) -> bool {
    sidecar_is_healthy_with_timeout(port, token, Duration::from_secs(5))
}

pub(crate) fn wait_for_sidecar_transport(
    port: u16,
    token: &str,
    pipe_name: Option<&str>,
    timeout: Duration,
) -> bool {
    let deadline = std::time::Instant::now() + timeout;
    while std::time::Instant::now() < deadline {
        if sidecar_is_healthy_with_timeout(port, token, Duration::from_millis(500)) {
            return true;
        }
        if pipe_name.is_some_and(|pipe| named_pipe_is_healthy(pipe, token)) {
            return true;
        }
        thread::sleep(Duration::from_millis(100));
    }
    false
}

pub(crate) fn sidecar_is_healthy_with_timeout(
    port: u16,
    token: &str,
    timeout: Duration,
) -> bool {
    let address = std::net::SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = match TcpStream::connect_timeout(&address, timeout) {
        Ok(stream) => stream,
        Err(_) => return false,
    };
    let timeout = Some(timeout);
    let _ = stream.set_read_timeout(timeout);
    let _ = stream.set_write_timeout(timeout);
    let request = format!(
        "GET /health/ready HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nAuthorization: Bearer {token}\r\nConnection: close\r\n\r\n"
    );
    if stream.write_all(request.as_bytes()).is_err() {
        return false;
    }
    let mut bytes = Vec::new();
    if stream.take(65_536).read_to_end(&mut bytes).is_err() {
        return false;
    }
    let response = String::from_utf8_lossy(&bytes);
    if !(response.starts_with("HTTP/1.1 200") || response.starts_with("HTTP/1.0 200")) {
        return false;
    }
    if let Some((_, body)) = response.split_once("\r\n\r\n") {
        if let Ok(parsed) = serde_json::from_str::<serde_json::Value>(body.trim()) {
            if let Some(status) = parsed.get("status").and_then(|v| v.as_str()) {
                return matches!(status, "ready" | "recovering" | "degraded");
            }
        }
    }
    response.contains("\"status\":\"ready\"")
        || response.contains("\"status\":\"recovering\"")
        || response.contains("\"status\":\"degraded\"")
}

pub(crate) fn named_pipe_roundtrip(
    pipe_name: &str,
    payload: &str,
) -> Result<SidecarResponsePayload, String> {
    named_pipe_roundtrip_with_timeout(pipe_name, payload, Duration::from_secs(30))
}

pub(crate) fn named_pipe_roundtrip_with_timeout(
    pipe_name: &str,
    payload: &str,
    timeout: Duration,
) -> Result<SidecarResponsePayload, String> {
    #[cfg(windows)]
    {
        let response = named_pipe::roundtrip(pipe_name, payload, timeout)?;
        serde_json::from_slice::<SidecarResponsePayload>(&response)
            .map_err(|error| format!("named-pipe response JSON failed: {error}"))
    }
    #[cfg(not(windows))]
    {
        let _ = (pipe_name, payload, timeout);
        Err("named-pipe transport is only available on Windows".to_string())
    }
}

pub(crate) fn named_pipe_is_healthy(pipe_name: &str, token: &str) -> bool {
    let payload = serde_json::json!({
        "method": "GET",
        "path": "/health/ready",
        "body": "",
        "headers": {"authorization": format!("Bearer {token}")},
    });
    named_pipe_roundtrip_with_timeout(pipe_name, &payload.to_string(), Duration::from_millis(800))
        .is_ok_and(|response| {
            response.status == 200
                && (response.body.contains("\"ready\"")
                    || response.body.contains("\"recovering\"")
                    || response.body.contains("\"degraded\""))
        })
}

pub(crate) fn request_sidecar_shutdown(lock_path: &PathBuf) -> bool {
    let Some(lock) = read_sidecar_lock(lock_path) else {
        return false;
    };
    let socket_address = std::net::SocketAddr::from(([127, 0, 0, 1], lock.port));
    if let Ok(mut stream) = TcpStream::connect_timeout(&socket_address, Duration::from_millis(500))
    {
        let _ = stream.set_read_timeout(Some(Duration::from_millis(800)));
        let _ = stream.set_write_timeout(Some(Duration::from_millis(800)));
        let request = format!(
            "POST /lifecycle/shutdown HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nAuthorization: Bearer {}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            lock.port, lock.token
        );
        if stream.write_all(request.as_bytes()).is_ok() {
            let mut bytes = Vec::new();
            if stream.take(16_384).read_to_end(&mut bytes).is_ok() {
                let response = String::from_utf8_lossy(&bytes);
                if response.starts_with("HTTP/1.1 200") || response.starts_with("HTTP/1.0 200") {
                    return true;
                }
            }
        }
    }
    let Some(pipe_name) = lock.pipe_name.as_deref() else {
        return false;
    };
    let payload = serde_json::json!({
        "method": "POST",
        "path": "/lifecycle/shutdown",
        "body": "",
        "headers": {"authorization": format!("Bearer {}", lock.token)},
    });
    named_pipe_roundtrip_with_timeout(pipe_name, &payload.to_string(), Duration::from_secs(2))
        .is_ok_and(|response| response.status == 200)
}

pub(crate) fn stop_child_gracefully(child: &mut Child, lock_path: Option<&PathBuf>) {
    if let Some(path) = lock_path {
        let _ = request_sidecar_shutdown(path);
    }
    let deadline = std::time::Instant::now() + Duration::from_secs(25);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return,
            Ok(None) if std::time::Instant::now() < deadline => {
                thread::sleep(Duration::from_millis(100));
            }
            Ok(None) | Err(_) => {
                let _ = terminate_process_tree(child.id());
                let _ = child.wait();
                return;
            }
        }
    }
}
