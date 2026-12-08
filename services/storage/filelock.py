"""Kernel file locks on POSIX and Windows.

Windows has byte-range locks rather than flock. All callers lock byte zero
of a dedicated sentinel; shared locks are conservatively exclusive there.
Closing the descriptor releases the lock on both platforms.
"""
from __future__ import annotations

import errno
import os
import time

try:
    import fcntl as _native
except ImportError:  # Windows
    _native = None
    import msvcrt

LOCK_SH = 1
LOCK_EX = 2
LOCK_NB = 4
LOCK_UN = 8


def flock(fd: int, operation: int) -> None:
    if not isinstance(fd, int):
        fd = fd.fileno()
    if _native is not None:
        _native.flock(fd, operation)
        return
    position = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_UNLCK if operation & LOCK_UN else msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if operation & LOCK_UN or exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if operation & LOCK_NB:
                    raise BlockingIOError(errno.EAGAIN, "File is locked by another process") from exc
                time.sleep(0.02)
    finally:
        os.lseek(fd, position, os.SEEK_SET)
