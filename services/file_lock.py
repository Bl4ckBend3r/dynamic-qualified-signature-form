"""Lock between processes and threads that share TEMP_DIR; released by the system after a crash."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import time


def lock_path(name: str) -> Path:
    from flask import current_app, has_app_context

    from config import Config

    base = Path(current_app.config["TEMP_DIR"] if has_app_context() else Config.TEMP_DIR) / "locks"
    base.mkdir(parents=True, exist_ok=True)
    return base / f"{hashlib.sha256(name.encode('utf-8')).hexdigest()[:32]}.lock"


def _try_lock(descriptor: int) -> bool:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


@contextmanager
def exclusive_lock(name: str, *, timeout: float = 30.0):
    """Raise TimeoutError when another holder keeps the lock for longer than ``timeout`` seconds."""
    descriptor = os.open(lock_path(name), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while not _try_lock(descriptor):
            if time.monotonic() >= deadline:
                raise TimeoutError("lock is busy")
            time.sleep(0.02)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(descriptor)  # Also releases flock.
