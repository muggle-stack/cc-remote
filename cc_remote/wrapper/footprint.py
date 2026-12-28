"""Keep the long-running Wrapper's memory and state files small.

Allocator

glibc gives each busy thread its own malloc arena (up to 8 per core) and keeps
most freed pages in it. The Wrapper parses large transcripts on worker threads,
so those arenas otherwise stay at their high-water mark until restart. Both
allocator calls are no-ops away from glibc, and CLI children inherit nothing.

State files
SQLite reuses freed pages but never returns them to the filesystem, so a cache
that once grew stays that size. compact_databases() rewrites such files.
"""
from __future__ import annotations

import asyncio
import ctypes
import os
from pathlib import Path
import sqlite3
import sys

# <malloc.h> parameter numbers for mallopt().
_M_TRIM_THRESHOLD = -1
_M_MMAP_THRESHOLD = -3
_M_ARENA_MAX = -8

_ARENA_MAX = 2
_TRIM_INTERVAL_SECONDS = 60.0
# VACUUM rewrites the whole file, so require a worthwhile gain.
_COMPACT_MIN_FREE_BYTES = 4 * 1024 * 1024
_COMPACT_MIN_FREE_RATIO = 0.25
# Uploads are kept beside the artifact index under their own names, so that
# directory must be named file by file.
_STATE_DATABASES = ("*.sqlite3", "session-artifacts/index.sqlite3")
# Fixing these also disables glibc's growth of the mmap threshold, so large
# transcript buffers go back to the kernel as soon as they are freed.
_THRESHOLD_BYTES = 1024 * 1024

# (parameter, value, operator's environment variable, GLIBC_TUNABLES name)
_SETTINGS = (
    (_M_ARENA_MAX, _ARENA_MAX, "MALLOC_ARENA_MAX", "glibc.malloc.arena_max"),
    (_M_MMAP_THRESHOLD, _THRESHOLD_BYTES,
     "MALLOC_MMAP_THRESHOLD_", "glibc.malloc.mmap_threshold"),
    (_M_TRIM_THRESHOLD, _THRESHOLD_BYTES,
     "MALLOC_TRIM_THRESHOLD_", "glibc.malloc.trim_threshold"),
)


def _glibc() -> ctypes.CDLL | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None)
        libc.gnu_get_libc_version  # musl has neither mallopt knobs nor trim
        return libc
    except (OSError, AttributeError):
        return None


def configure_allocator() -> bool:
    """Apply the limits before worker threads exist; explicit settings win."""
    libc = _glibc()
    if libc is None:
        return False
    tunables = os.environ.get("GLIBC_TUNABLES", "")
    for parameter, value, variable, tunable in _SETTINGS:
        if not os.environ.get(variable) and tunable not in tunables:
            libc.mallopt(parameter, value)
    return True


def release_free_memory() -> None:
    """Return free heap pages to the kernel."""
    libc = _glibc()
    if libc is not None:
        libc.malloc_trim(0)


async def release_free_memory_periodically() -> None:
    """Hand freed heap pages back to the kernel now and then."""
    while True:
        await asyncio.sleep(_TRIM_INTERVAL_SECONDS)
        await asyncio.to_thread(release_free_memory)


def compact_databases(state_dir: Path) -> int:
    """VACUUM mostly-empty state databases and return the bytes reclaimed.

    Call before anything else opens them. Best effort: a locked, damaged or
    too-large-for-the-disk database is left untouched for its owner to handle.
    """
    reclaimed = 0
    root = Path(state_dir).resolve()
    for pattern in _STATE_DATABASES:
        for path in sorted(root.glob(pattern)):
            try:
                # VACUUM must not follow a link out of the state directory.
                if path.resolve() == path:
                    reclaimed += _compact(path)
            except (OSError, sqlite3.Error):
                continue
    return reclaimed


def _compact(path: Path) -> int:
    if path.stat().st_size < _COMPACT_MIN_FREE_BYTES:
        return 0
    before = path.stat().st_size
    connection = sqlite3.connect(
        f"{path.resolve().as_uri()}?mode=rw", uri=True,
        timeout=0.2, isolation_level=None)
    try:
        def pragma(name: str) -> int:
            return connection.execute(f"PRAGMA {name}").fetchone()[0]

        free, total = pragma("freelist_count"), pragma("page_count")
        if (free * pragma("page_size") < _COMPACT_MIN_FREE_BYTES
                or free < total * _COMPACT_MIN_FREE_RATIO):
            return 0
        connection.execute("VACUUM")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()
    return max(0, before - path.stat().st_size)
