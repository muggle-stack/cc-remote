from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
import json
import os
import sqlite3

import pytest

from cc_remote.wrapper.history_store import (
    HistoryIndexStore,
    HistorySourceFingerprint,
    MaterializedHistoryPage,
)


def _row(uid):
    return json.dumps({"type": "user", "uuid": uid, "isSidechain": False}) + "\n"


def _index(store, path, visible=lambda row: row.get("type") == "user"):
    return store.get_claude_compact_index(
        str(path), snapshot_size=None, max_record_bytes=1024,
        max_entries=20, visible_user=visible,
    )


def _page(label):
    return MaterializedHistoryPage(
        events=({"type": "user_msg", "msg_id": label, "prompt": label},),
        has_more=False, oldest_id=label, newest_id=label,
    )


@pytest.mark.parametrize("first", ["window", "graph"])
def test_window_and_graph_share_append_verification(tmp_path, monkeypatch, first):
    from cc_remote.wrapper import history_store

    path = tmp_path / "chat.jsonl"
    path.write_text(_row("old"))
    store = HistoryIndexStore(tmp_path / "index")
    assert _index(store, path).leaf == "old"
    old_end = path.stat().st_size
    with path.open("a") as out:
        out.write(_row("new"))

    calls = []
    started, second, release = Event(), Event(), Event()
    original = history_store.prefix_digest
    scan_lock = store._compact_scan_lock

    def enter(source):
        if started.is_set():
            second.set()
        return scan_lock(source)

    def check(source, size):
        calls.append(size)
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
        return original(source, size)

    monkeypatch.setattr(store, "_compact_scan_lock", enter)
    monkeypatch.setattr(history_store, "prefix_digest", check)

    def window():
        return store.read_claude_window(
            str(path), snapshot_size=None, max_record_bytes=1024, max_entries=20,
            visible_user=lambda row: True, select=lambda db, file, key, end, linear: end,
        )

    readers = {"window": window, "graph": lambda: _index(store, path)}
    last = "window" if first == "graph" else "graph"
    with ThreadPoolExecutor(2) as pool:
        jobs = {first: pool.submit(readers[first])}
        try:
            assert started.wait(5)
            jobs[last] = pool.submit(readers[last])
            assert second.wait(5)
        finally:
            release.set()
        assert jobs["window"].result(timeout=5) == path.stat().st_size
        assert jobs["graph"].result(timeout=5).leaf == "new"
    assert calls == [old_end]
    assert not store._compact_scans


@pytest.mark.parametrize("rebuild", [False, True])
def test_compact_scan_does_not_block_other_history_reads_or_writes(tmp_path, rebuild):
    path = tmp_path / "transcript.jsonl"
    path.write_text(_row("first"))
    store = HistoryIndexStore(tmp_path / "state")
    if rebuild:
        assert _index(store, path).leaf == "first"
        path.write_text(_row("replacement"))
    source = HistorySourceFingerprint.capture(path)
    page = _page("cached")
    store.put_page("cached", "claude", source, before=None, limit=4, page=page)
    entered, release = Event(), Event()

    def visible(row):
        entered.set()
        assert release.wait(10)
        return True

    def other_history():
        assert store.get_page("cached", "claude", source, before=None, limit=4) == page
        assert store.put_page("other", "codex", source, before=None, limit=4, page=page)

    with ThreadPoolExecutor(2) as pool:
        scan = pool.submit(_index, store, path, visible)
        try:
            assert entered.wait(5)
            pool.submit(other_history).result(timeout=2)
        finally:
            release.set()
        assert scan.result(timeout=5).leaf == ("replacement" if rebuild else "first")


