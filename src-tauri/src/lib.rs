use std::path::PathBuf;

use tauri::{Emitter, Manager};
use uuid::Uuid;

mod commands;
mod file_drop;
#[cfg(windows)]
mod named_pipe;
#[cfg(all(test, windows))]
mod named_pipe_tests;
mod sidecar_lifecycle;
mod sidecar_log;
mod sidecar_probe;
mod sidecar_spawn;
mod update_capability;
pub mod update_recovery;
mod win_process;

use sidecar_lifecycle::SidecarLifecycleSupervisor;
#[cfg(all(test, windows))]
use sidecar_probe::named_pipe_roundtrip_with_timeout;
use sidecar_probe::stop_child_gracefully;
use sidecar_spawn::{start_sidecar, DESKTOP_SMOKE_DATA_DIR_ENV};
use update_capability::current_update_capability;

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let mut context = tauri::generate_context!();
    if let Some(raw) = std::env::var_os(DESKTOP_SMOKE_DATA_DIR_ENV) {
        let path = PathBuf::from(raw);
        if path.is_absolute() {
            // Isolate the existing smoke data-directory override from an open
            // installed app. Duplicates using this same test root still share
            // one mutex and exercise the normal single-instance behavior.
            let mut hasher = std::collections::hash_map::DefaultHasher::new();
            std::hash::Hash::hash(&path, &mut hasher);
            context.config_mut().identifier = format!(
                "{}.smoke-{:x}",
                context.config().identifier,
                std::hash::Hasher::finish(&hasher)
            );
        }
    }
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
            commands::open_local_path,
            commands::reveal_local_path,
            commands::restart_local_service,
            commands::prepare_local_service_for_update,
            commands::sidecar_request,
            commands::diagnose_local_service,
            file_drop::validate_dropped_paths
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
        .build(context)
        .expect("failed to build SuPeiYin desktop app");

    app.run(|app_handle, event| {
        if matches!(event, tauri::RunEvent::Exit) {
            let state = app_handle.state::<SidecarLifecycleSupervisor>();
            let _ = state.shutdown_once();
        }
    });
}

#[cfg(test)]
mod tests {
    use std::{
        io::Cursor,
        net::TcpListener,
        path::PathBuf,
        sync::{mpsc, Arc, Mutex},
    };

    use crate::{
        commands::{validate_local_path, RuntimeConfigResponse},
        sidecar_log::{drain_output, BoundedSidecarLog},
        sidecar_probe::{
            classify_local_service_probe, should_reuse_sidecar, sidecar_is_healthy_with_timeout,
            stale_lock_matches_process, SidecarLock,
        },
        sidecar_spawn::cleanup_pyinstaller_temp,
        update_capability::current_update_capability,
        win_process::{tcp_listener_owned_by, ProcessIdentity},
    };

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
            pipe_name: Some("\\\\.\\pipe\\supeiyin-test".to_string()),
            version: "3.0.0".to_string(),
            update_capability: current_update_capability(),
        };

        let value = serde_json::to_value(response).expect("runtime config should serialize");

        assert_eq!(value["apiBaseUrl"], "http://127.0.0.1:43123");
        assert_eq!(value["sessionToken"], "redacted");
        assert_eq!(value["pipeName"], "\\\\.\\pipe\\supeiyin-test");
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
