"""Small process/thread locks shared by the web and scheduler processes."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

_locks: dict[str, threading.RLock] = {}
_guard = threading.Lock()


class FileLock:
    def __init__(self, path):
        self.path = path
        self._local = threading.local()

    def acquire(self, blocking=True, timeout=-1):
        path = Path(self.path() if callable(self.path) else self.path).resolve()
        with _guard:
            lock = _locks.setdefault(str(path), threading.RLock())
        started = time.monotonic()
        while not lock.acquire(blocking=False):
            if not blocking or (timeout >= 0 and time.monotonic() - started >= timeout):
                return False
            time.sleep(0.05)
        held = getattr(self._local, "held", None)
        if held:
            held[2] += 1
            return True
        fh = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(path, "a+b")
            if os.name == "nt" and path.stat().st_size == 0:
                fh.write(b"\0")
                fh.flush()
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._local.held = [fh, lock, 1]
                    return True
                except OSError:
                    if not blocking or (timeout >= 0 and time.monotonic() - started >= timeout):
                        fh.close()
                        lock.release()
                        return False
                    time.sleep(0.05)
        except BaseException:
            if fh:
                fh.close()
            lock.release()
            raise

    def release(self):
        held = getattr(self._local, "held", None)
        if not held:
            raise RuntimeError("lock is not held by this thread")
        held[2] -= 1
        if held[2] == 0:
            fh = held[0]
            try:
                if os.name == "nt":
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            finally:
                fh.close()
                self._local.held = None
        held[1].release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *_):
        self.release()
