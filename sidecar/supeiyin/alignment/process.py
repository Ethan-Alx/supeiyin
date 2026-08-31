from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_EXTERNAL_PROCESS_DLL_LOCK = threading.Lock()
_PYINSTALLER_PYTHON_ENV_KEYS = {
    "PYTHONHOME",
    "PYTHONPATH",
    "_MEIPASS2",
    "_PYI_APPLICATION_HOME_DIR",
}


def external_python_environment() -> dict[str, str]:
    environment = dict(os.environ)
    for name in _PYINSTALLER_PYTHON_ENV_KEYS:
        environment.pop(name, None)
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    return environment


def _set_windows_dll_directory(path: str | None) -> None:
    import ctypes

    if not ctypes.windll.kernel32.SetDllDirectoryW(path):
        raise ctypes.WinError()


@contextmanager
def external_python_dll_context(
    *,
    bundle_root: str | None = None,
    set_directory: Callable[[str | None], object] | None = None,
) -> Iterator[None]:
    resolved_root = bundle_root or getattr(sys, "_MEIPASS", None)
    if not resolved_root or (os.name != "nt" and set_directory is None):
        yield
        return
    setter = set_directory or _set_windows_dll_directory
    with _EXTERNAL_PROCESS_DLL_LOCK:
        setter(None)
        try:
            yield
        finally:
            setter(str(resolved_root))
