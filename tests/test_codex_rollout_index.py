"""The optional Codex seek index may skip bytes, never choose a visible turn."""
import json
import os
import sqlite3

import pytest

from cc_remote.wrapper import codex_rollout_index as index
from cc_remote.wrapper import codex_stream as stream
from cc_remote.wrapper import rollout_io
from cc_remote.wrapper.history_metrics import HistoryReadProfile, history_profile
from cc_remote.wrapper.history_scheduler import VERIFY_HELPER
from cc_remote.wrapper.history_store import HistoryIndexStore, HistorySourceFingerprint
from tests.test_multisession import _mk_ctx, _mk_machine


def _row(event, **fields):
    return (json.dumps({"type": event, "payload": fields}) + "\r\n").encode()


def _event(kind, **fields):
    return _row("event_msg", type=kind, **fields)


def _user(key):
    return (_row("response_item", type="message", role="user", id=key)
            + _event("user_message", message=f"private prompt for {key}"))


def _turn(i, *keys):
    return (_event("task_started", turn_id=f"task-{i}")
            + b"".join(map(_user, keys))
            + _event("task_complete", turn_id=f"task-{i}"))


def _read(path, store, before, limit=2):
    src = HistorySourceFingerprint.capture(path)
    seek = index.CodexRolloutIndex(store, "wire", src)
    page = stream.codex_history_window_info(
        str(path), before=before, limit=limit, seek_index=seek, max_bytes=1024 * 1024)
    assert src == HistorySourceFingerprint.capture(path)
    seek.save()
    return page


@pytest.mark.parametrize("packed", [False, True])
def test_seek_after_restart_preserves_all_boundaries(tmp_path, monkeypatch, packed):
    monkeypatch.setattr(index, "_STRIDE", 128)
    monkeypatch.setattr(stream, "_REVERSE_HISTORY_CHUNK_BYTES", 257)
    data = (_turn(0, "a") + _turn(1, "duplicate") + _turn(2, "c", "d", "e")
            + _turn(3)  # independent assistant-only task
            + _event("task_started", turn_id="task-4") + _user("f")
            + _turn(5)  # automatic continuation, no terminal before task-5
            + _turn(6, "g") + _turn(7, "duplicate") + _turn(8, "h"))
    path = tmp_path / ("r.jsonl.zst" if packed else "r.jsonl")
    path.write_bytes(rollout_io.zstd.compress(data) if packed else data)
    state = tmp_path / "state"
    store = HistoryIndexStore(state)
    # Populate every complete range in reverse order, then lose all in-memory state.
    assert _read(path, store, "missing").end_offset == 0
    _, raw = store.get_codex_readout("wire", index._KIND)
    assert b"private prompt" not in raw and b"duplicate" not in raw
    store = HistoryIndexStore(state)
    for cursor in [None, "unknown", "a", "duplicate", "c", "d", "e", "f", "g", "h",
                   *(f"task-{i}" for i in range(9))]:
        expected = stream.codex_history_window_info(str(path), before=cursor, limit=2)
        assert _read(path, store, cursor) == expected, cursor
    assert _read(path, store, "duplicate").end_offset == data.index(_turn(7, "duplicate"))
    assert _read(path, store, "task-2") == _read(path, store, "c")
    assert _read(path, store, "task-5").end_offset == 0
    store.invalidate_session("wire")
    assert not store.has_codex_readout("wire", index._KIND)


def test_seek_drops_incomplete_range_on_budget_and_rechecks_huge_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "_STRIDE", 1)
    # Fit the first complete task, but no part of the next multi-steer task.
    budget = index._HEADER.size + index._BLOCK.size + 3 * index._DIGEST
    monkeypatch.setattr(index, "_MAX_BYTES", budget)
    path = tmp_path / "r.jsonl"
    huge = (_event("task_started", turn_id="huge") + _user("huge-id")
            + _row("response_item", type="function_call_output", output="x" * 1_100_000)
            + _event("task_complete", turn_id="huge"))
    path.write_bytes(_turn(0, "a") + huge + _turn(2, "b", "c", "d", "e") + _turn(3, "f"))
    store = HistoryIndexStore(tmp_path / "state")
    for cursor in ("b", "c", "d", "e", "task-2", "a", "f"):
        page = _read(path, store, cursor)
        assert page == stream.codex_history_window_info(
            str(path), before=cursor, limit=2, max_bytes=1024 * 1024)
        if cursor == "b":
            assert page.forced_oldest_cursor == "huge-id"
    assert len(store.get_codex_readout("wire", index._KIND)[1]) <= index._MAX_BYTES


