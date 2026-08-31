from __future__ import annotations

import os
from pathlib import Path


def windows_locking_processes(path: Path) -> list[dict[str, object]]:
    """Return processes using a file through Windows Restart Manager.

    Diagnostics are best effort: unsupported platforms, missing files, and API
    failures return an empty list and never interfere with artifact recovery.
    """

    target = Path(path)
    if os.name != "nt" or not target.exists():
        return []
    try:
        return _restart_manager_processes(target)
    except (OSError, ValueError):
        return []


def _restart_manager_processes(path: Path) -> list[dict[str, object]]:
    import ctypes
    from ctypes import wintypes

    class RmUniqueProcess(ctypes.Structure):
        _fields_ = [
            ("dwProcessId", wintypes.DWORD),
            ("ProcessStartTime", wintypes.FILETIME),
        ]

    class RmProcessInfo(ctypes.Structure):
        _fields_ = [
            ("Process", RmUniqueProcess),
            ("strAppName", wintypes.WCHAR * 256),
            ("strServiceShortName", wintypes.WCHAR * 64),
            ("ApplicationType", wintypes.UINT),
            ("AppStatus", wintypes.ULONG),
            ("TSSessionId", wintypes.DWORD),
            ("bRestartable", wintypes.BOOL),
        ]

    restart_manager = ctypes.WinDLL("Rstrtmgr.dll", use_last_error=True)
    start_session = restart_manager.RmStartSession
    start_session.argtypes = [
        ctypes.POINTER(wintypes.DWORD),
        wintypes.DWORD,
        wintypes.LPWSTR,
    ]
    start_session.restype = wintypes.DWORD
    register_resources = restart_manager.RmRegisterResources
    register_resources.argtypes = [
        wintypes.DWORD,
        wintypes.UINT,
        ctypes.POINTER(wintypes.LPCWSTR),
        wintypes.UINT,
        wintypes.LPVOID,
        wintypes.UINT,
        wintypes.LPVOID,
    ]
    register_resources.restype = wintypes.DWORD
    get_list = restart_manager.RmGetList
    get_list.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.UINT),
        ctypes.POINTER(wintypes.UINT),
        ctypes.POINTER(RmProcessInfo),
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_list.restype = wintypes.DWORD
    end_session = restart_manager.RmEndSession
    end_session.argtypes = [wintypes.DWORD]
    end_session.restype = wintypes.DWORD

    session = wintypes.DWORD()
    session_key = ctypes.create_unicode_buffer(33)
    result = int(start_session(ctypes.byref(session), 0, session_key))
    if result != 0:
        raise OSError(result, "RmStartSession failed")
    try:
        resources = (wintypes.LPCWSTR * 1)(str(path.resolve()))
        result = int(register_resources(session.value, 1, resources, 0, None, 0, None))
        if result != 0:
            raise OSError(result, "RmRegisterResources failed")

        needed = wintypes.UINT()
        count = wintypes.UINT()
        reboot_reasons = wintypes.DWORD()
        result = int(
            get_list(
                session.value,
                ctypes.byref(needed),
                ctypes.byref(count),
                None,
                ctypes.byref(reboot_reasons),
            )
        )
        if result == 0:
            return []
        if result != 234 or needed.value == 0:  # ERROR_MORE_DATA
            raise OSError(result, "RmGetList sizing failed")
        entries = (RmProcessInfo * needed.value)()
        count = wintypes.UINT(needed.value)
        result = int(
            get_list(
                session.value,
                ctypes.byref(needed),
                ctypes.byref(count),
                entries,
                ctypes.byref(reboot_reasons),
            )
        )
        if result != 0:
            raise OSError(result, "RmGetList failed")
        return [
            {
                "pid": int(entry.Process.dwProcessId),
                "application_name": str(entry.strAppName),
                "service_name": str(entry.strServiceShortName),
                "restartable": bool(entry.bRestartable),
            }
            for entry in entries[: count.value]
        ]
    finally:
        end_session(session.value)
