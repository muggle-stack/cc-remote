"""Sparse seek hints for older Codex rollout pages."""
from __future__ import annotations

import hashlib
import os
import sqlite3
import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import TYPE_CHECKING

from cc_remote.wrapper.history_metrics import history_profile
from cc_remote.wrapper.history_scheduler import VERIFY_HELPER
from cc_remote.wrapper.rollout_io import is_compressed_rollout, rollout_open

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from cc_remote.wrapper.codex_stream import _CodexHistoryBoundary
    from cc_remote.wrapper.history_store import HistoryIndexStore, HistorySourceFingerprint


_KIND = "rollout-seek-v2"
_STRIDE = 8 * 1024 * 1024
_MAX_BYTES = 1024 * 1024
_MAX_TAIL = 32 * 1024 * 1024
_VERIFY_MIN_BYTES = 256 * 1024 * 1024
# Last snapshot size, original end of checksummed data, checksum count.
# Checksums cover consecutive raw reads, from the original EOF backwards.
_HEADER = struct.Struct(">QQI")
_CHUNK = struct.Struct(">I32s")
# Each block covers [lower, preceding lower) in decoded JSONL coordinates,
# newest first. A header is followed by the SHA-256 keys of every visible ID
# and compatibility alias in that range. No text or item bodies are retained.
_BLOCK = struct.Struct(">QI")
_DIGEST = 32


def _check(path: str, chunks: bytes, end: int, through: int = 0) -> bool:
    try:
        with rollout_open(path, "rb") as source:
            for length, digest in _CHUNK.iter_unpack(chunks):
                end -= length
                source.seek(end)
                data = source.read(length)
                if len(data) != length or hashlib.sha256(data).digest() != digest:
                    return False
            if through:
                source.seek(through - 1)
                return source.read(1) == b"\n"
            return True
    except OSError:
        return False


def _verified_chunks(
    path: str, chunks: bytes, end: int, through: int, worker: ThreadPoolExecutor | None,
) -> bytes | None:
    """Return only checksums revalidated on this snapshot, down to a line cut."""
    floor = end
    split = middle = 0
    for i, (length, _) in enumerate(_CHUNK.iter_unpack(chunks), 1):
        if not 0 < length <= min(floor, 1024 * 1024):
            return None
        floor -= length
        if floor <= through:
            chunks = chunks[:i * _CHUNK.size]
            break
        if not split and end - floor >= (end - through) // 2:
            split, middle = i * _CHUNK.size, floor
    else:
        return None

    other = None
    if worker and split and end - through >= _VERIFY_MIN_BYTES:
        try:
            other = worker.submit(_check, path, chunks[split:], middle, through)
        except RuntimeError:
            pass  # Thread creation is optional, including during shutdown.
    if other is None:
        valid = _check(path, chunks, end, through)
    else:
        valid = _check(path, chunks[:split], end)
        valid = other.result() and valid
    if not valid:
        return None
    if profile := history_profile.get():
        profile.codex_verified_bytes += end - floor
    return chunks


def _tail_keys(
    boundaries: Iterator[_CodexHistoryBoundary], seam: int, before: str,
) -> bytes | None:
    # The last task can gain steers, a previously incomplete line can become
    # visible, and a newer ID can shadow an older one. Stop at the same native
    # task cut. A bounded tail scan cannot prove an assistant-only cut by
    # itself, since that depends on the preceding terminal.
    keys = bytearray()
    for boundary in boundaries:
        if boundary.offset < seam or len(keys) > _MAX_BYTES:
            return None
        if before in (boundary.cursor, boundary.compatibility_cursor):
            return b""  # The normal scan must handle this newer occurrence.
        _add_keys(keys, boundary)
        if boundary.offset == seam and not boundary.segment_index:
            return bytes(keys) if boundary.user_segment_count else None
    return None


def _match(blocks: bytes, upper: int, before: str) -> tuple[int, int, int] | None:
    """Locate the scan limit, reusable block bytes and oldest indexed offset."""
    key = hashlib.sha256(before.encode()).digest()
    start = None
    stop = len(blocks)
    pos = 0
    while pos < len(blocks):
        if len(blocks) - pos < _BLOCK.size:
            return None
        lower, length = _BLOCK.unpack_from(blocks, pos)
        pos += _BLOCK.size
        if (lower >= upper or not length or length % _DIGEST
                or pos + length > len(blocks)):
            return None
        # A duplicate must match its newest occurrence. An incidental
        # cross-key match merely starts the authoritative scan earlier.
        if start is None and blocks.find(key, pos, pos + length) >= 0:
            start = upper
            stop = pos - _BLOCK.size
        upper = lower
        pos += length
    return (upper if start is None else start), stop, upper