@pytest.mark.parametrize("put_page", [False, True])
def test_detail_preparation_does_not_hold_database_writer(tmp_path, monkeypatch, put_page):
    import cc_remote.wrapper.history_store as history_store

    path = tmp_path / "transcript.jsonl"
    path.write_text(_row("first"))
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    events = [
        {"type": "user_msg", "msg_id": "first", "prompt": "first"},
        {"type": "user_msg", "msg_id": "second", "prompt": "second"},
    ]
    entered, release = Event(), Event()
    original = history_store.group_history_events

    def slow_groups(value):
        for index, group in enumerate(original(value)):
            if value is events and index == 1:
                entered.set()
                assert release.wait(10)
            yield group

    monkeypatch.setattr(history_store, "group_history_events", slow_groups)

    def prepare():
        if put_page:
            store.put_page("slow", "claude", source, before=None, limit=4,
                           page=_page("first"), detail_events=events)
        else:
            store.put_turn_details("slow", "claude", source, events)

    with ThreadPoolExecutor(2) as pool:
        slow = pool.submit(prepare)
        try:
            assert entered.wait(5)
            assert pool.submit(store.put_page, "other", "codex", source,
                               before=None, limit=4, page=_page("other")).result(timeout=2)
        finally:
            release.set()
        slow.result(timeout=5)
    for event in events:
        assert store.get_turn_detail("slow", "claude", source, event["msg_id"]) == (event,)


@pytest.mark.parametrize("append", [False, True])
def test_slow_compact_scan_cannot_overwrite_a_newer_index(tmp_path, append):
    path = tmp_path / "transcript.jsonl"
    path.write_text(_row("first"))
    slow_store = HistoryIndexStore(tmp_path / "state")
    fast_store = HistoryIndexStore(tmp_path / "state")
    if append:
        assert _index(slow_store, path).leaf == "first"
        with path.open("a") as stream:
            stream.write(_row("middle"))
    entered, release = Event(), Event()

    def visible(row):
        entered.set()
        assert release.wait(10)
        return True

    with ThreadPoolExecutor(2) as pool:
        slow = pool.submit(
            slow_store.get_claude_compact_index, str(path),
            snapshot_size=path.stat().st_size, max_record_bytes=1024,
            max_entries=20, visible_user=visible,
        )
        try:
            assert entered.wait(5)
            with path.open("a") as stream:
                stream.write(_row("second"))
            newer = pool.submit(_index, fast_store, path).result(timeout=2)
            assert newer.leaf == "second"
        finally:
            release.set()
        # The losing scan reuses the newer graph, restricted to its old page.
        older = slow.result(timeout=5)
        assert older.leaf == ("middle" if append else "first")
        assert "second" not in older.rows
    with sqlite3.connect(slow_store.path) as connection:
        size = connection.execute("SELECT indexed_size FROM claude_compact_sources").fetchone()[0]
        assert size == path.stat().st_size
        assert connection.execute("SELECT COUNT(*) FROM claude_compact_records").fetchone()[0] == (3 if append else 2)


def test_simultaneous_compact_readers_all_reuse_the_winning_scan(tmp_path):
    path = tmp_path / "transcript.jsonl"
    path.write_text(_row("first"))
    stores = [HistoryIndexStore(tmp_path / "state") for _ in range(8)]
    scans = Barrier(len(stores))

    def visible(row):
        scans.wait(timeout=5)
        return True

    with ThreadPoolExecutor(len(stores)) as pool:
        futures = [pool.submit(_index, store, path, visible) for store in stores]
        assert all(f.result(timeout=10).leaf == "first" for f in futures)