def test_seek_invalidated_on_append_rewrite_replacement_and_corruption(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "_STRIDE", 1)
    path = tmp_path / "r.jsonl"
    path.write_bytes(_turn(0, "a") + _turn(1, "b") + _turn(2, "c"))
    store = HistoryIndexStore(tmp_path / "state")
    _read(path, store, "b")
    with path.open("ab") as out:
        out.write(_turn(3, "b"))
    assert _read(path, store, "b").end_offset == path.read_bytes().index(_turn(3, "b"))
    stat = path.stat()
    path.write_bytes(path.read_bytes().replace(_turn(3, "b"), _turn(3, "a")))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert _read(path, store, "a").end_offset == path.read_bytes().index(_turn(3, "a"))
    replacement = tmp_path / "replacement"
    replacement.write_bytes(_turn(4, "a") + _turn(5, "b"))
    replacement.replace(path)
    expected = stream.codex_history_window_info(str(path), before="b", limit=2)
    assert _read(path, store, "b") == expected
    stamp, raw = store.get_codex_readout("wire", index._KIND)
    store.put_codex_readout("wire", index._KIND, stamp, raw[:-1])
    assert _read(path, store, "b") == expected
    assert store.get_codex_readout("wire", index._KIND) == (stamp, raw)

    def unavailable(*args):
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(store, "get_codex_readout", unavailable)
    assert _read(path, store, "b") == expected


def test_seek_distinguishes_realpath_from_legacy_steer_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "_STRIDE", 1)
    path = tmp_path / "r.jsonl"
    alias = tmp_path / "alias.jsonl"
    path.write_bytes(_event("task_started", turn_id="native") + _user("a")
                     + _event("user_message", message="steer without item id"))
    alias.symlink_to(path)
    store = HistoryIndexStore(tmp_path / "state")
    _read(path, store, "a")
    steer, _ = stream._history_boundary_records(str(alias), use_turns=True)
    assert _read(alias, store, steer.cursor).end_offset == steer.offset > 0


@pytest.fixture
def growing(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "_STRIDE", 4096)
    monkeypatch.setattr(index, "_VERIFY_MIN_BYTES", 1024)
    monkeypatch.setattr(stream, "_REVERSE_HISTORY_CHUNK_BYTES", 2048)
    monkeypatch.setattr(os, "process_cpu_count", lambda: 4)
    profile = HistoryReadProfile(parallel_codex_verify=True)
    token = history_profile.set(profile)
    try:
        path = tmp_path / "large.jsonl"
        path.write_bytes(b"".join(_turn(i, f"u{i:04}") for i in range(800)))
        yield path, HistoryIndexStore(tmp_path / "state"), profile
    finally:
        history_profile.reset(token)


def _compare(path, store, cursor):
    page = _read(path, store, cursor)
    assert page == stream.codex_history_window_info(str(path), before=cursor, limit=2)
    return page


def test_append_checks_only_skipped_bytes_then_persists_new_cut(growing, tmp_path):
    path, store, profile = growing
    _read(path, store, "missing")
    initial = path.stat().st_size
    for i, cursor in enumerate(("u0400", "u0390", "u0200")):
        with path.open("ab") as out:
            out.write(_turn(800 + i, f"first{i}", f"steer{i}"))
        profile.codex_verified_bytes = 0
        page = _compare(path, HistoryIndexStore(tmp_path / "state"), cursor)
        assert 0 < profile.codex_verified_bytes < initial
        if i == 0:
            assert abs(initial - page.end_offset - profile.codex_verified_bytes) < 8192
        assert store.get_codex_readout("wire", index._KIND)[0] == (
            HistorySourceFingerprint.capture(path).token)
        profile.codex_verified_bytes = 0
        for key in (f"steer{i}", f"task-{800 + i}", cursor):
            _compare(path, store, key)
        assert not profile.codex_verified_bytes


