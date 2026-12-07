use std::path::{Path, PathBuf};
#[cfg(not(windows))]
use std::{
    process::{Command, Stdio},
    time::UNIX_EPOCH,
};

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct ProcessIdentity {
    pub(crate) executable_path: PathBuf,
    pub(crate) started_at_unix: u64,
    pub(crate) parent_pid: Option<u32>,
}

pub(crate) fn normalized_windows_path(path: &Path) -> String {
    path.to_string_lossy().replace('/', "\\").to_lowercase()
}

#[cfg(windows)]
pub(crate) fn tcp_listener_owned_by(port: u16, pid: u32) -> bool {
    use std::{mem::size_of, ptr};
    use windows_sys::Win32::{
        NetworkManagement::IpHelper::{
            GetExtendedTcpTable, MIB_TCPROW_OWNER_PID, TCP_TABLE_OWNER_PID_LISTENER,
        },
        Networking::WinSock::AF_INET,
    };

    let mut size = 0u32;
    let mut buffer: Vec<u8> = Vec::new();
    let mut status = 1u32;
    for _ in 0..4 {
        // SAFETY: passing null buffer when size == 0 queries required size;
        // subsequent passes supply `buffer` with at least `size` writable bytes.
        status = unsafe {
            GetExtendedTcpTable(
                if buffer.is_empty() {
                    ptr::null_mut()
                } else {
                    buffer.as_mut_ptr().cast()
                },
                &mut size,
                0,
                AF_INET as u32,
                TCP_TABLE_OWNER_PID_LISTENER,
                0,
            )
        };
        if status == 0 && !buffer.is_empty() {
            break;
        }
        if size < size_of::<u32>() as u32 {
            return false;
        }
        buffer.resize(size as usize + 512, 0);
        size = buffer.len() as u32;
    }
    if status != 0 || size < size_of::<u32>() as u32 || buffer.is_empty() {
        return false;
    }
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
        if local_port == port
            && (row.dwOwningPid == pid || query_parent_pid(row.dwOwningPid) == Some(pid))
        {
            return true;
        }
    }
    false
}

#[cfg(not(windows))]
pub(crate) fn tcp_listener_owned_by(_port: u16, _pid: u32) -> bool {
    false
}

#[cfg(windows)]
pub(crate) fn query_parent_pid(pid: u32) -> Option<u32> {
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

#[cfg(windows)]
pub(crate) fn query_process_identity(pid: u32) -> Option<ProcessIdentity> {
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
pub(crate) fn query_process_identity(pid: u32) -> Option<ProcessIdentity> {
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
pub(crate) fn process_is_alive(pid: u32) -> bool {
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
pub(crate) fn process_is_alive(pid: u32) -> bool {
    Command::new("kill")
        .args(["-0", &pid.to_string()])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .is_ok_and(|status| status.success())
}

pub(crate) fn terminate_process_tree(pid: u32) -> Result<(), Box<dyn std::error::Error>> {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        use std::process::{Command, Stdio};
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
