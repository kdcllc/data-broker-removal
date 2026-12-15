"""A lock file for state that more than one process writes (the household's settings
file, the inbox state), on a local disk or on the Azure Files share the jobs and the web
UI both mount.

``flock``/``fcntl`` locks are not reliable over SMB, so the lock is a file created with
``O_CREAT | O_EXCL``: the create succeeds for one process only. The holder writes a
random token into it and removes it when done (only if the token is still its own). A
lock whose file was last modified more than ``stale`` seconds ago is treated as left
behind by a process that died (a job killed at its timeout, a crashed web worker) and is
removed; a holder that keeps the lock longer than that refreshes the file's time while
it works (``keep_fresh``). Clocks are compared with the file's modification time, so a
large clock difference between the share and this machine would weaken that rule.
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

# A lock older than this (by its file's modification time) is taken over.
STALE_SECONDS = 60.0
# How long to wait for a held lock before giving up.
WAIT_SECONDS = 10.0


class LockHeld(RuntimeError):  # noqa: N818 - the state, not an error kind
    """Another process held the lock for the whole wait. The message names no path."""


def _age(path: Path) -> float | None:
    try:
        return time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return None


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii")
    except (FileNotFoundError, UnicodeDecodeError):
        return None


def _take_stale(path: Path, stale: float) -> None:
    """Remove a lock that looks abandoned. Its time is read again right before the
    removal, so a lock just refreshed or just taken by someone else is left alone."""
    token = _read(path)
    age = _age(path)
    if age is None or age <= stale:
        return
    if _read(path) == token:
        path.unlink(missing_ok=True)


@contextmanager
def exclusive(
    path: Path,
    *,
    wait: float = WAIT_SECONDS,
    stale: float = STALE_SECONDS,
    keep_fresh: bool = False,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[None]:
    """Hold the lock file ``path`` for the ``with`` block. Waits up to ``wait`` seconds
    (backing off from 50 ms to 1 s) for a lock someone else holds, then raises
    ``LockHeld``; ``wait=0`` tries once. The lock file is always removed on the way out,
    also when the block raises."""
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(16)
    deadline = time.monotonic() + wait
    delay = 0.05
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            age = _age(path)
            if age is None:
                continue  # released meanwhile
            if age > stale:
                _take_stale(path, stale)
                continue
            left = deadline - time.monotonic()
            if left <= 0:
                raise LockHeld("held by another process") from None
            sleep(min(delay, left))
            delay = min(delay * 2, 1.0)
            continue
        break
    try:
        os.write(fd, token.encode("ascii"))
    finally:
        os.close(fd)
    done = threading.Event()
    refresher: threading.Thread | None = None
    if keep_fresh:

        def refresh() -> None:
            while not done.wait(stale / 4):
                if _read(path) != token:
                    return
                try:
                    os.utime(path)
                except OSError:
                    return

        refresher = threading.Thread(target=refresh, name="lock-refresh", daemon=True)
        refresher.start()
    try:
        yield
    finally:
        done.set()
        if refresher is not None:
            refresher.join(timeout=1)
        if _read(path) == token:
            path.unlink(missing_ok=True)
