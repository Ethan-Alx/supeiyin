import sys
from pathlib import Path

import pytest

from supeiyin.media.atomic import atomic_replace


def test_atomic_replace_retries_a_transient_windows_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "audio.part.mp3"
    destination = tmp_path / "audio.mp3"
    source.write_bytes(b"complete")
    calls = 0

    def replace_with_one_transient_failure(src: str, dst: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError("simulated antivirus lock")
        Path(dst).unlink(missing_ok=True)
        Path(src).rename(dst)

    monkeypatch.setattr("supeiyin.media.atomic.os.replace", replace_with_one_transient_failure)
    monkeypatch.setattr("supeiyin.media.atomic.time.sleep", lambda _seconds: None)

    atomic_replace(source, destination, attempts=3)

    assert calls == 2
    assert destination.read_bytes() == b"complete"
    assert not source.exists()


def test_atomic_replace_reports_final_lock_with_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "audio.part.mp3"
    destination = tmp_path / "audio.mp3"
    source.write_bytes(b"complete")
    monkeypatch.setattr(
        "supeiyin.media.atomic.os.replace",
        lambda _src, _dst: (_ for _ in ()).throw(PermissionError("locked")),
    )
    monkeypatch.setattr("supeiyin.media.atomic.time.sleep", lambda _seconds: None)

    with pytest.raises(
        PermissionError,
        match="artifact publish blocked.*audio.part.mp3.*audio.mp3",
    ):
        atomic_replace(source, destination, attempts=2)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing modes only")
def test_atomic_replace_recovers_after_a_real_windows_destination_lock(
    tmp_path: Path,
) -> None:
    import ctypes

    source = tmp_path / "audio.part.mp3"
    destination = tmp_path / "audio.mp3"
    source.write_bytes(b"new-complete-audio")
    destination.write_bytes(b"old-audio")

    create_file = ctypes.windll.kernel32.CreateFileW
    create_file.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    create_file.restype = ctypes.c_void_p
    handle = create_file(
        str(destination),
        0x80000000,  # GENERIC_READ
        0x00000001,  # FILE_SHARE_READ; intentionally excludes delete sharing
        None,
        3,  # OPEN_EXISTING
        0x00000080,  # FILE_ATTRIBUTE_NORMAL
        None,
    )
    invalid_handle = ctypes.c_void_p(-1).value
    assert handle not in {None, invalid_handle}
    try:
        with pytest.raises(PermissionError, match="artifact publish blocked"):
            atomic_replace(source, destination, attempts=1)
    finally:
        assert ctypes.windll.kernel32.CloseHandle(handle)

    atomic_replace(source, destination, attempts=1)
    assert destination.read_bytes() == b"new-complete-audio"
    assert not source.exists()
