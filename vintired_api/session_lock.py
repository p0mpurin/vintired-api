"""A small cross-process lock for Vinted session rotation and replacement."""

from __future__ import annotations

import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

WINDOWS = sys.platform == "win32"
if WINDOWS:
    import msvcrt
else:
    import fcntl


@contextmanager
def session_lock(session_file: Path, timeout: float = 45.0) -> Iterator[None]:
    """Serialize refresh/import operations across API and helper processes.

    The lock file is separate from the session itself, so an atomic session
    replacement never invalidates an in-flight lock. Locks are advisory and are
    always released by the OS if a process dies.
    """
    lock_path = session_file.with_name(session_file.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    handle = None
    try:
        if WINDOWS:
            handle = os.open(lock_path, os.O_CREAT | os.O_RDWR)
            if os.fstat(handle).st_size == 0:
                os.write(handle, b"\0")
            while True:
                try:
                    os.lseek(handle, 0, os.SEEK_SET)
                    msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for the Vinted session lock.")
                    time.sleep(0.05)
        else:
            handle = os.open(lock_path, os.O_CREAT | os.O_RDWR)
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for the Vinted session lock.")
                    time.sleep(0.05)
        yield
    finally:
        if handle is not None:
            try:
                if WINDOWS:
                    os.lseek(handle, 0, os.SEEK_SET)
                    msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                os.close(handle)
