"""Sparse, exact-snapshot seek hints for older Codex rollout pages."""
from __future__ import annotations

import hashlib
import sqlite3
import struct
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from cc_remote.wrapper.codex_stream import _CodexHistoryBoundary
    from cc_remote.wrapper.history_store import HistoryIndexStore, HistorySourceFingerprint


_KIND = "rollout-seek-v1"
_STRIDE = 8 * 1024 * 1024
_MAX_BYTES = 1024 * 1024
# Each block covers [lower, preceding lower) in decoded JSONL coordinates,
# newest first. A header is followed by the SHA-256 keys of every visible ID
# and compatibility alias in that range. No text or item bodies are retained.
_BLOCK = struct.Struct(">QI")
_DIGEST = 32


class CodexRolloutIndex:
    """Learn only from the normal reverse scan. Never split a native task."""

    def __init__(self, store: HistoryIndexStore, sid: str, source: HistorySourceFingerprint):
        self.store = store
        self.sid = sid
        self.source = source
        self._stamp = ""
        self._through = source.size
        self._blocks = bytearray()
        self._keys = bytearray()
        self._full = False
        self.dirty = False

    def lookup(self, path: str, before: str) -> int | None:
        """Skip a contiguous suffix only when it cannot contain the cursor."""
        # Fingerprints use realpath, but fallback IDs for a steer without a
        # native item ID also depend on the original path spelling.
        self._stamp = hashlib.sha256(
            self.source.token.encode() + path.encode("utf-8", "surrogatepass")
        ).hexdigest()
        try:
            saved = self.store.get_codex_readout(self.sid, _KIND, self._stamp)
        except (OSError, sqlite3.Error):
            return None
        if not saved or not _DIGEST < len(saved[1]) <= _MAX_BYTES:
            return None
        raw = saved[1]
        blocks = raw[_DIGEST:]
        if raw[:_DIGEST] != hashlib.sha256(self._stamp.encode() + blocks).digest():
            return None
        key = hashlib.sha256(before.encode()).digest()
        upper = self.source.size
        start = None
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
            upper = lower
            pos += length
        self._through = upper
        self._blocks.extend(blocks)
        return upper if start is None else start

    def observe(self, boundary: _CodexHistoryBoundary) -> None:
        if self._full or boundary.offset >= self._through:
            return
        for cursor in (boundary.cursor, boundary.compatibility_cursor):
            if cursor is not None:
                self._keys.extend(hashlib.sha256(cursor.encode()).digest())
        if _DIGEST + len(self._blocks) + _BLOCK.size + len(self._keys) > _MAX_BYTES:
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
            digest = hashlib.sha256(self._stamp.encode() + self._blocks).digest()
            self.store.put_codex_readout(self.sid, _KIND, self._stamp, digest + self._blocks)