class CodexRolloutIndex:
    """Learn only from the normal reverse scan. Never split a native task."""

    def __init__(self, store: HistoryIndexStore, sid: str, source: HistorySourceFingerprint):
        self.store = store
        self.sid = sid
        self.source = source
        self._stamp = ""
        self._identity = b""
        self._end = self._floor = source.size
        self._chunks = bytearray()
        self._through = source.size
        self._blocks = bytearray()
        self._keys = bytearray()
        self._full = False
        self._worker: ThreadPoolExecutor | None = None
        self.dirty = False

    def lookup(
        self, path: str, before: str,
        read_tail: Callable[[int], Iterator[_CodexHistoryBoundary]],
    ) -> int | None:
        """Skip a contiguous suffix only when it cannot contain the cursor."""
        # Fingerprints use realpath, but fallback IDs for a steer without a
        # native item ID also depend on the original path spelling.
        src = self.source
        self._stamp = src.token
        self._identity = f"{src.device}:{src.inode}:{src.path}\0{path}".encode(
            "utf-8", "surrogatepass")
        try:
            saved = self.store.get_codex_readout(self.sid, _KIND)
        except (OSError, sqlite3.Error):
            return None
        if not saved or not _DIGEST + _HEADER.size < len(saved[1]) <= _MAX_BYTES:
            return None
        stamp, raw = saved
        if not isinstance(stamp, str) or not stamp.isascii() or len(stamp) != 64:
            return None
        if raw[:_DIGEST] != hashlib.sha256(self._identity + stamp.encode() + raw[_DIGEST:]).digest():
            return None
        size, end, count = _HEADER.unpack_from(raw, _DIGEST)
        base = _DIGEST + _HEADER.size
        split = base + count * _CHUNK.size
        if not 0 < end <= size <= src.size or split >= len(raw):
            return None
        chunks = raw[base:split]
        blocks = raw[split:]
        match = _match(blocks, size, before)
        if match is None:
            return None
        start, stop, oldest = match
        if stamp != self._stamp:
            seam, length = _BLOCK.unpack_from(blocks)
            if (size >= src.size or is_compressed_rollout(path) or not chunks
                    or src.size - seam > _MAX_TAIL or seam > end):
                return None
            if start >= seam:
                self._full = True  # Keep the deep index for a later lookup.
                return None
            keys = _tail_keys(read_tail(src.size - seam + 1), seam, before)
            if keys is None:
                return None
            if not keys:
                self._full = True
                return None
            # A middle-page request should verify only the ranges it skips.
            # Drop older hints and learn them again if the reader goes deeper.
            chunks = _verified_chunks(path, chunks, end, start, self._worker)
            if chunks is None:
                return None
            blocks = _BLOCK.pack(seam, len(keys)) + keys + blocks[_BLOCK.size + length:stop]
            if base + len(chunks) + len(blocks) > _MAX_BYTES:
                self._full = True
                return start
            oldest = start
            self.dirty = True
        self._end = end
        self._floor = end - sum(length for length, _ in _CHUNK.iter_unpack(chunks))
        self._chunks.extend(chunks)
        self._through = oldest
        self._blocks.extend(blocks)
        return start

    @contextmanager
    def collect(self):
        """Overlap checksums with parsing, retaining at most two raw chunks."""
        profile = history_profile.get()
        if (not profile or not profile.parallel_codex_verify
                or self.source.size < _VERIFY_MIN_BYTES
                or is_compressed_rollout(self.source.path)
                or (os.process_cpu_count() or 1) < 4
                or not VERIFY_HELPER.acquire(blocking=False)):
            yield None
            return
        pending = []

        def finish():
            pos, job = pending.pop(0)
            self._chunks[pos:pos + _DIGEST] = job.result().digest()

        def capture(offset: int, data: bytes):
            if self._full or offset >= self._floor:
                return
            length = self._floor - offset
            # An exact snapshot may have sealed ranges without a helper.
            # Don't bridge a gap in the checksum table.
            if length > len(data) or self._used() + _CHUNK.size > _MAX_BYTES:
                return
            if len(pending) == 2:
                finish()
            try:
                job = worker.submit(hashlib.sha256, data[:length])
            except RuntimeError:
                return
            self._chunks.extend(_CHUNK.pack(length, b""))
            pending.append((len(self._chunks) - _DIGEST, job))
            self._floor = offset

        try:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="codex-verify") as worker:
                self._worker = worker
                yield capture
                while pending:
                    finish()
        finally:
            self._worker = None
            VERIFY_HELPER.release()

    def _used(self) -> int:
        return _DIGEST + _HEADER.size + len(self._chunks) + len(self._blocks)

    def observe(self, boundary: _CodexHistoryBoundary) -> None:
        if self._full or boundary.offset >= self._through:
            return
        _add_keys(self._keys, boundary)
        if self._used() + _BLOCK.size + len(self._keys) > _MAX_BYTES:
            self._full = True
            return
        # A steer may start with a paired response item and needs its native
        # task_started. Only segment zero seals a complete reverse range.
        if boundary.segment_index or self._through - boundary.offset < _STRIDE:
            return
        self._blocks.extend(_BLOCK.pack(boundary.offset, len(self._keys)))
        self._blocks.extend(self._keys)
        self._keys.clear()
        self._through = boundary.offset
        self.dirty = True

    def save(self) -> None:
        """Publish only after the page builder verifies the source and revision."""
        if self.dirty:
            data = _HEADER.pack(self.source.size, self._end, len(self._chunks) // _CHUNK.size)
            data += self._chunks + self._blocks
            digest = hashlib.sha256(self._identity + self._stamp.encode() + data).digest()
            self.store.put_codex_readout(self.sid, _KIND, self._stamp, digest + data)


def _add_keys(out: bytearray, boundary: _CodexHistoryBoundary) -> None:
    for cursor in (boundary.cursor, boundary.compatibility_cursor):
        if cursor is not None:
            out.extend(hashlib.sha256(cursor.encode()).digest())
