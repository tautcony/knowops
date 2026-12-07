"""Shared and exclusive locking around the workspace lock file."""

from __future__ import annotations

import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class _Overlapped(ctypes.Structure):
        _fields_ = [
            ("internal", ctypes.c_size_t),
            ("internal_high", ctypes.c_size_t),
            ("offset", wintypes.DWORD),
            ("offset_high", wintypes.DWORD),
            ("event", wintypes.HANDLE),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _lock_file = _kernel32.LockFileEx
    _lock_file.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                           ctypes.POINTER(_Overlapped))
    _lock_file.restype = wintypes.BOOL
    _unlock_file = _kernel32.UnlockFileEx
    _unlock_file.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                             ctypes.POINTER(_Overlapped))
    _unlock_file.restype = wintypes.BOOL
    _LOCKFILE_EXCLUSIVE_LOCK = 2

    @contextmanager
    def _file_lock(fd: int, exclusive: bool) -> Generator[None, None, None]:
        handle = msvcrt.get_osfhandle(fd)
        position = _Overlapped()
        flags = _LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0
        if not _lock_file(handle, flags, 0, 1, 0, ctypes.byref(position)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            if not _unlock_file(handle, 0, 1, 0, ctypes.byref(position)):
                raise ctypes.WinError(ctypes.get_last_error())

else:
    import fcntl

    @contextmanager
    def _file_lock(fd: int, exclusive: bool) -> Generator[None, None, None]:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def workspace_lock(root: Path, exclusive: bool = False) -> Generator[None, None, None]:
    """Acquire shared (LOCK_SH) or exclusive (LOCK_EX) lock on <root>/.kb-cli.lock."""
    lock_path = root / ".kb-cli.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as fh, _file_lock(fh.fileno(), exclusive):
        yield
