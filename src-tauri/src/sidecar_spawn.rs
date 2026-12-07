use std::{
    path::PathBuf,
    process::{Command, Stdio},
    sync::{mpsc, Arc, Mutex},
    thread,
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use tauri::Manager;

use crate::{
    sidecar_lifecycle::SidecarLifecycleSupervisor,
    sidecar_log::{
        spawn_output_drain, BoundedSidecarLog, ListeningEvent, SIDECAR_LOG_MAX_BYTES,
    },
    sidecar_probe::{
        named_pipe_is_healthy, read_sidecar_lock, request_sidecar_shutdown, retire_stale_lock,
        should_reuse_sidecar, sidecar_is_healthy, wait_for_sidecar_transport, write_sidecar_lock,
        SidecarLock,
    },
    win_process::{process_is_alive, query_process_identity, terminate_process_tree},
};

pub(crate) const SIDECAR_READY_TIMEOUT: Duration = Duration::from_secs(30);
pub(crate) const DESKTOP_SMOKE_DATA_DIR_ENV: &str = "SUPEIYIN_DESKTOP_SMOKE_DATA_DIR";

pub(crate) fn sidecar_data_dir(
    app: &tauri::AppHandle,
) -> Result<PathBuf, Box<dyn std::error::Error>> {
    if let Some(raw) = std::env::var_os(DESKTOP_SMOKE_DATA_DIR_ENV) {
        let path = PathBuf::from(raw);
        if !path.is_absolute() {
            return Err(format!("{DESKTOP_SMOKE_DATA_DIR_ENV} must be an absolute path").into());
        }
        return Ok(path);
    }
    Ok(app.path().app_local_data_dir()?.join("sidecar"))
}

pub(crate) fn cleanup_pyinstaller_temp(root: &PathBuf) -> std::io::Result<()> {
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

pub(crate) fn find_sidecar(app: &tauri::AppHandle) -> Result<PathBuf, Box<dyn std::error::Error>> {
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

pub(crate) fn start_sidecar(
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
            app.state::<SidecarLifecycleSupervisor>()
                .attach_existing(lock_path.clone())?;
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
    let cleanup_child = |child: &mut std::process::Child| {
        let pid = child.id();
        let _ = terminate_process_tree(pid);
        let _ = child.wait();
    };
    let stdout = match child.stdout.take() {
        Some(stream) => stream,
        None => {
            cleanup_child(&mut child);
            return Err("sidecar stdout was not captured".into());
        }
    };
    let stderr = match child.stderr.take() {
        Some(stream) => stream,
        None => {
            cleanup_child(&mut child);
            return Err("sidecar stderr was not captured".into());
        }
    };
    let shared_log = match BoundedSidecarLog::open(
        data_dir.join("logs").join("sidecar-stdio.log"),
        SIDECAR_LOG_MAX_BYTES,
    ) {
        Ok(log) => Arc::new(Mutex::new(log)),
        Err(error) => {
            cleanup_child(&mut child);
            return Err(error.into());
        }
    };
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
            cleanup_child(&mut child);
            return Err(message.into());
        }
        Err(mpsc::RecvTimeoutError::Timeout) => {
            cleanup_child(&mut child);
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
        cleanup_child(&mut child);
        return Err("sidecar announced listening before authenticated HTTP readiness".into());
    }
    let process_identity = match query_process_identity(child.id()) {
        Some(identity) => identity,
        None => {
            cleanup_child(&mut child);
            return Err("could not verify the spawned sidecar process identity".into());
        }
    };
    if let Err(error) = write_sidecar_lock(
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
    ) {
        cleanup_child(&mut child);
        return Err(error);
    }

    let state = app.state::<SidecarLifecycleSupervisor>();
    if let Err(error) = state.attach(child, lock_path) {
        return Err(error.into());
    }
    Ok(ready)
}