def test_append_rechecks_unterminated_tail_and_prefers_newest_duplicate(growing):
    path, store, profile = growing
    new = _user("u0008")
    with path.open("ab") as out:
        out.write(_event("task_started", turn_id="active") + _user("new") + new[:-8])
    old = _read(path, store, "u0008")
    with path.open("ab") as out:
        out.write(new[-8:])
        out.write(_turn(801))  # no terminal, continues the active task
    latest = _compare(path, store, "u0008")
    assert latest.end_offset > old.end_offset and not profile.codex_verified_bytes
    _compare(path, store, "u0006")
    assert profile.codex_verified_bytes > 0
    assert _compare(path, store, "u0008") == latest
    assert _compare(path, store, "task-801").end_offset == 0


@pytest.mark.parametrize("row", [320, 520])
def test_append_and_same_length_interior_rewrite_cannot_hide_duplicate(growing, row):
    path, store, profile = growing
    _read(path, store, "missing")
    original = path.read_bytes()
    pos = original.index(f'"u{row:04}"'.encode())
    assert 65536 < pos < len(original) - 65536
    with path.open("r+b") as out:
        out.seek(pos)
        out.write(b'"u0005"')
        out.seek(0, os.SEEK_END)
        out.write(_turn(800, "new"))
    page = _compare(path, store, "u0005")
    assert page.end_offset == original.index(_turn(row, f"u{row:04}"))
    assert profile.codex_verified_bytes == 0


@pytest.mark.parametrize("fallback", ["tail_cap", "alias", "replaced", "read_error", "no_coverage"])
def test_append_falls_back_to_original_scan(growing, monkeypatch, fallback):
    path, store, profile = growing
    profile.parallel_codex_verify = fallback != "no_coverage"
    _read(path, store, "missing")
    profile.parallel_codex_verify = True
    with path.open("ab") as out:
        out.write(_turn(800, "new"))
    if fallback == "tail_cap":
        monkeypatch.setattr(index, "_MAX_TAIL", 1024)
    elif fallback == "alias":
        alias = path.with_name("alias.jsonl")
        alias.symlink_to(path)
        path = alias
    elif fallback == "replaced":
        other = path.with_name("other.jsonl")
        other.write_bytes(path.read_bytes())
        other.replace(path)
    elif fallback == "read_error":
        def missing(*args):
            raise OSError("unavailable for verification")
        monkeypatch.setattr(index, "rollout_open", missing)
    _compare(path, store, "u0004")
    assert not profile.codex_verified_bytes
    assert store.get_codex_readout("wire", index._KIND)[0] == HistorySourceFingerprint.capture(path).token


def test_missing_newline_before_unchanged_chunk_is_not_a_task_cut(tmp_path):
    import hashlib

    path = tmp_path / "r.jsonl"
    data = _turn(2, "b")
    chunks = index._CHUNK.pack(len(data), hashlib.sha256(data).digest())
    path.write_bytes(b"{}\n" + data)
    assert index._verified_chunks(str(path), chunks, path.stat().st_size, 3, None) == chunks
    path.write_bytes(b"{} " + data)
    assert index._verified_chunks(str(path), chunks, path.stat().st_size, 3, None) is None


@pytest.mark.parametrize("reason", ["few_cpus", "reserved", "busy", "no_worker"])
def test_no_helper_still_builds_exact_snapshot_and_rechecks_existing_hashes(
        growing, monkeypatch, reason):
    path, store, profile = growing
    _read(path, store, "missing")
    with path.open("ab") as out:
        out.write(_turn(800, "new"))

    def unavailable(*args, **kwargs):
        assert reason == "no_worker"
        raise RuntimeError("no worker")

    monkeypatch.setattr(index.ThreadPoolExecutor, "submit", unavailable)
    if reason == "few_cpus":
        monkeypatch.setattr(os, "process_cpu_count", lambda: 2)
    elif reason == "reserved":
        assert VERIFY_HELPER.acquire(blocking=False)
    elif reason == "busy":
        profile.parallel_codex_verify = False
    try:
        _compare(path, store, "u0025")
        assert profile.codex_verified_bytes
        store.invalidate_session("wire")
        _compare(path, store, "u0001")
        assert store.has_codex_readout("wire", index._KIND)
    finally:
        if reason == "reserved":
            VERIFY_HELPER.release()


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "background", "prefetch", "before", "expected"), [
    ("performance", False, False, "old", True),
    ("performance", False, False, None, False),
    ("performance", True, False, "old", False),
    ("performance", False, True, "old", False),
    ("balanced", False, False, "old", False),
    ("low_memory", False, False, "old", False),
])
async def test_codex_helper_is_reserved_for_interactive_older_reads(
        mode, background, prefetch, before, expected):
    from cc_remote.wrapper.resource_profiles import RESOURCE_PROFILES

    machine, _ = _mk_machine()
    machine._apply_resource_budget(RESOURCE_PROFILES[mode])
    profile = HistoryReadProfile(background=background, prefetch=prefetch)
    token = history_profile.set(profile)

    async def inspect():
        assert not profile.parallel_claude_verify
        return profile.parallel_codex_verify

    try:
        assert await machine._run_history_page("codex", "wire", before, inspect) is expected
    finally:
        history_profile.reset(token)


