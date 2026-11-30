use std::{
    fs::File,
    io::{Read, Write},
    os::windows::io::{AsRawHandle, FromRawHandle},
    ptr::{null, null_mut},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

use windows_sys::Win32::{
    Foundation::{
        ERROR_BROKEN_PIPE, ERROR_PIPE_CONNECTED, ERROR_PIPE_NOT_CONNECTED, INVALID_HANDLE_VALUE,
    },
    Storage::FileSystem::PIPE_ACCESS_DUPLEX,
    System::{
        Pipes::{ConnectNamedPipe, CreateNamedPipeW, PeekNamedPipe, PIPE_TYPE_BYTE, PIPE_WAIT},
        Threading::{GetCurrentProcess, GetProcessHandleCount},
    },
};

fn handle_count() -> u32 {
    let mut count = 0;
    assert_ne!(
        unsafe { GetProcessHandleCount(GetCurrentProcess(), &mut count) },
        0
    );
    count
}

fn new_pipe() -> (String, File) {
    let name = format!(r"\\.\pipe\supeiyin-transport-test-{}", uuid::Uuid::new_v4());
    let wide: Vec<u16> = name.encode_utf16().chain(Some(0)).collect();
    let handle = unsafe {
        CreateNamedPipeW(
            wide.as_ptr(),
            PIPE_ACCESS_DUPLEX,
            PIPE_TYPE_BYTE | PIPE_WAIT,
            1,
            4096,
            4096,
            1000,
            null(),
        )
    };
    assert_ne!(handle, INVALID_HANDLE_VALUE);
    (name, unsafe { File::from_raw_handle(handle as _) })
}

fn accept(server: &File) {
    let connected = unsafe { ConnectNamedPipe(server.as_raw_handle() as _, null_mut()) };
    assert!(
        connected != 0
            || std::io::Error::last_os_error().raw_os_error() == Some(ERROR_PIPE_CONNECTED as i32)
    );
}

fn read_request(server: &mut File) -> Vec<u8> {
    let mut header = [0_u8; 4];
    server.read_exact(&mut header).expect("request header");
    let mut request = vec![0; u32::from_le_bytes(header) as usize];
    server.read_exact(&mut request).expect("request body");
    request
}

fn peer_disconnected(server: &mut File) -> bool {
    // A closed peer can still have buffered request bytes. Drain only bytes
    // reported as available, so this probe itself never waits for the peer.
    loop {
        let mut available = 0;
        let alive = unsafe {
            PeekNamedPipe(
                server.as_raw_handle() as _,
                null_mut(),
                0,
                null_mut(),
                &mut available,
                null_mut(),
            )
        };
        if alive == 0 {
            return matches!(std::io::Error::last_os_error().raw_os_error(),
                Some(code) if code == ERROR_BROKEN_PIPE as i32
                              || code == ERROR_PIPE_NOT_CONNECTED as i32);
        }
        if available == 0 {
            return false;
        }
        let mut bytes = vec![0; available.min(4096) as usize];
        server
            .read_exact(&mut bytes)
            .expect("drain buffered request");
    }
}

#[test]
fn named_pipe_timeouts_release_connected_clients() {
    let before = handle_count();
    for prefix in [vec![], vec![10, 0], vec![10, 0, 0, 0, b'{']] {
        for _iteration in 0..4 {
            let (name, mut server) = new_pipe();
            let (release, released) = mpsc::sync_channel(1);
            let response_prefix = prefix.clone();
            let worker = thread::spawn(move || {
                accept(&server);
                assert_eq!(read_request(&mut server), b"{}");
                server
                    .write_all(&response_prefix)
                    .expect("partial response");
                released
                    .recv_timeout(Duration::from_secs(3))
                    .expect("probe release");
                peer_disconnected(&mut server)
            });
            let response =
                super::named_pipe_roundtrip_with_timeout(&name, "{}", Duration::from_millis(100));
            release.send(()).expect("release server");
            let closed = worker.join().expect("server thread finished");
            assert!(response
                .expect_err("incomplete response must time out")
                .contains("timed out"));
            assert!(
                closed,
                "timeout returned while the client handle remained connected"
            );
        }
    }
    eprintln!(
        "named-pipe timeout handle counts: before={before}, after={}",
        handle_count()
    );
}

#[test]
fn named_pipe_reads_fragmented_unicode_response_after_large_request() {
    let (name, mut server) = new_pipe();
    let payload = "原文 request 한국어 ".repeat(1024);
    let expected_request = payload.as_bytes().to_vec();
    let body = "字幕 Español 日本語 ".repeat(512);
    let response = serde_json::json!({"status": 200, "headers": {"x-test": "yes"}, "body": body});
    let bytes = serde_json::to_vec(&response).unwrap();
    let worker = thread::spawn(move || {
        accept(&server);
        assert_eq!(read_request(&mut server), expected_request);
        for byte in (bytes.len() as u32).to_le_bytes() {
            server.write_all(&[byte]).unwrap();
            thread::sleep(Duration::from_millis(2));
        }
        for part in bytes.chunks(257) {
            server.write_all(part).unwrap();
            thread::sleep(Duration::from_millis(1));
        }
    });
    let received =
        super::named_pipe_roundtrip_with_timeout(&name, &payload, Duration::from_secs(3));
    worker.join().unwrap();
    let received = received.expect("complete fragmented response");
    assert_eq!(received.status, 200);
    assert_eq!(received.headers.get("x-test").unwrap(), "yes");
    assert_eq!(received.body, body);
}

#[test]
fn named_pipe_rejects_invalid_frames_and_server_disconnect() {
    for header in [Some(0_u32), Some(8 * 1024 * 1024 + 1), None] {
        let (name, mut server) = new_pipe();
        let worker = thread::spawn(move || {
            accept(&server);
            read_request(&mut server);
            if let Some(size) = header {
                server.write_all(&size.to_le_bytes()).unwrap();
            }
        });
        let received =
            super::named_pipe_roundtrip_with_timeout(&name, "{}", Duration::from_secs(1));
        worker.join().unwrap();
        let error = received.expect_err("invalid response cannot pass");
        assert!(if header.is_some() {
            error.contains("size is invalid")
        } else {
            error.contains("I/O failed")
        });
    }
    let error = super::named_pipe_roundtrip_with_timeout(
        r"\\.\pipe\not-contacted",
        &"x".repeat(8 * 1024 * 1024 + 1),
        Duration::from_secs(1),
    )
    .unwrap_err();
    assert!(error.contains("request is too large"));
}

#[test]
fn named_pipe_timeout_cancels_blocked_write() {
    let (name, mut server) = new_pipe();
    let (release, released) = mpsc::sync_channel(1);
    let worker = thread::spawn(move || {
        accept(&server);
        released
            .recv_timeout(Duration::from_secs(3))
            .expect("write probe release");
        peer_disconnected(&mut server)
    });
    let received = super::named_pipe_roundtrip_with_timeout(
        &name,
        &"x".repeat(1024 * 1024),
        Duration::from_millis(100),
    );
    release.send(()).unwrap();
    let disconnected = worker.join().unwrap();
    assert!(received.unwrap_err().contains("timed out"));
    assert!(
        disconnected,
        "blocked writer must release its pipe before returning"
    );
}

#[test]
fn named_pipe_connection_wait_obeys_the_request_deadline() {
    let (name, server) = new_pipe();
    let mut occupied = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open(&name)
        .unwrap();
    accept(&server);
    let started = Instant::now();
    let received =
        super::named_pipe_roundtrip_with_timeout(&name, "{}", Duration::from_millis(100));
    assert!(received.unwrap_err().contains("timed out"));
    assert!(started.elapsed() < Duration::from_secs(1));
    occupied.flush().unwrap();
}
