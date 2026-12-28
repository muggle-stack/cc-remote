"""Allocator limits and state database compaction at Wrapper start."""
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from cc_remote.wrapper import footprint


def _database(path: Path, rows: int, keep: int) -> None:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=WAL")
    with connection:
        connection.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body BLOB)")
        connection.executemany(
            "INSERT INTO t VALUES (?, zeroblob(65536))", [(i,) for i in range(rows)])
    with connection:
        connection.execute("DELETE FROM t WHERE id >= ?", (keep,))
    connection.close()


def test_compaction_reclaims_mostly_empty_databases_only(tmp_path):
    (tmp_path / "session-artifacts").mkdir()
    empty = tmp_path / "history-index.sqlite3"
    nested = tmp_path / "session-artifacts" / "index.sqlite3"
    full = tmp_path / "turn-changes.sqlite3"
    _database(empty, 200, 10)
    _database(nested, 200, 0)
    _database(full, 200, 200)
    (tmp_path / "damaged.sqlite3").write_bytes(b"not a database" * 500_000)
    before = full.stat().st_size

    assert footprint.compact_databases(tmp_path) > 20 * 1024 * 1024
    assert empty.stat().st_size < 2 * 1024 * 1024
    assert nested.stat().st_size < 1024 * 1024
    assert full.stat().st_size == before
    connection = sqlite3.connect(empty)
    assert connection.execute("SELECT count(*) FROM t").fetchone() == (10,)
    connection.close()
    assert footprint.compact_databases(tmp_path / "missing") == 0


def test_compaction_skips_a_database_in_use(tmp_path):
    path = tmp_path / "history-index.sqlite3"
    _database(path, 200, 0)
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        assert footprint.compact_databases(tmp_path) == 0
    finally:
        writer.execute("ROLLBACK")
        writer.close()


def test_allocator_keeps_an_operators_explicit_limits(monkeypatch):
    calls = []
    libc = SimpleNamespace(mallopt=lambda *args: calls.append(args))
    monkeypatch.setattr(footprint, "_glibc", lambda: libc)
    monkeypatch.setenv("MALLOC_ARENA_MAX", "8")
    monkeypatch.setenv("GLIBC_TUNABLES", "glibc.malloc.trim_threshold=131072")
    monkeypatch.delenv("MALLOC_MMAP_THRESHOLD_", raising=False)
    assert footprint.configure_allocator() is True
    assert calls == [(footprint._M_MMAP_THRESHOLD, footprint._THRESHOLD_BYTES)]
    monkeypatch.setattr(footprint, "_glibc", lambda: None)
    assert footprint.configure_allocator() is False
    footprint.release_free_memory()


def test_compaction_does_not_follow_a_linked_directory_out_of_the_state_dir(tmp_path):
    outside, state = tmp_path / "outside", tmp_path / "state"
    outside.mkdir()
    state.mkdir()
    database = outside / "index.sqlite3"
    _database(database, 200, 0)
    (state / "session-artifacts").symlink_to(outside, target_is_directory=True)
    before = database.stat().st_size

    assert footprint.compact_databases(state) == 0
    assert database.stat().st_size == before


def test_compaction_never_touches_an_uploaded_database(tmp_path):
    root = tmp_path / "session-artifacts"
    root.mkdir()
    upload, index = root / "upload-report.sqlite3", root / "index.sqlite3"
    _database(upload, 200, 0)
    _database(index, 200, 0)
    original = upload.read_bytes()

    assert footprint.compact_databases(tmp_path) > 0
    assert upload.read_bytes() == original
