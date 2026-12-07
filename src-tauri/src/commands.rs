use std::{
    io::{Read, Write},
    net::TcpStream,
    path::PathBuf,
    time::Duration,
};

use serde::{Deserialize, Serialize};
use tauri::Manager;
use tauri_plugin_opener::OpenerExt;
use uuid::Uuid;

use crate::{
    sidecar_lifecycle::SidecarLifecycleSupervisor,
    sidecar_probe::{
        classify_local_service_probe, named_pipe_is_healthy, named_pipe_roundtrip,
        read_sidecar_lock, retire_stale_lock, LocalServiceDiagnostic, SidecarResponsePayload,
    },
    sidecar_spawn::{find_sidecar, sidecar_data_dir, start_sidecar},
    update_capability::{current_update_capability, UpdateCapability},
    win_process::{process_is_alive, tcp_listener_owned_by},
};

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct RuntimeConfigResponse {
    pub(crate) api_base_url: String,
    pub(crate) session_token: String,
    pub(crate) pipe_name: Option<String>,
    pub(crate) version: String,
    pub(crate) update_capability: UpdateCapability,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct SidecarRequestPayload {
    pub(crate) method: String,
    pub(crate) path: String,
    #[serde(default)]
    pub(crate) body: Option<String>,
}

pub(crate) fn validate_local_path(path: String) -> Result<PathBuf, String> {
    let path = PathBuf::from(path);
    if !path.is_absolute() {
        return Err("local path must be absolute".to_string());
    }
    if !path.exists() {
        return Err(format!("local path does not exist: {}", path.display()));
    }
    Ok(path)
}

#[tauri::command]
pub(crate) async fn open_local_path(app: tauri::AppHandle, path: String) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        let path = validate_local_path(path)?;
        app.opener()
            .open_path(path.to_string_lossy().to_string(), None::<String>)
            .map_err(|error| error.to_string())
    })
    .await
    .map_err(|error| format!("local open task failed: {error}"))?
}

#[tauri::command]
pub(crate) async fn reveal_local_path(app: tauri::AppHandle, path: String) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        let path = validate_local_path(path)?;
        app.opener()
            .reveal_item_in_dir(path)
            .map_err(|error| error.to_string())
    })
    .await
    .map_err(|error| format!("local reveal task failed: {error}"))?
}

#[tauri::command]
pub(crate) async fn restart_local_service(
    app: tauri::AppHandle,
) -> Result<RuntimeConfigResponse, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let sidecar = find_sidecar(&app).map_err(|error| error.to_string())?;
        app.state::<SidecarLifecycleSupervisor>().shutdown_once()?;

        let data_dir = sidecar_data_dir(&app).map_err(|error| error.to_string())?;
        let lock_path = data_dir.join("sidecar.lock.json");
        if read_sidecar_lock(&lock_path).is_some() {
            retire_stale_lock(&lock_path, &sidecar).map_err(|error| error.to_string())?;
        }

        let token = Uuid::new_v4().to_string();
        let ready = start_sidecar(&app, &token).map_err(|error| error.to_string())?;
        Ok(RuntimeConfigResponse {
            api_base_url: format!("http://127.0.0.1:{}", ready.port),
            session_token: ready.token.unwrap_or(token),
            pipe_name: ready.pipe_name,
            version: ready.version,
            update_capability: current_update_capability(),
        })
    })
    .await
    .map_err(|error| format!("restart local service task failed: {error}"))?
}

#[tauri::command]
pub(crate) async fn prepare_local_service_for_update(app: tauri::AppHandle) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        app.state::<SidecarLifecycleSupervisor>().shutdown_once()?;
        Ok(())
    })
    .await
    .map_err(|error| format!("update preparation task failed: {error}"))?
}

#[tauri::command]
pub(crate) async fn sidecar_request(
    app: tauri::AppHandle,
    request: SidecarRequestPayload,
) -> Result<SidecarResponsePayload, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let method = request.method.to_uppercase();
        if !matches!(
            method.as_str(),
            "GET" | "HEAD" | "POST" | "PATCH" | "DELETE" | "OPTIONS"
        ) {
            return Err("unsupported local request method".to_string());
        }
        if !request.path.starts_with('/') || request.path.len() > 4096 {
            return Err("invalid local request path".to_string());
        }
        let state = app.state::<SidecarLifecycleSupervisor>();
        let lock_path = state
            .lock_path()?
            .ok_or_else(|| "sidecar lock is not available".to_string())?;
        let lock = read_sidecar_lock(&lock_path)
            .ok_or_else(|| "sidecar lock could not be read".to_string())?;
        let pipe_name = lock
            .pipe_name
            .ok_or_else(|| "named-pipe transport is unavailable".to_string())?;
        let body = request.body.unwrap_or_default();
        if body.len() > 8 * 1024 * 1024 {
            return Err("local request body is too large".to_string());
        }
        let payload = serde_json::json!({
            "method": method,
            "path": request.path,
            "body": body,
            "headers": {
                "authorization": format!("Bearer {}", lock.token),
                "content-type": "application/json",
            },
        });
        named_pipe_roundtrip(&pipe_name, &payload.to_string())
    })
    .await
    .map_err(|error| format!("local sidecar request task failed: {error}"))?
}