def test_seek_keeps_original_chunk_alignment(tmp_path, monkeypatch):
    # Every regular-sized record starts with a task and a user. Restarting
    # the chunk grid at a task would force an extra file lookup per chunk.
    unit = 1024
    turn = (_event("task_started", turn_id="a") + _event("user_message", message="a")
            + _event("task_complete", turn_id="a"))
    data = (turn + b" " * (unit - len(turn) - 1) + b"\n") * 16 + b"{}\n" * 50
    path = tmp_path / "r.jsonl"
    path.write_bytes(data)
    monkeypatch.setattr(stream, "_REVERSE_HISTORY_CHUNK_BYTES", 2 * unit)
    monkeypatch.setattr(stream, "_previous_jsonl_record_offset",
                        lambda *_: pytest.fail("unnecessary file lookup"))
    keys = [b.cursor for b in stream._history_boundary_records(
        str(path), use_turns=True, end_offset=12 * unit)]
    assert keys == ["a"] * 12


def test_head_and_legacy_rollouts_do_not_create_seek_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "_STRIDE", 1)
    path = tmp_path / "r.jsonl"
    store = HistoryIndexStore(tmp_path / "state")
    path.write_bytes(_turn(1, "a") + _turn(2, "b"))
    _read(path, store, None)
    path.write_bytes(_user("a") + _user("b"))
    assert _read(path, store, "b") == stream.codex_history_window_info(
        str(path), before="b", limit=2)
    assert not store.has_codex_readout("wire", index._KIND)


@pytest.mark.asyncio
async def test_wrapper_seeks_only_after_a_stable_page(tmp_path, monkeypatch):
    path = tmp_path / "r.jsonl"
    early = b"".join(_turn(i, f"u-{i}") for i in range(16))
    with path.open("wb") as out:
        out.write(early)
        out.seek(33 * 1024 * 1024)
        out.write(b"\n" + _turn(16, "u-16"))
    state = tmp_path / "state"
    starts = []
    records = stream._reverse_jsonl_records

    def trace(*args, **kwargs):
        starts.append(kwargs.get("end_offset"))
        return records(*args, **kwargs)

    monkeypatch.setattr(stream, "_reverse_jsonl_records", trace)
    machine, _ = _mk_machine()
    ctx = _mk_ctx("wire", "wire")
    ctx.engine = "codex"
    machine.sessions[ctx.key] = ctx
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda sid: str(path))
    machine._history_index = HistoryIndexStore(state)
    first = await machine._build_history("wire", before="u-10", limit=2, detail="summary")
    assert [turn.id for turn in first.turns] == ["u-8", "u-9"]
    assert machine._history_index.has_codex_readout("wire", index._KIND)
    machine._history_index = HistoryIndexStore(state)
    starts.clear()
    second = await machine._build_history("wire", before="u-8", limit=2, detail="summary")
    assert [turn.id for turn in second.turns] == ["u-6", "u-7"]
    assert starts == [early.index(_turn(15, "u-15"))]

    # New ranges from a moving source must not be published on disk.
    from cc_remote.wrapper import machine as wrapper

    translate = wrapper.codex_translate_history

    def append_during_read(*args, **kwargs):
        with path.open("ab") as out:
            out.write(_turn(17, "u-17"))
        return translate(*args, **kwargs)

    machine._history_index.invalidate_session("wire")
    monkeypatch.setattr(wrapper, "codex_translate_history", append_during_read)
    moved = await machine._build_history("wire", before="u-7", limit=2, detail="summary")
    assert moved.authoritative is False
    assert not machine._history_index.has_codex_readout("wire", index._KIND)
