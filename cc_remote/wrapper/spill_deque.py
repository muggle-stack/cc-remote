"""A deque of session events whose cold half lives on disk.

A working session keeps appending. When its in-memory events pass ``max_memory``
the oldest ones are written to an anonymous temporary file until half the budget
is free, and the session simply keeps growing. Reads (reconnect replay, tail
text) walk disk and memory as one sequence, so callers see an ordinary deque.

Files are unlinked at creation: they are private to this process and the kernel
reclaims them on exit or crash. A ring holds at most two: the older one drains
and is closed with its last event while the newer one takes every further spill.
So neither open files nor disk use grow with the number of spills.
"""
from __future__ import annotations

from collections import deque
import os
from pathlib import Path
import pickle
import tempfile
from time import monotonic

from cc_remote.log import logger

log = logger("cc_remote.wrapper.spill_deque")

# Python object overhead of one small event beyond its serialized text.
_EVENT_OVERHEAD = 1024
_MAX_SEGMENTS = 2


class _Segment:
    def __init__(self, directory: str | None):
        self.file = tempfile.TemporaryFile(prefix="cc-remote-spill-", dir=directory)
        self.rows: deque[tuple[int, int, int, int]] = deque()
        self.end = 0

    def write(self, raw: bytes, offset: int) -> None:
        view = memoryview(raw)
        while view:
            written = os.pwrite(self.file.fileno(), view, offset)
            if written <= 0:
                raise OSError("short write to session spill file")
            view, offset = view[written:], offset + written

    def load(self, row):
        seq, _size, offset, length = row
        raw = os.pread(self.file.fileno(), length, offset)
        if len(raw) != length:
            raise OSError("short read from session spill file")
        return seq, pickle.loads(raw)


class SpillDeque:
    def __init__(self, max_memory: int = 0, directory: str | None = None):
        self.max_memory = max(0, max_memory)
        self._retry_at = 0.0
        self._retry_delay = 1.0
        self.directory = directory
        self._segments: deque[_Segment] = deque()
        self._memory: deque[tuple[int, object, int]] = deque()
        self._memory_bytes = 0
        self._disk_count = 0

    # ---- writing ----

    def append(self, seq: int, message, size: int) -> None:
        self._memory.append((seq, message, size))
        self._memory_bytes += size + _EVENT_OVERHEAD
        if (self.max_memory and self._memory_bytes > self.max_memory
                and monotonic() >= self._retry_at):
            self._spill()

    def _spill(self) -> None:
        """Move the oldest events to disk until half the budget is free."""
        target = self.max_memory // 2
        before = remaining = self._memory_bytes
        reuse = len(self._segments) >= _MAX_SEGMENTS
        segment = self._segments[-1] if reuse else None
        rows: list[tuple[int, int, int, int]] = []
        try:
            if segment is None:
                if self.directory:
                    Path(self.directory).mkdir(parents=True, exist_ok=True, mode=0o700)
                segment = _Segment(self.directory)
            start = offset = segment.end
            for seq, message, size in self._memory:
                if remaining <= target or len(rows) >= len(self._memory) - 1:
                    break
                raw = pickle.dumps(message, protocol=pickle.HIGHEST_PROTOCOL)
                segment.write(raw, offset)
                rows.append((seq, size, offset, len(raw)))
                offset += len(raw)
                remaining -= size + _EVENT_OVERHEAD
        except Exception as exc:
            # A full disk must not lose events or stop the session. Stay in RAM
            # (the ring's own limits still apply) and retry on a later append.
            # A shared file keeps its rows: the next spill overwrites this tail.
            if segment is not None and not reuse:
                segment.file.close()
            # Retained bytes can plateau at the ring limit. Waiting for a
            # larger buffer to retry could disable spilling forever.
            self._retry_at = monotonic() + self._retry_delay
            self._retry_delay = min(60.0, self._retry_delay * 2)
            log.warning("session events could not be spilled",
                        error_type=type(exc).__name__)
            return
        if not rows:
            if not reuse:
                segment.file.close()
            return
        for _ in rows:
            _seq, _message, size = self._memory.popleft()
            self._memory_bytes -= size + _EVENT_OVERHEAD
        self._retry_at = 0.0
        self._retry_delay = 1.0
        segment.rows.extend(rows)
        segment.end = offset
        if not reuse:
            self._segments.append(segment)
        self._disk_count += len(rows)
        log.info("session events spilled to disk", events=len(rows),
                 disk_bytes=offset - start, memory_before=before,
                 memory_after=self._memory_bytes)

    def popleft(self) -> tuple[int, int]:
        """Drop the oldest event without loading it; return its seq and size."""
        if self._segments:
            segment = self._segments[0]
            seq, size, _offset, _length = segment.rows.popleft()
            self._disk_count -= 1
            if not segment.rows:
                self._segments.popleft().file.close()
            return seq, size
        seq, _message, size = self._memory.popleft()
        self._memory_bytes -= size + _EVENT_OVERHEAD
        return seq, size

    # ---- reading ----

    def __len__(self) -> int:
        return self._disk_count + len(self._memory)

    @property
    def first_seq(self) -> int:
        if self._segments:
            return self._segments[0].rows[0][0]
        return self._memory[0][0] if self._memory else 0

    def __iter__(self):
        return self.after(None)

    def after(self, cursor: int | None):
        """Events newer than ``cursor``, without loading older ones from disk."""
        for segment in tuple(self._segments):
            for row in tuple(segment.rows):
                if cursor is None or row[0] > cursor:
                    yield segment.load(row)
        for seq, message, _size in tuple(self._memory):
            if cursor is None or seq > cursor:
                yield seq, message

    def __reversed__(self):
        for seq, message, _size in reversed(tuple(self._memory)):
            yield seq, message
        for segment in reversed(tuple(self._segments)):
            for row in reversed(tuple(segment.rows)):
                yield segment.load(row)

    def __getitem__(self, index: int):
        if index < 0:
            index += len(self)
        if not 0 <= index < len(self):
            raise IndexError(index)
        if index >= self._disk_count:
            seq, message, _size = self._memory[index - self._disk_count]
            return seq, message
        for segment in self._segments:
            if index < len(segment.rows):
                return segment.load(segment.rows[index])
            index -= len(segment.rows)
        raise IndexError(index)
