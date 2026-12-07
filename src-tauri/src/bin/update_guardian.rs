#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::Serialize;
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{self, Command};
use std::thread;
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use supeiyin_lib::update_recovery::{recover_if_pending, RecoveryOutcome};

#[derive(Debug)]
struct Arguments {
    sentinel: PathBuf,
    backup: PathBuf,
    install: PathBuf,
    relaunch: PathBuf,
    installer_pid: Option<u32>,
    recover_now: bool,
}

#[derive(Serialize)]
struct RecoveryReport {
    schema_version: u8,
    recorded_at_unix: u64,
    outcome: String,
    error: Option<String>,
}

fn value_after(args: &[String], name: &str) -> Result<PathBuf, String> {
    let index = args
        .iter()
        .position(|value| value == name)
        .ok_or_else(|| format!("missing required argument {name}"))?;
    args.get(index + 1)
        .map(PathBuf::from)
        .ok_or_else(|| format!("missing value for {name}"))
}

fn parse_arguments() -> Result<Arguments, String> {
    let args: Vec<String> = env::args().skip(1).collect();
    let installer_pid =
        if let Some(index) = args.iter().position(|value| value == "--installer-pid") {
            Some(
                args.get(index + 1)
                    .ok_or_else(|| "missing value for --installer-pid".to_string())?
                    .parse::<u32>()
                    .map_err(|_| "--installer-pid must be an unsigned integer".to_string())?,
            )
        } else {
            None
        };
    Ok(Arguments {
        sentinel: value_after(&args, "--sentinel")?,
        backup: value_after(&args, "--backup")?,
        install: value_after(&args, "--install")?,
        relaunch: value_after(&args, "--relaunch")?,
        installer_pid,
        recover_now: args.iter().any(|value| value == "--recover-now"),
    })
}

fn validate_transaction_paths(arguments: &Arguments) -> Result<PathBuf, String> {
    for (label, path) in [
        ("sentinel", &arguments.sentinel),
        ("backup", &arguments.backup),
        ("install", &arguments.install),
        ("relaunch", &arguments.relaunch),
    ] {
        if !path.is_absolute() {
            return Err(format!("{label} path must be absolute"));
        }
    }
    let root = arguments
        .sentinel
        .parent()
        .ok_or_else(|| "sentinel path has no parent".to_string())?;
    if root.file_name().and_then(|name| name.to_str()) != Some("update-rollback") {
        return Err("sentinel must be inside the update-rollback directory".to_string());
    }
    if arguments
        .sentinel
        .file_name()
        .and_then(|name| name.to_str())
        != Some("pending.marker")
        || arguments.backup != root.join("previous-install")
    {
        return Err("transaction paths do not match the managed rollback layout".to_string());
    }
    if arguments.relaunch != arguments.install.join("supeiyin.exe") {
        return Err("relaunch path must be the managed SuPeiYin executable".to_string());
    }
    Ok(root.to_path_buf())
}

#[cfg(windows)]
fn wait_for_installer(pid: u32) -> Result<(), String> {
    use windows_sys::Win32::Foundation::{
        CloseHandle, GetLastError, ERROR_INVALID_PARAMETER, WAIT_FAILED,
    };
    use windows_sys::Win32::System::Threading::{
        OpenProcess, WaitForSingleObject, INFINITE, PROCESS_SYNCHRONIZE,
    };
    unsafe {
        let handle = OpenProcess(PROCESS_SYNCHRONIZE, 0, pid);
        if handle.is_null() {
            let err = GetLastError();
            if err == ERROR_INVALID_PARAMETER {
                // Installer already exited before guardian attached; proceed to recovery check.
                return Ok(());
            }
            return Err(format!(
                "could not open installer process {pid} for synchronization: win32={err}"
            ));
        }
        let wait_result = WaitForSingleObject(handle, INFINITE);
        let wait_error = if wait_result == WAIT_FAILED {
            Some(GetLastError())
        } else {
            None
        };
        CloseHandle(handle);
        if let Some(error) = wait_error {
            return Err(format!(
                "could not wait for installer process {pid}: win32={error}"
            ));
        }
        Ok(())
    }
}

#[cfg(not(windows))]
fn wait_for_installer(_pid: u32) -> Result<(), String> {
    Ok(())
}

fn hidden_command(program: &str) -> Command {
    let mut cmd = Command::new(program);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }
    cmd
}

fn import_registry_backup(path: &Path) {
    if path.is_file() {
        let _ = hidden_command("reg.exe").arg("import").arg(path).status();
    }
}

fn clear_run_once_recovery_entry() {
    #[cfg(windows)]
    {
        let _ = hidden_command("reg.exe")
            .args([
                "delete",
                r"HKCU\Software\Microsoft\Windows\CurrentVersion\RunOnce",
                "/v",
                "SuPeiYinUpdateRecovery",
                "/f",
            ])
            .status();
    }
}

fn write_report(root: &Path, outcome: &str, error: Option<String>) {
    let report = RecoveryReport {
        schema_version: 1,
        recorded_at_unix: SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_secs(),
        outcome: outcome.to_string(),
        error,
    };
    let path = root.join("guardian-result.json");
    let temporary = root.join("guardian-result.json.part");
    if let Ok(payload) = serde_json::to_vec_pretty(&report) {
        if fs::write(&temporary, payload).is_ok() {
            let _ = fs::rename(temporary, path);
        }
    }
}

fn cleanup_committed(root: &Path, backup: &Path) {
    let _ = fs::remove_dir_all(backup);
    let _ = fs::remove_file(root.join("old-uninstall.reg"));
    let _ = fs::remove_file(root.join("old-product.reg"));
}

fn run() -> Result<(), String> {
    let arguments = parse_arguments()?;
    let root = validate_transaction_paths(&arguments)?;
    if !arguments.recover_now {
        let pid = arguments.installer_pid.ok_or_else(|| {
            "--installer-pid is required unless --recover-now is used".to_string()
        })?;
        wait_for_installer(pid)?;
        thread::sleep(Duration::from_millis(1200));
    }
    match recover_if_pending(&arguments.sentinel, &arguments.backup, &arguments.install) {
        Ok(RecoveryOutcome::Committed) => {
            clear_run_once_recovery_entry();
            cleanup_committed(&root, &arguments.backup);
            write_report(&root, "committed", None);
            Ok(())
        }
        Ok(RecoveryOutcome::Restored) => {
            import_registry_backup(&root.join("old-uninstall.reg"));
            import_registry_backup(&root.join("old-product.reg"));
            clear_run_once_recovery_entry();
            cleanup_committed(&root, &arguments.backup);
            write_report(&root, "restored", None);
            if arguments.relaunch.is_file() {
                Command::new(&arguments.relaunch).spawn().map_err(|error| {
                    format!("old application was restored but could not relaunch: {error}")
                })?;
            }
            Ok(())
        }
        Err(error) => {
            write_report(&root, "recovery_failed", Some(error.to_string()));
            Err(format!("update recovery failed: {error}"))
        }
    }
}

fn main() {
    if let Err(error) = run() {
        eprintln!("SUPEIYIN_UPDATE_RECOVERY_FAILED: {error}");
        process::exit(1);
    }
}
