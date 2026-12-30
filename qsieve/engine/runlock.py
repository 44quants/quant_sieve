# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cross-process exclusive lock for benchmark runs (VRAM safety).

The in-process semaphore only guards threads inside one process — a second
`qsieve run` or another server instance would happily start a parallel run
and thrash VRAM. A flock() on a file in the app home is held for the whole
run and released automatically even if the process crashes.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path


class RunLockError(Exception):
    def __init__(self, holder: dict):
        self.holder = holder
        desc = ", ".join(f"{k}={v}" for k, v in holder.items() if v) or "unknown holder"
        super().__init__(f"another benchmark run is in progress ({desc})")


class RunLock:
    """Exclusive advisory lock file; acquire() is non-blocking and raises
    RunLockError (carrying holder info) when another process holds it."""

    def __init__(self, path: Path):
        self.path = path
        self._fd: int | None = None
        self._info: dict = {}

    def acquire(self, info: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = self.holder(fd)
            os.close(fd)
            raise RunLockError(holder)
        info = {"pid": os.getpid(),
                "since": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                **info}
        self._fd = fd
        self._info = {}
        self.describe(**info)

    def describe(self, **more) -> None:
        """Add to what other processes read about us, the holder."""
        assert self._fd is not None
        self._info.update(more)
        os.ftruncate(self._fd, 0)
        os.pwrite(self._fd, json.dumps(self._info).encode(), 0)

    def acquire_blocking(self, info: dict, poll_s: float = 1.0,
                         abort=None) -> bool:
        """Wait until the lock is free, then take it. Used by queued run
        threads — they park here until the active run releases the GPU.
        Returns False if `abort` (a threading.Event) fires while waiting —
        the run then exits without ever holding the GPU."""
        while True:
            if abort is not None and abort.is_set():
                return False
            try:
                self.acquire(info)
                return True
            except RunLockError:
                if abort is not None:
                    abort.wait(poll_s)
                else:
                    time.sleep(poll_s)

    def holder(self, fd: int | None = None) -> dict:
        fd = self._fd if fd is None else fd
        if fd is None:
            return {}
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            return json.loads(os.read(fd, 8192).decode() or "{}")
        except Exception:
            return {}

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            os.ftruncate(self._fd, 0)
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
        finally:
            self._fd = None
