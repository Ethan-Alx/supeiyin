//! Length-prefixed local IPC with one deadline and owned, cancellable Windows I/O.

use std::{
    io,
    os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle},
    ptr::{null, null_mut},
    time::{Duration, Instant},
};

use windows_sys::Win32::{
    Foundation::{
        ERROR_IO_PENDING, ERROR_PIPE_BUSY, ERROR_SEM_TIMEOUT, INVALID_HANDLE_VALUE, WAIT_OBJECT_0,
        WAIT_TIMEOUT,
    },
    Storage::FileSystem::{
        CreateFileW, ReadFile, WriteFile, FILE_FLAG_OVERLAPPED, FILE_GENERIC_READ,
        FILE_GENERIC_WRITE, OPEN_EXISTING,
    },
    System::{
        Pipes::WaitNamedPipeW,
        Threading::{CreateEventW, WaitForSingleObject},
        IO::{CancelIoEx, GetOverlappedResult, OVERLAPPED},
    },
};

const MAX_FRAME_BYTES: usize = 8 * 1024 * 1024;
const TIMED_OUT: &str = "named-pipe request timed out";

fn remaining_ms(deadline: Instant) -> Result<u32, String> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        return Err(TIMED_OUT.to_string());
    }
    // Round up; Windows interprets some zero waits as a different default timeout.
    Ok(remaining
        .as_millis()
        .saturating_add(1)
        .min(u32::MAX as u128 - 1) as u32)
}

fn connect(name: &str, deadline: Instant) -> Result<OwnedHandle, String> {
    let wide: Vec<u16> = name.encode_utf16().chain(Some(0)).collect();
    let connect_deadline = deadline.min(Instant::now() + Duration::from_secs(5));
    loop {
        let wait_ms = remaining_ms(connect_deadline)?;
        if unsafe { WaitNamedPipeW(wide.as_ptr(), wait_ms) } == 0 {
            let error = io::Error::last_os_error();
            return Err(if error.raw_os_error() == Some(ERROR_SEM_TIMEOUT as i32) {
                "named-pipe connection timed out".to_string()
            } else {
                format!("named-pipe wait failed: {error}")
            });
        }
        remaining_ms(deadline)?;
        let handle = unsafe {
            CreateFileW(
                wide.as_ptr(),
                FILE_GENERIC_READ | FILE_GENERIC_WRITE,
                0,
                null(),
                OPEN_EXISTING,
                FILE_FLAG_OVERLAPPED,
                null_mut(),
            )
        };
        if handle != INVALID_HANDLE_VALUE {
            // This request is the only owner and no other operation shares the handle.
            return Ok(unsafe { OwnedHandle::from_raw_handle(handle as _) });
        }
        let error = io::Error::last_os_error();
        if error.raw_os_error() != Some(ERROR_PIPE_BUSY as i32) {
            return Err(format!("named-pipe open failed: {error}"));
        }
        // Another client can claim the available instance between wait and open.
    }
}

enum Buffer<'a> {
    Read(&'a mut [u8]),
    Write(&'a [u8]),
}

fn transfer(pipe: &OwnedHandle, mut buffer: Buffer<'_>, deadline: Instant) -> Result<(), String> {
    let length = match &buffer {
        Buffer::Read(data) => data.len(),
        Buffer::Write(data) => data.len(),
    };
    let handle = pipe.as_raw_handle() as _;
    let mut offset = 0;
    while offset < length {
        remaining_ms(deadline)?;
        let event = unsafe { CreateEventW(null(), 1, 0, null()) };
        if event.is_null() {
            return Err(format!(
                "named-pipe event creation failed: {}",
                io::Error::last_os_error()
            ));
        }
        let event = unsafe { OwnedHandle::from_raw_handle(event as _) };
        let mut overlapped: OVERLAPPED = unsafe { std::mem::zeroed() };
        overlapped.hEvent = event.as_raw_handle() as _;
        let started = unsafe {
            match &mut buffer {
                Buffer::Read(data) => ReadFile(
                    handle,
                    data.as_mut_ptr().add(offset),
                    (length - offset) as u32,
                    null_mut(),
                    &mut overlapped,
                ),
                Buffer::Write(data) => WriteFile(
                    handle,
                    data.as_ptr().add(offset),
                    (length - offset) as u32,
                    null_mut(),
                    &mut overlapped,
                ),
            }
        };
        if started == 0 {
            let error = io::Error::last_os_error();
            if error.raw_os_error() != Some(ERROR_IO_PENDING as i32) {
                return Err(format!("named-pipe I/O failed: {error}"));
            }
            let waited = match remaining_ms(deadline) {
                Ok(timeout) => unsafe { WaitForSingleObject(event.as_raw_handle() as _, timeout) },
                Err(_) => WAIT_TIMEOUT,
            };
            if waited != WAIT_OBJECT_0 {
                let reason = if waited == WAIT_TIMEOUT {
                    TIMED_OUT.to_string()
                } else {
                    format!("named-pipe wait failed: {}", io::Error::last_os_error())
                };
                // CancelIoEx only requests cancellation. Drain completion before
                // releasing the OVERLAPPED structure, buffer or either handle.
                let mut completed = 0;
                unsafe {
                    CancelIoEx(handle, &overlapped);
                    GetOverlappedResult(handle, &overlapped, &mut completed, 1);
                }
                return Err(reason);
            }
        }
        let mut transferred = 0;
        if unsafe { GetOverlappedResult(handle, &overlapped, &mut transferred, 0) } == 0 {
            return Err(format!(
                "named-pipe I/O failed: {}",
                io::Error::last_os_error()
            ));
        }
        if transferred == 0 {
            return Err("named-pipe response ended before its frame completed".to_string());
        }
        offset += transferred as usize;
    }
    Ok(())
}

pub(super) fn roundtrip(name: &str, payload: &str, timeout: Duration) -> Result<Vec<u8>, String> {
    let bytes = payload.as_bytes();
    if bytes.len() > MAX_FRAME_BYTES {
        return Err("named-pipe request is too large".to_string());
    }
    let deadline = Instant::now()
        .checked_add(timeout)
        .ok_or("invalid named-pipe timeout")?;
    let pipe = connect(name, deadline)?;
    transfer(
        &pipe,
        Buffer::Write(&(bytes.len() as u32).to_le_bytes()),
        deadline,
    )?;
    transfer(&pipe, Buffer::Write(bytes), deadline)?;
    let mut header = [0; 4];
    transfer(&pipe, Buffer::Read(&mut header), deadline)?;
    let size = u32::from_le_bytes(header) as usize;
    if size == 0 || size > MAX_FRAME_BYTES {
        return Err("named-pipe response size is invalid".to_string());
    }
    let mut response = vec![0; size];
    transfer(&pipe, Buffer::Read(&mut response), deadline)?;
    Ok(response)
}
