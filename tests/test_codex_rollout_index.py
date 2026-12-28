"""The optional Codex seek index may skip bytes, never choose a visible turn."""
import json
import os
import sqlite3

import pytest

from cc_remote.wrapper import codex_rollout_index as index
from cc_remote.wrapper import codex_stream as stream
from cc_remote.wrapper import rollout_io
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
    monkeypatch.setattr(index, "_MAX_BYTES", 156)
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