#[tauri::command]
pub(crate) async fn diagnose_local_service(
    app: tauri::AppHandle,
) -> Result<LocalServiceDiagnostic, String> {
    tauri::async_runtime::spawn_blocking(move || diagnose_local_service_sync(&app))
        .await
        .map_err(|error| format!("diagnose local service task failed: {error}"))?
}

fn diagnose_local_service_sync(app: &tauri::AppHandle) -> Result<LocalServiceDiagnostic, String> {
    let state = app.state::<SidecarLifecycleSupervisor>();
    let lock_path = state.lock_path()?;
    let Some(lock_path) = lock_path else {
        return Ok(LocalServiceDiagnostic {
            process_alive: false,
            listening_identity: false,
            tcp_connected: false,
            authenticated_http: false,
            named_pipe_responsive: false,
            failure_stage: "lock".to_string(),
            detail: "sidecar lock is not available".to_string(),
            port: None,
        });
    };
    let Some(lock) = read_sidecar_lock(&lock_path) else {
        return Ok(LocalServiceDiagnostic {
            process_alive: false,
            listening_identity: false,
            tcp_connected: false,
            authenticated_http: false,
            named_pipe_responsive: false,
            failure_stage: "lock".to_string(),
            detail: "sidecar lock could not be read".to_string(),
            port: None,
        });
    };
    let process_alive = process_is_alive(lock.pid);
    let listening_identity = tcp_listener_owned_by(lock.port, lock.pid);
    let address = std::net::SocketAddr::from(([127, 0, 0, 1], lock.port));
    let mut tcp_connected = false;
    let mut authenticated_http = false;
    let mut detail = String::new();
    match TcpStream::connect_timeout(&address, Duration::from_secs(2)) {
        Ok(mut stream) => {
            tcp_connected = true;
            let timeout = Some(Duration::from_secs(3));
            let _ = stream.set_read_timeout(timeout);
            let _ = stream.set_write_timeout(timeout);
            let request = format!(
                "GET /health/ready HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nAuthorization: Bearer {}\r\nConnection: close\r\n\r\n",
                lock.port, lock.token
            );
            if let Err(error) = stream.write_all(request.as_bytes()) {
                detail = format!("authenticated HTTP write failed: {error}");
            } else {
                let mut bytes = Vec::new();
                match stream.take(65_536).read_to_end(&mut bytes) {
                    Ok(_) => {
                        let response = String::from_utf8_lossy(&bytes);
                        authenticated_http = response.starts_with("HTTP/1.1 200")
                            || response.starts_with("HTTP/1.0 200");
                        if !authenticated_http {
                            detail = response
                                .lines()
                                .next()
                                .unwrap_or("empty HTTP response")
                                .to_string();
                        }
                    }
                    Err(error) => detail = format!("authenticated HTTP response failed: {error}"),
                }
            }
        }
        Err(error) => detail = format!("TCP connect failed: {error}"),
    }
    let named_pipe_responsive = lock
        .pipe_name
        .as_deref()
        .is_some_and(|pipe| named_pipe_is_healthy(pipe, &lock.token));
    let failure_stage = classify_local_service_probe(
        process_alive,
        listening_identity,
        tcp_connected,
        authenticated_http,
        named_pipe_responsive,
    );
    if detail.is_empty() {
        detail = match failure_stage {
            "ready" => "loopback HTTP is healthy".to_string(),
            "application_response" if named_pipe_responsive => {
                "process and emergency named pipe respond, but HTTP application response is blocked"
                    .to_string()
            }
            stage => format!("local service failed at {stage}"),
        };
    }
    Ok(LocalServiceDiagnostic {
        process_alive,
        listening_identity,
        tcp_connected,
        authenticated_http,
        named_pipe_responsive,
        failure_stage: failure_stage.to_string(),
        detail,
        port: Some(lock.port),
    })
}
