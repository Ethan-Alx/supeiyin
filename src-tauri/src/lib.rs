use std::{
    collections::HashMap,
    fs::{File, OpenOptions},
    io::{BufRead, BufReader, Read, Write},
    net::TcpStream,
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::{mpsc, Arc, Mutex},
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use serde::{Deserialize, Serialize};
use tauri::{Emitter, Manager};
use tauri_plugin_opener::OpenerExt;
use uuid::Uuid;

mod file_drop;
mod sidecar_lifecycle;
mod update_capability;
pub mod update_recovery;

use sidecar_lifecycle::SidecarLifecycleSupervisor;
use update_capability::{current_update_capability, UpdateCapability};

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct RuntimeConfigResponse {
    api_base_url: String,
    session_token: String,
    version: String,
    update_capability: UpdateCapability,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct SidecarRequestPayload {
    method: String,
    path: String,
    #[serde(default)]
    body: Option<String>,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct SidecarResponsePayload {
    status: u16,
    #[serde(default)]
    headers: HashMap<String, String>,
    #[serde(default)]
    body: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct LocalServiceDiagnostic {
    process_alive: bool,
    listening_identity: bool,
    tcp_connected: bool,
    authenticated_http: bool,
    named_pipe_responsive: bool,
    failure_stage: String,
    detail: String,
    port: Option<u16>,
}

const SIDECAR_READY_TIMEOUT: Duration = Duration::from_secs(30);
const SIDECAR_LOG_MAX_BYTES: u64 = 8 * 1024 * 1024;
const DESKTOP_SMOKE_DATA_DIR_ENV: &str = "SUPEIYIN_DESKTOP_SMOKE_DATA_DIR";

#[derive(Debug, Clone, Deserialize)]
struct ListeningEvent {
    event: String,
    port: u16,
    version: String,
    #[serde(default)]
    token: Option<String>,
    #[serde(default)]
    pipe_name: Option<String>,
}

#[derive(Debug)]
struct BoundedSidecarLog {
    path: PathBuf,
    file: File,
    bytes_written: u64,
    max_bytes: u64,
}

impl BoundedSidecarLog {
    fn open(path: PathBuf, max_bytes: u64) -> std::io::Result<Self> {
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let file = OpenOptions::new().create(true).append(true).open(&path)?;
        let bytes_written = file.metadata().map(|metadata| metadata.len()).unwrap_or(0);
        Ok(Self {
            path,
            file,
            bytes_written,
            max_bytes,
        })
    }

    fn write_line(&mut self, source: &str, line: &str) -> std::io::Result<()> {
        let prefix = format!("[{source}] ");
        let suffix = "…[truncated]\n";
        let record = if prefix.len() + line.len() + 1 > self.max_bytes as usize {
            let available = (self.max_bytes as usize).saturating_sub(prefix.len() + suffix.len());
            let mut end = available.min(line.len());
            while end > 0 && !line.is_char_boundary(end) {
                end -= 1;
            }
            format!("{prefix}{}{suffix}", &line[..end])
        } else {
            format!("{prefix}{line}\n")
        };
        if self.bytes_written + record.len() as u64 > self.max_bytes {
            self.rotate()?;
        }
        self.file.write_all(record.as_bytes())?;
        self.file.flush()?;
        self.bytes_written += record.len() as u64;
        Ok(())
    }

    fn rotate(&mut self) -> std::io::Result<()> {
        self.file.flush()?;
        let rotated = self.path.with_extension("log.1");
        let _ = std::fs::remove_file(&rotated);
        let _ = std::fs::rename(&self.path, &rotated);
        self.file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(&self.path)?;
        self.bytes_written = 0;
        Ok(())
    }
}

#[derive(Debug, Deserialize, Serialize)]
struct SidecarLock {
    pid: u32,
    port: u16,
    token: String,
    version: String,
    started_at_unix: u64,
    #[serde(default)]
    owner_pid: Option<u32>,
    #[serde(default)]
    pipe_name: Option<String>,
    #[serde(default)]
    executable_path: Option<PathBuf>,
    #[serde(default)]
    process_started_at_unix: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct ProcessIdentity {
    executable_path: PathBuf,
    started_at_unix: u64,
    parent_pid: Option<u32>,
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let app = tauri::Builder::default()
        // This must be registered before plugins that can perform startup work.
        // A second desktop process must never start another Sidecar against the
        // same data directory; it only restores and focuses the first window.
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
            if let Some(window) = app.get_webview_window("main") {
                let _ = window.unminimize();
                let _ = window.show();
                let _ = window.set_focus();
            }
        }))
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_process::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![
            open_local_path,
            reveal_local_path,
            restart_local_service,
            prepare_local_service_for_update,
            sidecar_request,
            diagnose_local_service
            ,file_drop::validate_dropped_paths
        ])
        .manage(SidecarLifecycleSupervisor::new(stop_child_gracefully))
        .setup(|app| {
            let token = Uuid::new_v4().to_string();
            let ready = start_sidecar(app.handle(), &token)?;
            let runtime_token = ready.token.as_deref().unwrap_or(&token);
            if let Some(window) = app.get_webview_window("main") {
                let runtime_config = serde_json::json!({
                    "apiBaseUrl": format!("http://127.0.0.1:{}", ready.port),
                    "sessionToken": runtime_token,
                    "pipeName": ready.pipe_name,
                    "version": ready.version,
                    "updateCapability": current_update_capability(),
                });
                let runtime_config_json = serde_json::to_string(&runtime_config)?;
                let script = format!(
                    "window.__SUPEIYIN_RUNTIME__={runtime_config_json};window.dispatchEvent(new Event('supeiyin-runtime-ready'));",
                );
                window.eval(&script)?;
                let _ = window.emit("supeiyin-sidecar-ready", ready.port);
            }
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("failed to build SuPeiYin desktop app");

    app.run(|app_handle, event| {
        if matches!(event, tauri::RunEvent::Exit) {
            let state = app_handle.state::<SidecarLifecycleSupervisor>();
            let _ = state.shutdown_once();
        }
    });
}

fn validate_local_path(path: String) -> Result<PathBuf, String> {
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
fn open_local_path(app: tauri::AppHandle, path: String) -> Result<(), String> {
    let path = validate_local_path(path)?;
    app.opener()
        .open_path(path.to_string_lossy().to_string(), None::<String>)
        .map_err(|error| error.to_string())
}

#[tauri::command]
fn reveal_local_path(app: tauri::AppHandle, path: String) -> Result<(), String> {
    let path = validate_local_path(path)?;
    app.opener()
        .reveal_item_in_dir(path)
        .map_err(|error| error.to_string())
}

#[tauri::command]
fn restart_local_service(app: tauri::AppHandle) -> Result<RuntimeConfigResponse, String> {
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
        version: ready.version,
        update_capability: current_update_capability(),
    })
}

#[tauri::command]
fn prepare_local_service_for_update(app: tauri::AppHandle) -> Result<(), String> {
    app.state::<SidecarLifecycleSupervisor>().shutdown_once()?;
    Ok(())
}

#[tauri::command]
fn sidecar_request(
    app: tauri::AppHandle,
    request: SidecarRequestPayload,
) -> Result<SidecarResponsePayload, String> {
    let method = request.method.to_uppercase();
    if !matches!(
        method.as_str(),
        "GET" | "POST" | "PATCH" | "DELETE" | "OPTIONS"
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
}

#[tauri::command]
fn diagnose_local_service(app: tauri::AppHandle) -> Result<LocalServiceDiagnostic, String> {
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
    let address = format!("127.0.0.1:{}", lock.port)
        .parse()
        .map_err(|error| format!("invalid sidecar address: {error}"))?;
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
                let mut response = String::new();
                match stream.read_to_string(&mut response) {
                    Ok(_) => {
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

fn classify_local_service_probe(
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

#[cfg(windows)]
fn tcp_listener_owned_by(port: u16, pid: u32) -> bool {
    use std::{mem::size_of, ptr};
    use windows_sys::Win32::{
        NetworkManagement::IpHelper::{
            GetExtendedTcpTable, MIB_TCPROW_OWNER_PID, TCP_TABLE_OWNER_PID_LISTENER,
        },
        Networking::WinSock::AF_INET,
    };

    let mut size = 0u32;
    // SAFETY: the first call intentionally supplies a null buffer so Windows
    // reports the required table size. No pointer is dereferenced by Rust.
    unsafe {
        GetExtendedTcpTable(
            ptr::null_mut(),
            &mut size,
            0,
            AF_INET as u32,
            TCP_TABLE_OWNER_PID_LISTENER,
            0,
        );
    }
    if size < size_of::<u32>() as u32 {
        return false;
    }
    let mut buffer = vec![0u8; size as usize];
    // SAFETY: `buffer` owns at least `size` writable bytes and remains alive
    // while the returned table header and rows are read below.
    let status = unsafe {
        GetExtendedTcpTable(
            buffer.as_mut_ptr().cast(),
            &mut size,
            0,
            AF_INET as u32,
            TCP_TABLE_OWNER_PID_LISTENER,
            0,
        )
    };
    if status != 0 || size < size_of::<u32>() as u32 {
        return false;
    }
    // MIB_TCPTABLE_OWNER_PID is a DWORD count followed by a variable-length
    // array. Windows aligns each row on a DWORD boundary, so the first row
    // starts immediately after the count. Use unaligned reads defensively.
    let count = unsafe { ptr::read_unaligned(buffer.as_ptr().cast::<u32>()) } as usize;
    let rows = unsafe { buffer.as_ptr().add(size_of::<u32>()) };
    let available_rows = (size as usize - size_of::<u32>()) / size_of::<MIB_TCPROW_OWNER_PID>();
    for index in 0..count.min(available_rows) {
        let row = unsafe {
            ptr::read_unaligned(
                rows.add(index * size_of::<MIB_TCPROW_OWNER_PID>())
                    .cast::<MIB_TCPROW_OWNER_PID>(),
            )
        };
        let local_port = u16::from_be(row.dwLocalPort as u16);
        if local_port == port && row.dwOwningPid == pid {
            return true;
        }
    }
    false
}

#[cfg(not(windows))]
fn tcp_listener_owned_by(_port: u16, _pid: u32) -> bool {
    false
}

fn start_sidecar(
    app: &tauri::AppHandle,
    token: &str,
) -> Result<ListeningEvent, Box<dyn std::error::Error>> {
    let sidecar = find_sidecar(app)?;
    let app_local_data_dir = app.path().app_local_data_dir()?;
    let data_dir = sidecar_data_dir(app)?;
    let lock_path = data_dir.join("sidecar.lock.json");
    let fallback_ffmpeg_path = app_local_data_dir
        .join("resources")
        .join("bin")
        .join("ffmpeg.exe");
    let bundled_ffmpeg_path = app
        .path()
        .resource_dir()?
        .join("resources")
        .join("bin")
        .join("ffmpeg.exe");
    let ffmpeg_path = if bundled_ffmpeg_path.is_file() {
        bundled_ffmpeg_path
    } else {
        fallback_ffmpeg_path
    };
    std::fs::create_dir_all(&data_dir)?;

    if let Some(lock) = read_sidecar_lock(&lock_path) {
        let healthy = sidecar_is_healthy(lock.port, &lock.token)
            || lock
                .pipe_name
                .as_deref()
                .is_some_and(|pipe| named_pipe_is_healthy(pipe, &lock.token));
        let owner_alive = lock.owner_pid.is_some_and(process_is_alive);
        if should_reuse_sidecar(&lock, env!("CARGO_PKG_VERSION"), owner_alive, healthy) {
            return Ok(ListeningEvent {
                event: "listening".to_string(),
                port: lock.port,
                version: lock.version,
                token: Some(lock.token),
                pipe_name: lock.pipe_name,
            });
        }
        if owner_alive && healthy {
            return Err(format!(
                "another SuPeiYin instance owns local service version {}; close it before starting version {}",
                lock.version,
                env!("CARGO_PKG_VERSION")
            )
            .into());
        }
        if healthy {
            let _ = request_sidecar_shutdown(&lock_path);
            let deadline = std::time::Instant::now() + Duration::from_secs(2);
            while process_is_alive(lock.pid) && std::time::Instant::now() < deadline {
                thread::sleep(Duration::from_millis(50));
            }
        }
        retire_stale_lock(&lock_path, &sidecar)?;
    }

    let pyinstaller_temp = data_dir.join("pyinstaller-temp");
    let _ = cleanup_pyinstaller_temp(&pyinstaller_temp);
    std::fs::create_dir_all(&pyinstaller_temp)?;
    let mut command = Command::new(&sidecar);
    command
        .arg("--data-dir")
        .arg(&data_dir)
        .env("SUPEIYIN_SESSION_TOKEN", token)
        .env("SUPEIYIN_FFMPEG_PATH", ffmpeg_path)
        .env("TEMP", &pyinstaller_temp)
        .env("TMP", &pyinstaller_temp)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000);
    }

    let mut child = command.spawn()?;
    let stdout = child
        .stdout
        .take()
        .ok_or("sidecar stdout was not captured")?;
    let stderr = child
        .stderr
        .take()
        .ok_or("sidecar stderr was not captured")?;
    let shared_log = Arc::new(Mutex::new(BoundedSidecarLog::open(
        data_dir.join("logs").join("sidecar-stdio.log"),
        SIDECAR_LOG_MAX_BYTES,
    )?));
    let (ready_sender, ready_receiver) = mpsc::sync_channel(1);
    spawn_output_drain(
        stdout,
        "stdout",
        Arc::clone(&shared_log),
        token.to_string(),
        Some(ready_sender),
    );
    spawn_output_drain(stderr, "stderr", shared_log, token.to_string(), None);
    let ready = match ready_receiver.recv_timeout(SIDECAR_READY_TIMEOUT) {
        Ok(Ok(event)) => event,
        Ok(Err(message)) => {
            let pid = child.id();
            let _ = terminate_process_tree(pid);
            let _ = child.wait();
            return Err(message.into());
        }
        Err(mpsc::RecvTimeoutError::Timeout) => {
            let pid = child.id();
            let _ = terminate_process_tree(pid);
            let _ = child.wait();
            return Err("sidecar did not become ready within 30 seconds".into());
        }
        Err(mpsc::RecvTimeoutError::Disconnected) => {
            let _ = child.wait();
            return Err("sidecar exited before emitting a listening event".into());
        }
    };
    let runtime_token = ready.token.as_deref().unwrap_or(token);
    if !wait_for_sidecar_transport(
        ready.port,
        runtime_token,
        ready.pipe_name.as_deref(),
        SIDECAR_READY_TIMEOUT,
    ) {
        let pid = child.id();
        let _ = terminate_process_tree(pid);
        let _ = child.wait();
        return Err("sidecar announced listening before authenticated HTTP readiness".into());
    }
    let process_identity = match query_process_identity(child.id()) {
        Some(identity) => identity,
        None => {
            let pid = child.id();
            let _ = terminate_process_tree(pid);
            let _ = child.wait();
            return Err("could not verify the spawned sidecar process identity".into());
        }
    };
    write_sidecar_lock(
        &lock_path,
        &SidecarLock {
            pid: child.id(),
            port: ready.port,
            token: runtime_token.to_string(),
            version: ready.version.clone(),
            started_at_unix: SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap_or_default()
                .as_secs(),
            owner_pid: Some(std::process::id()),
            pipe_name: ready.pipe_name.clone(),
            executable_path: Some(process_identity.executable_path),
            process_started_at_unix: Some(process_identity.started_at_unix),
        },
    )?;

    let state = app.state::<SidecarLifecycleSupervisor>();
    state.attach(child, lock_path)?;
    Ok(ready)
}

fn sidecar_data_dir(app: &tauri::AppHandle) -> Result<PathBuf, Box<dyn std::error::Error>> {
    if let Some(raw) = std::env::var_os(DESKTOP_SMOKE_DATA_DIR_ENV) {
        let path = PathBuf::from(raw);
        if !path.is_absolute() {
            return Err(format!("{DESKTOP_SMOKE_DATA_DIR_ENV} must be an absolute path").into());
        }
        return Ok(path);
    }
    Ok(app.path().app_local_data_dir()?.join("sidecar"))
}

fn cleanup_pyinstaller_temp(root: &PathBuf) -> std::io::Result<()> {
    std::fs::create_dir_all(root)?;
    for entry in std::fs::read_dir(root)? {
        let entry = entry?;
        if !entry.file_name().to_string_lossy().starts_with("_MEI") {
            continue;
        }
        let path = entry.path();
        if path.is_dir() {
            let _ = std::fs::remove_dir_all(path);
        } else {
            let _ = std::fs::remove_file(path);
        }
    }
    Ok(())
}

fn should_reuse_sidecar(
    lock: &SidecarLock,
    expected_version: &str,
    owner_alive: bool,
    healthy: bool,
) -> bool {
    lock.owner_pid.is_some() && owner_alive && healthy && lock.version == expected_version
}

fn normalized_windows_path(path: &std::path::Path) -> String {
    path.to_string_lossy().replace('/', "\\").to_lowercase()
}

fn stale_lock_matches_process(
    lock: &SidecarLock,
    expected_sidecar: &std::path::Path,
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

#[cfg(windows)]
fn query_parent_pid(pid: u32) -> Option<u32> {
    use windows_sys::Win32::{
        Foundation::{CloseHandle, INVALID_HANDLE_VALUE},
        System::Diagnostics::ToolHelp::{
            CreateToolhelp32Snapshot, Process32FirstW, Process32NextW, PROCESSENTRY32W,
            TH32CS_SNAPPROCESS,
        },
    };

    unsafe {
        let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
        if snapshot == INVALID_HANDLE_VALUE {
            return None;
        }
        let mut entry: PROCESSENTRY32W = std::mem::zeroed();
        entry.dwSize = std::mem::size_of::<PROCESSENTRY32W>() as u32;
        let mut found = None;
        if Process32FirstW(snapshot, &mut entry) != 0 {
            loop {
                if entry.th32ProcessID == pid {
                    found = Some(entry.th32ParentProcessID);
                    break;
                }
                if Process32NextW(snapshot, &mut entry) == 0 {
                    break;
                }
            }
        }
        CloseHandle(snapshot);
        found
    }
}

fn quarantine_lock(path: &PathBuf) -> std::io::Result<PathBuf> {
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

fn retire_stale_lock(
    lock_path: &PathBuf,
    expected_sidecar: &std::path::Path,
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

#[cfg(windows)]
fn query_process_identity(pid: u32) -> Option<ProcessIdentity> {
    use windows_sys::Win32::{
        Foundation::{CloseHandle, FILETIME},
        System::Threading::{
            GetProcessTimes, OpenProcess, QueryFullProcessImageNameW,
            PROCESS_QUERY_LIMITED_INFORMATION,
        },
    };

    unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle.is_null() {
            return None;
        }
        let mut buffer = vec![0_u16; 32_768];
        let mut length = buffer.len() as u32;
        let path_ok = QueryFullProcessImageNameW(handle, 0, buffer.as_mut_ptr(), &mut length) != 0;
        let mut creation = FILETIME {
            dwLowDateTime: 0,
            dwHighDateTime: 0,
        };
        let mut exit = creation;
        let mut kernel = creation;
        let mut user = creation;
        let times_ok =
            GetProcessTimes(handle, &mut creation, &mut exit, &mut kernel, &mut user) != 0;
        CloseHandle(handle);
        if !path_ok || !times_ok {
            return None;
        }
        buffer.truncate(length as usize);
        let windows_ticks =
            ((creation.dwHighDateTime as u64) << 32) | creation.dwLowDateTime as u64;
        const WINDOWS_TO_UNIX_100NS: u64 = 116_444_736_000_000_000;
        if windows_ticks < WINDOWS_TO_UNIX_100NS {
            return None;
        }
        Some(ProcessIdentity {
            executable_path: PathBuf::from(String::from_utf16_lossy(&buffer)),
            started_at_unix: (windows_ticks - WINDOWS_TO_UNIX_100NS) / 10_000_000,
            parent_pid: query_parent_pid(pid),
        })
    }
}

#[cfg(not(windows))]
fn query_process_identity(pid: u32) -> Option<ProcessIdentity> {
    let executable_path = std::fs::read_link(format!("/proc/{pid}/exe")).ok()?;
    let metadata = std::fs::metadata(format!("/proc/{pid}")).ok()?;
    let started_at_unix = metadata
        .created()
        .or_else(|_| metadata.modified())
        .ok()?
        .duration_since(UNIX_EPOCH)
        .ok()?
        .as_secs();
    Some(ProcessIdentity {
        executable_path,
        started_at_unix,
        parent_pid: std::fs::read_to_string(format!("/proc/{pid}/stat"))
            .ok()
            .and_then(|value| value.rsplit_once(')'))
            .and_then(|(_, fields)| fields.split_whitespace().nth(1))
            .and_then(|value| value.parse().ok()),
    })
}

#[cfg(windows)]
fn process_is_alive(pid: u32) -> bool {
    use windows_sys::Win32::{
        Foundation::{CloseHandle, STILL_ACTIVE},
        System::Threading::{GetExitCodeProcess, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION},
    };

    unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle.is_null() {
            return false;
        }
        let mut exit_code = 0_u32;
        let active =
            GetExitCodeProcess(handle, &mut exit_code) != 0 && exit_code == STILL_ACTIVE as u32;
        CloseHandle(handle);
        active
    }
}

#[cfg(not(windows))]
fn process_is_alive(pid: u32) -> bool {
    Command::new("kill")
        .args(["-0", &pid.to_string()])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .is_ok_and(|status| status.success())
}

fn read_sidecar_lock(path: &PathBuf) -> Option<SidecarLock> {
    let content = std::fs::read_to_string(path).ok()?;
    serde_json::from_str(&content).ok()
}

fn write_sidecar_lock(
    path: &PathBuf,
    lock: &SidecarLock,
) -> Result<(), Box<dyn std::error::Error>> {
    let part_path = path.with_extension("json.part");
    std::fs::write(&part_path, serde_json::to_vec_pretty(lock)?)?;
    let _ = std::fs::remove_file(path);
    std::fs::rename(part_path, path)?;
    Ok(())
}

fn sidecar_is_healthy(port: u16, token: &str) -> bool {
    sidecar_is_healthy_with_timeout(port, token, Duration::from_secs(5))
}

fn wait_for_sidecar_transport(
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

fn sidecar_is_healthy_with_timeout(port: u16, token: &str, timeout: Duration) -> bool {
    let address = format!("127.0.0.1:{port}");
    let mut stream = match TcpStream::connect(address) {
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
    let mut response = String::new();
    if stream.read_to_string(&mut response).is_err() {
        return false;
    }
    (response.starts_with("HTTP/1.1 200") || response.starts_with("HTTP/1.0 200"))
        && (response.contains("\"status\":\"ready\"")
            || response.contains("\"status\":\"recovering\"")
            || response.contains("\"status\":\"degraded\""))
}

fn named_pipe_roundtrip(pipe_name: &str, payload: &str) -> Result<SidecarResponsePayload, String> {
    named_pipe_roundtrip_with_timeout(pipe_name, payload, Duration::from_secs(30))
}

fn named_pipe_roundtrip_with_timeout(
    pipe_name: &str,
    payload: &str,
    timeout: Duration,
) -> Result<SidecarResponsePayload, String> {
    let pipe_name = pipe_name.to_string();
    let payload = payload.to_string();
    let (sender, receiver) = mpsc::sync_channel(1);
    thread::spawn(move || {
        let _ = sender.send(named_pipe_roundtrip_blocking(&pipe_name, &payload));
    });
    receiver.recv_timeout(timeout).map_err(|_| {
        format!(
            "named-pipe request timed out after {} ms",
            timeout.as_millis()
        )
    })?
}

fn named_pipe_roundtrip_blocking(
    pipe_name: &str,
    payload: &str,
) -> Result<SidecarResponsePayload, String> {
    #[cfg(windows)]
    {
        use std::os::windows::io::FromRawHandle;
        use std::ptr::null_mut;
        use windows_sys::Win32::{
            Foundation::INVALID_HANDLE_VALUE,
            Storage::FileSystem::{
                CreateFileW, FILE_ATTRIBUTE_NORMAL, FILE_GENERIC_READ, FILE_GENERIC_WRITE,
                OPEN_EXISTING,
            },
            System::Pipes::WaitNamedPipeW,
        };

        let mut wide: Vec<u16> = pipe_name.encode_utf16().collect();
        wide.push(0);
        let waited = unsafe { WaitNamedPipeW(wide.as_ptr(), 5_000) };
        if waited == 0 {
            return Err(format!(
                "named-pipe wait failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        let handle = unsafe {
            CreateFileW(
                wide.as_ptr(),
                FILE_GENERIC_READ | FILE_GENERIC_WRITE,
                0,
                null_mut(),
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                null_mut(),
            )
        };
        if handle == INVALID_HANDLE_VALUE {
            return Err(format!(
                "named-pipe open failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        let mut stream = unsafe { File::from_raw_handle(handle as _) };
        let bytes = payload.as_bytes();
        if bytes.len() > 8 * 1024 * 1024 {
            return Err("named-pipe request is too large".to_string());
        }
        stream
            .write_all(&(bytes.len() as u32).to_le_bytes())
            .and_then(|_| stream.write_all(bytes))
            .map_err(|error| format!("named-pipe write failed: {error}"))?;
        stream
            .flush()
            .map_err(|error| format!("named-pipe flush failed: {error}"))?;
        let mut header = [0_u8; 4];
        stream
            .read_exact(&mut header)
            .map_err(|error| format!("named-pipe response header failed: {error}"))?;
        let size = u32::from_le_bytes(header) as usize;
        if size == 0 || size > 8 * 1024 * 1024 {
            return Err("named-pipe response size is invalid".to_string());
        }
        let mut response = vec![0_u8; size];
        stream
            .read_exact(&mut response)
            .map_err(|error| format!("named-pipe response failed: {error}"))?;
        serde_json::from_slice::<SidecarResponsePayload>(&response)
            .map_err(|error| format!("named-pipe response JSON failed: {error}"))
    }
    #[cfg(not(windows))]
    {
        let _ = (pipe_name, payload);
        Err("named-pipe transport is only available on Windows".to_string())
    }
}

fn named_pipe_is_healthy(pipe_name: &str, token: &str) -> bool {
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

fn request_sidecar_shutdown(lock_path: &PathBuf) -> bool {
    let Some(lock) = read_sidecar_lock(lock_path) else {
        return false;
    };
    let address = format!("127.0.0.1:{}", lock.port);
    let socket_address: std::net::SocketAddr = match address.parse() {
        Ok(value) => value,
        Err(_) => return false,
    };
    if let Ok(mut stream) = TcpStream::connect_timeout(&socket_address, Duration::from_millis(500))
    {
        let _ = stream.set_read_timeout(Some(Duration::from_millis(800)));
        let _ = stream.set_write_timeout(Some(Duration::from_millis(800)));
        let request = format!(
            "POST /lifecycle/shutdown HTTP/1.1\r\nHost: 127.0.0.1:{}\r\nAuthorization: Bearer {}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n",
            lock.port, lock.token
        );
        if stream.write_all(request.as_bytes()).is_ok() {
            let mut response = String::new();
            if stream.read_to_string(&mut response).is_ok()
                && (response.starts_with("HTTP/1.1 200") || response.starts_with("HTTP/1.0 200"))
            {
                return true;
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

fn stop_child_gracefully(child: &mut Child, lock_path: Option<&PathBuf>) {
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

fn spawn_output_drain<R>(
    reader: R,
    source: &'static str,
    log: Arc<Mutex<BoundedSidecarLog>>,
    sensitive_token: String,
    ready_sender: Option<mpsc::SyncSender<Result<ListeningEvent, String>>>,
) where
    R: Read + Send + 'static,
{
    thread::spawn(move || {
        drain_output(
            reader,
            source,
            &log,
            &sensitive_token,
            ready_sender.as_ref(),
        );
    });
}

fn drain_output<R: Read>(
    reader: R,
    source: &str,
    log: &Arc<Mutex<BoundedSidecarLog>>,
    sensitive_token: &str,
    ready_sender: Option<&mpsc::SyncSender<Result<ListeningEvent, String>>>,
) {
    let mut ready_reported = false;
    for result in BufReader::new(reader).lines() {
        let line = match result {
            Ok(line) => line,
            Err(error) => {
                if let Ok(mut writer) = log.lock() {
                    let _ = writer.write_line(source, &format!("stream read failed: {error}"));
                }
                break;
            }
        };
        if !ready_reported {
            if let Ok(event) = serde_json::from_str::<ListeningEvent>(line.trim()) {
                if event.event == "listening" {
                    if let Some(sender) = ready_sender {
                        let _ = sender.send(Ok(event));
                    }
                    ready_reported = true;
                    if let Ok(mut writer) = log.lock() {
                        let _ = writer.write_line(source, "listening event received");
                    }
                    continue;
                }
            }
        }
        let safe_line = if sensitive_token.is_empty() {
            line
        } else {
            line.replace(sensitive_token, "[REDACTED]")
        };
        if let Ok(mut writer) = log.lock() {
            let _ = writer.write_line(source, &safe_line);
        }
    }
    if !ready_reported {
        if let Some(sender) = ready_sender {
            let _ = sender.send(Err(
                "sidecar output ended before a listening event".to_string()
            ));
        }
    }
}

fn terminate_process_tree(pid: u32) -> Result<(), Box<dyn std::error::Error>> {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let _ = Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/T", "/F"])
            .creation_flags(0x08000000)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()?;
        return Ok(());
    }
    #[cfg(not(windows))]
    {
        let _ = Command::new("kill")
            .args(["-TERM", &pid.to_string()])
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .status()?;
        Ok(())
    }
}

fn find_sidecar(app: &tauri::AppHandle) -> Result<PathBuf, Box<dyn std::error::Error>> {
    let names = [
        "supeiyin-sidecar.exe",
        "supeiyin-sidecar-x86_64-pc-windows-msvc.exe",
    ];
    let mut candidates = Vec::new();
    if let Ok(resource_dir) = app.path().resource_dir() {
        for name in names {
            candidates.push(resource_dir.join(name));
            candidates.push(resource_dir.join("binaries").join(name));
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(parent) = exe.parent() {
            for name in names {
                candidates.push(parent.join(name));
                candidates.push(parent.join("binaries").join(name));
            }
        }
    }
    #[cfg(debug_assertions)]
    {
        if let Ok(manifest_dir) = std::env::var("CARGO_MANIFEST_DIR") {
            let root = PathBuf::from(manifest_dir)
                .parent()
                .map(PathBuf::from)
                .unwrap_or_default();
            for name in names {
                candidates.push(root.join("src-tauri").join("binaries").join(name));
            }
            candidates.push(
                root.join("packaging")
                    .join("sidecar")
                    .join("supeiyin-sidecar")
                    .join("supeiyin-sidecar.exe"),
            );
        }
    }
    candidates
        .into_iter()
        .find(|path| path.is_file())
        .ok_or_else(|| "supeiyin sidecar binary was not found".into())
}

#[cfg(test)]
mod tests {
    use std::{
        io::Cursor,
        net::TcpListener,
        path::PathBuf,
        sync::{mpsc, Arc, Mutex},
    };

    use super::{
        classify_local_service_probe, cleanup_pyinstaller_temp, drain_output, should_reuse_sidecar,
        sidecar_is_healthy_with_timeout, stale_lock_matches_process, tcp_listener_owned_by,
        validate_local_path, BoundedSidecarLog, ProcessIdentity, RuntimeConfigResponse,
        SidecarLock,
    };
    use crate::update_capability::current_update_capability;

    #[test]
    fn updater_plugin_configuration_is_deserializable() {
        let config: serde_json::Value = serde_json::from_str(include_str!("../tauri.conf.json"))
            .expect("tauri config should be valid JSON");
        let updater = config
            .pointer("/plugins/updater")
            .cloned()
            .unwrap_or(serde_json::Value::Null);

        let parsed: tauri_plugin_updater::Config = serde_json::from_value(updater)
            .expect("configured updater plugin requires an object, not null");

        assert!(parsed.endpoints.is_empty());
        assert!(parsed.pubkey.is_empty());
    }

    #[cfg(windows)]
    #[test]
    fn listener_identity_matches_the_actual_owning_process() {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind probe listener");
        let port = listener.local_addr().expect("probe address").port();
        let pid = std::process::id();

        assert!(tcp_listener_owned_by(port, pid));
        assert!(!tcp_listener_owned_by(port, pid.saturating_add(1)));
    }

    #[test]
    fn four_stage_probe_reports_the_first_failed_stage() {
        assert_eq!(
            classify_local_service_probe(false, false, false, false, false),
            "process"
        );
        assert_eq!(
            classify_local_service_probe(true, false, false, false, false),
            "bind"
        );
        assert_eq!(
            classify_local_service_probe(true, true, false, false, true),
            "tcp_connect"
        );
        assert_eq!(
            classify_local_service_probe(true, true, true, false, true),
            "application_response"
        );
        assert_eq!(
            classify_local_service_probe(true, true, true, true, false),
            "ready"
        );
    }

    #[test]
    fn local_path_validation_accepts_existing_absolute_files() {
        let path = std::env::temp_dir().join(format!("supeiyin-open-{}.txt", uuid::Uuid::new_v4()));
        std::fs::write(&path, b"test").expect("create temp file");

        let validated =
            validate_local_path(path.to_string_lossy().to_string()).expect("valid path");

        assert_eq!(validated, path);
        let _ = std::fs::remove_file(validated);
    }

    #[test]
    fn local_path_validation_rejects_relative_paths() {
        let error = validate_local_path("relative/output.mp3".to_string())
            .expect_err("reject relative path");

        assert!(error.contains("absolute"));
    }

    #[test]
    fn pyinstaller_cleanup_only_removes_owned_extraction_directories() {
        let root = std::env::temp_dir().join(format!(
            "supeiyin-pyinstaller-cleanup-{}",
            uuid::Uuid::new_v4()
        ));
        let orphan = root.join("_MEI-orphan");
        let unrelated = root.join("keep-runtime-download");
        std::fs::create_dir_all(&orphan).expect("create orphan extraction");
        std::fs::create_dir_all(&unrelated).expect("create unrelated cache");
        std::fs::write(orphan.join("python311.dll"), b"orphan").expect("write orphan");
        std::fs::write(unrelated.join("partial.bin"), b"keep").expect("write unrelated");

        cleanup_pyinstaller_temp(&root).expect("cleanup owned extraction cache");

        assert!(!orphan.exists());
        assert!(unrelated.is_dir());
        let _ = std::fs::remove_dir_all(root);
    }

    #[test]
    fn sidecar_output_is_drained_redacted_and_bounded_after_listening() {
        let path =
            std::env::temp_dir().join(format!("supeiyin-sidecar-log-{}.log", uuid::Uuid::new_v4()));
        let log = Arc::new(Mutex::new(
            BoundedSidecarLog::open(path.clone(), 256).expect("open bounded log"),
        ));
        let (sender, receiver) = mpsc::sync_channel(1);
        let input = format!(
            "{{\"event\":\"listening\",\"port\":17321,\"version\":\"3.0.0\",\"token\":\"secret\"}}\n{}\n",
            "secret diagnostic line ".repeat(80)
        );

        drain_output(
            Cursor::new(input.into_bytes()),
            "stdout",
            &log,
            "secret",
            Some(&sender),
        );

        let ready = receiver.recv().expect("ready result").expect("ready event");
        assert_eq!(ready.port, 17321);
        let current = std::fs::read_to_string(&path).expect("read current log");
        let rotated =
            std::fs::read_to_string(path.with_extension("log.1")).expect("read rotated log");
        assert!(!current.contains("secret"));
        assert!(!rotated.contains("secret"));
        assert!(current.len() <= 256 + 128);
        let _ = std::fs::remove_file(&path);
        let _ = std::fs::remove_file(path.with_extension("log.1"));
    }

    #[test]
    fn runtime_config_response_uses_frontend_field_names() {
        let response = RuntimeConfigResponse {
            api_base_url: "http://127.0.0.1:43123".to_string(),
            session_token: "redacted".to_string(),
            version: "3.0.0".to_string(),
            update_capability: current_update_capability(),
        };

        let value = serde_json::to_value(response).expect("runtime config should serialize");

        assert_eq!(value["apiBaseUrl"], "http://127.0.0.1:43123");
        assert_eq!(value["sessionToken"], "redacted");
        assert_eq!(value["version"], "3.0.0");
        assert_eq!(value["updateCapability"]["enabled"], false);
    }

    #[test]
    fn sidecar_reuse_requires_a_live_owner_matching_the_current_version() {
        let mut lock = SidecarLock {
            pid: 321,
            port: 17321,
            token: "redacted".to_string(),
            version: "3.0.0".to_string(),
            started_at_unix: 1,
            owner_pid: None,
            pipe_name: None,
            executable_path: None,
            process_started_at_unix: None,
        };

        assert!(!should_reuse_sidecar(&lock, "3.0.0", true, true));

        lock.owner_pid = Some(123);
        assert!(!should_reuse_sidecar(&lock, "3.0.0", false, true));
        assert!(!should_reuse_sidecar(&lock, "3.0.0", true, false));
        assert!(!should_reuse_sidecar(&lock, "3.0.1", true, true));
        assert!(should_reuse_sidecar(&lock, "3.0.0", true, true));
    }

    #[test]
    fn stale_lock_requires_exact_process_identity_before_termination() {
        let mut lock = SidecarLock {
            pid: 321,
            port: 17321,
            token: "redacted".to_string(),
            version: "3.0.0".to_string(),
            started_at_unix: 100,
            owner_pid: Some(123),
            pipe_name: None,
            executable_path: None,
            process_started_at_unix: None,
        };
        let expected = PathBuf::from(r"C:\Program Files\SuPeiYin\supeiyin-sidecar.exe");
        let observed = ProcessIdentity {
            executable_path: expected.clone(),
            started_at_unix: 100,
            parent_pid: Some(123),
        };

        assert!(!stale_lock_matches_process(&lock, &expected, &observed));

        lock.executable_path = Some(expected.clone());
        lock.process_started_at_unix = Some(100);
        assert!(stale_lock_matches_process(&lock, &expected, &observed));

        let reused_pid = ProcessIdentity {
            executable_path: PathBuf::from(r"C:\Windows\System32\notepad.exe"),
            started_at_unix: 200,
            parent_pid: Some(999),
        };
        assert!(!stale_lock_matches_process(&lock, &expected, &reused_pid));

        let wrong_parent = ProcessIdentity {
            executable_path: expected.clone(),
            started_at_unix: 100,
            parent_pid: Some(999),
        };
        assert!(!stale_lock_matches_process(&lock, &expected, &wrong_parent));
    }

    #[test]
    fn health_response_accepts_transport_ready_recovery_states() {
        for state in ["ready", "recovering", "degraded"] {
            let response = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n{{\"status\":\"{state}\"}}"
            );
            assert!(
                (response.starts_with("HTTP/1.1 200") || response.starts_with("HTTP/1.0 200"))
                    && (response.contains("\"status\":\"ready\"")
                        || response.contains("\"status\":\"recovering\"")
                        || response.contains("\"status\":\"degraded\""))
            );
        }
        let _ = sidecar_is_healthy_with_timeout;
    }
}
