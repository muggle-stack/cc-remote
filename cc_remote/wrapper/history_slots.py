"""Nonblocking read permits shared by a Wrapper and its independent Gemini worker."""
from __future__ import annotations

from contextlib import ExitStack
import fcntl
import os
from pathlib import Path
import stat


def _open(path: Path):
    # Never unlink or replace a slot: an older process may still hold the inode.
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise PermissionError("invalid shared history slot")
        return os.fdopen(fd, "r+b", buffering=0)
    except BaseException:
        os.close(fd)
        raise


def _claim(file):
    try:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


class HistorySlots:
    """One open file description per slot and scheduler, never shared with subprocesses."""

    def __init__(self, owner: Path | str, capacity: int):
        root = Path(owner) / "history-slots"
        root.mkdir(mode=0o700, exist_ok=True, parents=True)
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("invalid shared history directory")
        with ExitStack() as opening:
            self._next_read = opening.enter_context(_open(root / "next-read"))
            self._next_background = opening.enter_context(_open(root / "next-background"))
            self._background = opening.enter_context(_open(root / "background"))
            self._files = [opening.enter_context(_open(root / str(i))) for i in range(capacity)]
            self._handles = opening.pop_all()
        # flock on the same open description is reentrant.
        self._held = set()
        self._reservations = set()

    def peer_idle(self) -> bool:
        # Advisory only. Never release a lock owned by this scheduler.
        for i, file in enumerate(self._files):
            if i not in self._held:
                if not _claim(file):
                    return False
                fcntl.flock(file, fcntl.LOCK_UN)
        return True

    def take(self, background: bool, waiting=None) -> int | None:
        # A process with local work queued could otherwise refill the slot
        # synchronously on every release, before its peer ever sees it free.
        # Only a queued read can reserve the next turn, never wait=False.
        if background:
            if not _claim(self._next_background):
                return None
            if not _claim(self._background):
                self._reserve(self._next_background, waiting)
                return None
        index = None
        try:
            priority = _claim(self._next_read)
            leave_one = not priority
            for i, file in enumerate(self._files):
                if i in self._held or not _claim(file):
                    continue
                if leave_one:
                    # Reserve only one free slot for the waiting peer. Even
                    # a suspended worker must not freeze the entire Wrapper.
                    fcntl.flock(file, fcntl.LOCK_UN)
                    leave_one = False
                    continue
                self._held.add(i)
                index = i
                if priority:
                    self._yield_turn(self._next_read)
                return i
            if priority:
                self._reserve(self._next_read, waiting)
            return None
        finally:
            if background:
                if index is None:
                    fcntl.flock(self._background, fcntl.LOCK_UN)
                    self._reserve(self._next_background, waiting)
                else:
                    self._yield_turn(self._next_background)

    def _reserve(self, file, waiting):
        if waiting is not None:
            self._reservations.add(file)
            waiting.add(file)
        elif file not in self._reservations:
            self._yield_turn(file)

    def _yield_turn(self, file):
        self._reservations.discard(file)
        fcntl.flock(file, fcntl.LOCK_UN)

    def withdraw(self, waiting):
        # Cancellation, shutdown or a change in local eligibility.
        for file in self._reservations - waiting:
            self._yield_turn(file)

    def release(self, index: int, background: bool):
        self._held.remove(index)
        fcntl.flock(self._files[index], fcntl.LOCK_UN)
        if background:
            fcntl.flock(self._background, fcntl.LOCK_UN)

    def close(self):
        self._handles.close()
