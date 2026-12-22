"""Owner-only file modes, where the filesystem lets the process set them.

On a local disk the process owns the files it creates, so these calls make a data file
0600 and a backup directory 0700. On the Azure Files share (SMB) the mount decides every
file's owner and mode: files belong to the mount's user, not the container's, and a
chmod by the container's user is refused with PermissionError. There the call protects
nothing, so the refusal is ignored and the write goes on; any other error is raised.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path


def restrict(path: str | Path, mode: int) -> None:
    """Set ``mode`` on ``path``; a filesystem that refuses (SMB) is left as it is."""
    with contextlib.suppress(PermissionError):
        os.chmod(path, mode)


def restrict_fd(fd: int, mode: int) -> None:
    """Set ``mode`` on the open file ``fd``; a filesystem that refuses is left as it is."""
    with contextlib.suppress(PermissionError):
        os.fchmod(fd, mode)
