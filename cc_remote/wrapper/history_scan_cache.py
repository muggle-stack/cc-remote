"""Bounded projections of append-only JSONL metadata.

The native file remains authoritative. Replacement, truncation, rewrite or an
unfinished last record prevents reuse; no transcript bodies are retained here.
A large file's projection is also saved, so a restart reads only what was added.
"""

from collections import OrderedDict
from copy import deepcopy
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import tempfile
from threading import Lock, RLock

from cc_remote.wrapper.history_store import (
    HistorySourceFingerprint,
    history_source_extends,
)


# Smaller files are quicker to read again than to checkpoint.
_CHECKPOINT_MIN_BYTES = 8 * 1024 * 1024


@dataclass
class _Projection:
    source: HistorySourceFingerprint
    state: dict
    row_count: int
    size: int


class IncrementalJsonlProjection:
    def __init__(self, *, max_entries=16, max_bytes=8 * 1024 * 1024):
        self.max_entries, self.max_bytes = max_entries, max_bytes
        self._entries: OrderedDict[str, _Projection] = OrderedDict()
        self._bytes = 0
        self._lock = RLock()
        self._path_locks: dict[str, Lock] = {}
        self.directory: Path | None = None
        # Bump when an update function starts keeping something different.
        self.version = 1

    def _checkpoint(self, path: str) -> Path | None:
        if self.directory is None:
            return None
        return self.directory / (hashlib.sha256(os.fsencode(path)).hexdigest() + ".json")

    def _load(self, path: str) -> _Projection | None:
        target = self._checkpoint(path)
        if target is None:
            return None
        try:
            saved = json.loads(target.read_bytes())
            if saved["version"] != self.version:
                return None
            return _Projection(HistorySourceFingerprint(**saved["source"]),
                               saved["state"], int(saved["row_count"]), 0)
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _save(self, entry: _Projection) -> None:
        target = self._checkpoint(entry.source.path)
        if target is None or entry.source.size < _CHECKPOINT_MIN_BYTES:
            return
        temporary = None
        try:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                    "w", encoding="utf-8", dir=target.parent, delete=False) as stream:
                temporary = stream.name
                json.dump({"version": self.version, "source": asdict(entry.source),
                           "state": entry.state, "row_count": entry.row_count}, stream)
            os.replace(temporary, target)
        except (OSError, ValueError):
            # Only the next start's speed depends on the checkpoint.
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)

    def read(self, path, factory, update, bounded_lines, *, max_records=None):
        resolved = os.path.realpath(os.fspath(path))
        with self._lock:
            path_lock = self._path_locks.setdefault(resolved, Lock())
        # Viewers opening the same session share one pass over it.
        with path_lock:
            return self._read(path, factory, update, bounded_lines, max_records)

    def _read(self, path, factory, update, bounded_lines, max_records):
        source = HistorySourceFingerprint.capture(path)
        with self._lock:
            previous = self._entries.get(source.path)
            if previous is not None:
                self._entries.move_to_end(source.path)
        if previous is None:
            previous = self._load(source.path)
        if previous is not None and previous.source.rejections != source.rejections:
            # A transcript check failed since it was built: neither reuse it nor
            # continue from it.
            previous = None
        if previous is not None and previous.source == source:
            return deepcopy(previous.state)
        if (
            previous is not None
            and source.size > previous.source.size
            and history_source_extends(previous.source, source)
        ):
            state, row_count = deepcopy(previous.state), previous.row_count
            offset = previous.source.size
        else:
            state, row_count, offset = factory(), 0, 0
        # Use the same bounded text-record iterator as the uncached translator:
        # skipped oversized rows must not change fallback message identities.
        with open(source.path, encoding="utf-8") as stream:
            stream.seek(offset)
            for line in bounded_lines(stream):
                if max_records is not None and row_count >= max_records:
                    break
                index = row_count
                row_count += 1
                try:
                    row = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if isinstance(row, dict):
                    update(state, row, index)
        with open(source.path, "rb") as stream:
            if source.size:
                stream.seek(source.size - 1)
            complete = not source.size or stream.read(1) == b"\n"
        # A valid JSON object without a newline can be rendered now, but must
        # be reread if the writer subsequently extends that record. A moving
        # source similarly cannot become a cache checkpoint.
        if complete and HistorySourceFingerprint.capture(path) == source:
            size = len(json.dumps(state, ensure_ascii=False).encode("utf-8"))
            if size <= self.max_bytes:
                entry = _Projection(source, deepcopy(state), row_count, size)
                with self._lock:
                    old = self._entries.pop(source.path, None)
                    if old is not None:
                        self._bytes -= old.size
                    self._entries[source.path] = entry
                    self._bytes += size
                    while (
                        len(self._entries) > self.max_entries
                        or self._bytes > self.max_bytes
                    ):
                        self._bytes -= self._entries.popitem(last=False)[1].size
                self._save(entry)
        return state