def test_small_old_snapshot_keeps_larger_compact_index(tmp_path):
    path = tmp_path / "transcript.jsonl"
    prefix = _row("first")
    path.write_text(prefix + _row("second"))
    store = HistoryIndexStore(tmp_path / "state")
    assert _index(store, path).leaf == "second"
    old = store.get_claude_compact_index(
        str(path), snapshot_size=len(prefix), max_record_bytes=1024,
        max_entries=1, visible_user=lambda row: True,
    )
    assert old.leaf == "first"
    with sqlite3.connect(store.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM claude_compact_records").fetchone()[0] == 2


def test_compact_snapshot_can_read_through_an_unrelated_writer(tmp_path):
    path = tmp_path / "transcript.jsonl"
    path.write_text(_row("first") + _row("second"))
    writer = HistoryIndexStore(tmp_path / "state")
    assert _index(writer, path).leaf == "second"
    reader = HistoryIndexStore(tmp_path / "state")
    with writer._connect(write=True):
        assert _index(reader, path).leaf == "second"
        prefix = reader.get_claude_compact_index(
            str(path), snapshot_size=len(_row("first")), max_record_bytes=1024,
            max_entries=20, visible_user=lambda row: True,
        )
        assert prefix.leaf == "first"
        # A growing file changes ctime too. Reading the previous head must
        # not compete for a writer just to publish that prefix's metadata.
        old_end = path.stat().st_size
        with path.open("a") as out:
            out.write(_row("third"))
        old_head = reader.get_claude_compact_index(
            str(path), snapshot_size=old_end, max_record_bytes=1024,
            max_entries=20, visible_user=lambda row: True,
        )
        assert old_head.leaf == "second"
    assert _index(reader, path).leaf == "third"


def test_busy_compact_cache_keeps_bounded_claude_ancestry(tmp_path, monkeypatch):
    from cc_remote.wrapper.stream import _transcript_graph_index, transcript_compact_history_page

    path = tmp_path / "transcript.jsonl"
    rows = [
        {"uuid": "photo", "type": "user", "isSidechain": False, "message": {"role": "user",
         "content": [{"type": "image", "source": {
             "type": "base64", "media_type": "image/png", "data": "AAAA"}}]}},
        {"uuid": "compact", "type": "system", "subtype": "compact_boundary",
         "logicalParentUuid": "photo", "isSidechain": False},
        {"uuid": "tool", "type": "assistant", "parentUuid": "compact", "isSidechain": False,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "result"}]}},
    ]
    data = "".join(json.dumps(row) + "\n" for row in rows)
    path.write_text(data + _row("next"))
    store = HistoryIndexStore(tmp_path / "state")
    options = dict(snapshot_size=len(data), max_record_bytes=1024)
    expected = _transcript_graph_index(str(path), **options)
    assert expected[0] == "tool" and "photo" in expected[1] and "next" not in expected[1]

    def read_page():
        return transcript_compact_history_page(
            "claude-session", path=str(path), index_store=store, **options,
        )

    # A cold reader cannot publish the new graph until this writer exits.
    # The bounded source read must finish while the writer still holds it.
    with ThreadPoolExecutor(1) as pool:
        with store._connect(write=True):
            page = pool.submit(read_page).result(timeout=3)
    assert page is not None
    assert [message.uuid for message in page.messages] == ["photo", "compact", "tool"]
    with store._connect() as connection:
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert not connection.execute("SELECT 1 FROM claude_compact_sources").fetchone()
    assert _transcript_graph_index(str(path), index_store=store, **options) == expected

    def locked(*args, **kwargs):
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error

    monkeypatch.setattr(store, "get_claude_compact_index", locked)
    assert _transcript_graph_index(str(path), index_store=store, **options) == expected
    path.write_text(data[:-1])
    assert _transcript_graph_index(str(path), index_store=store, **options) is None
    for suffix in ('{"type":', _row("x" * 2048)):
        path.write_text(data + suffix)
        assert _transcript_graph_index(str(path), index_store=store, max_record_bytes=1024) is None
    path.write_text(data)

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("unrelated error")

    monkeypatch.setattr(store, "get_claude_compact_index", broken)
    assert _transcript_graph_index(str(path), index_store=store, **options) is None
    monkeypatch.setattr(store, "get_claude_compact_index", lambda *a, **k: None)
    assert _transcript_graph_index(str(path), index_store=store, **options) is None


@pytest.mark.parametrize("replace", [False, True])
def test_compact_scan_does_not_publish_offsets_after_source_rewrite(tmp_path, replace):
    path = tmp_path / "transcript.jsonl"
    path.write_text(_row("first"))
    store = HistoryIndexStore(tmp_path / "state")
    entered, release = Event(), Event()

    def visible(row):
        entered.set()
        assert release.wait(10)
        return True

    with ThreadPoolExecutor(1) as pool:
        scan = pool.submit(_index, store, path, visible)
        try:
            assert entered.wait(5)
            if replace:
                new_path = tmp_path / "new.jsonl"
                new_path.write_text(_row("other"))
                os.replace(new_path, path)
            else:
                path.write_text(_row("other"))
        finally:
            release.set()
        assert scan.result(timeout=5) is None
    assert _index(store, path).leaf == "other"
