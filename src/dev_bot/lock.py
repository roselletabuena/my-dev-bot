"""Single-instance run lock so overlapping scheduler runs cannot double-process tickets."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path


class LockHeld(RuntimeError):
    pass


class RunLock:
    """A lock file the holder touches every `refresh_s` seconds for as long as it runs.

    A run can last for hours (an Epic builds story after story), so a lock is stale only when it has not
    been touched for `stale_after_s`, which means its holder died without removing it.
    """

    def __init__(self, path: Path, stale_after_s: int = 2 * 3600, refresh_s: float = 60):
        self.path = path
        self.stale_after_s = stale_after_s
        self.refresh_s = refresh_s

    def __enter__(self) -> "RunLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and time.time() - self.path.stat().st_mtime > self.stale_after_s:
            self.path.unlink(missing_ok=True)
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise LockHeld(f"another run holds {self.path}") from None
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        self._released = threading.Event()
        self._heartbeat = threading.Thread(target=self._refresh, daemon=True)
        self._heartbeat.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._released.set()
        self._heartbeat.join()
        self.path.unlink(missing_ok=True)

    def _refresh(self) -> None:
        while not self._released.wait(self.refresh_s):
            try:
                os.utime(self.path)
            except OSError:  # try again at the next beat; a failed touch must not end the heartbeat
                pass
