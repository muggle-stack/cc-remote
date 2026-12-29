"""Exact prefix checks under append, rewrite, restart and competing readers."""
import asyncio
import hashlib
import os
import sqlite3
import threading

import pytest

from cc_remote.wrapper import claude_index, history_store, stream
from cc_remote.wrapper.history_metrics import HistoryReadProfile, history_profile
from cc_remote.wrapper.history_scheduler import HistoryScheduler
from cc_remote.wrapper.history_store import HistoryIndexStore
from cc_remote.wrapper.resource_profiles import RESOURCE_PROFILES
from tests.test_claude_queued_prompt_history import SID, record, write
from tests.test_multisession import _mk_ctx, _mk_machine


def _fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(history_store, "VERIFY_MIN_BYTES", 128 * 1024)
    monkeypatch.setattr(os, "process_cpu_count", lambda: 4)
    path = tmp_path / "chat.jsonl"
    rows = [record(f"u{i:02}", f"u{i-1:02}" if i else None, "user", "a" * 32768, i)
            for i in range(16)]
    write(path, rows)
    return path, rows


def _page(store, path, **kwargs):
    profile = HistoryReadProfile(parallel_claude_verify=True)
    token = history_profile.set(profile)
    try:
        page = stream.transcript_compact_history_page(
            SID, path=str(path), index_store=store, include_uncompacted=True, limit=4, **kwargs)
    finally:
        history_profile.reset(token)
    assert page and page.has_more
    return page, profile


def _checksum(store, path):
    with sqlite3.connect(store.path) as db:
        size, checksum = db.execute(
            "SELECT indexed_size, prefix_digest FROM claude_compact_sources").fetchone()
    assert size == path.stat().st_size
    assert checksum == hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("changed", [None, 4, 11])
@pytest.mark.parametrize("append", [False, True])
def test_verified_append_or_rewrite_in_either_half(tmp_path, monkeypatch, changed, append):
    path, rows = _fixture(tmp_path, monkeypatch)
    store = HistoryIndexStore(tmp_path / "state")
    _page(store, path)
    stamp = path.stat()
    if changed is not None:
        # Move an interior row onto a side branch without changing record length.
        rows[changed]["parentUuid"] = "u00"
    if append:
        rows.append(record("u16", "u15", "user", "tail", 16))
    write(path, rows)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    page, profile = _page(store, path)
    _checksum(store, path)
    reference, _ = _page(HistoryIndexStore(tmp_path / "reference"), path)
    assert page == reference
    assert profile.claude_verified_bytes == stamp.st_size
    expected = path.stat().st_size if changed is not None else path.stat().st_size - stamp.st_size
    assert profile.claude_index_bytes == expected


@pytest.mark.skipif(not hasattr(os, "pread"), reason="requires positioned reads")
def test_reopen_serial_seed_then_one_parallel_pass_for_old_and_new_pages(tmp_path, monkeypatch):
    path, rows = _fixture(tmp_path, monkeypatch)
    _page(HistoryIndexStore(tmp_path / "state"), path)
    store = HistoryIndexStore(tmp_path / "state")
    threads = []
    original = claude_index._finish_prefix

    def finish(*args):
        threads.append(threading.get_ident())
        return original(*args)

    monkeypatch.setattr(claude_index, "_finish_prefix", finish)
    for i in (16, 17):
        size = path.stat().st_size
        rows.append(record(f"u{i}", f"u{i-1}", "user", "tail", i))
        write(path, rows)
        old, first = _page(store, path, snapshot_size=size)
        new, second = _page(store, path)
        assert old.messages[-1].uuid == f"u{i-1}" and new.messages[-1].uuid == f"u{i}"
        assert first.claude_verified_bytes == size and second.claude_verified_bytes == 0
        _checksum(store, path)
    assert len(threads) == 2
    assert threads[0] == threading.get_ident() and threads[1] != threads[0]


@pytest.mark.skipif(not hasattr(os, "pread"), reason="requires positioned reads")
def test_positioned_reads_handle_short_reads_and_release_worker_on_failure(tmp_path, monkeypatch):
    data = b"abcdef" * 101
    path = tmp_path / "source"
    path.write_bytes(data)
    middle = (300, hashlib.sha256(data[:300]))
    pread = os.pread
    fail = True

    def short(fd, n, offset):
        return b"" if fail else pread(fd, min(n, 7), offset)

    monkeypatch.setattr(claude_index.os, "pread", short)
    with path.open("rb") as f:
        with pytest.raises(OSError, match="shortened"):
            claude_index.verify_large_prefix(f, len(data), middle)
        fail = False
        assert claude_index._VERIFY_HELPER.acquire(blocking=False)
        try:
            result, _ = claude_index.verify_large_prefix(f, len(data), middle)
            assert result.digest() == hashlib.sha256(data).digest()
        finally:
            claude_index._VERIFY_HELPER.release()
        result, _ = claude_index.verify_large_prefix(f, len(data), middle)
        assert result.digest() == hashlib.sha256(data).digest()


@pytest.mark.parametrize("fallback", ["few_cpus", "no_pread", "no_worker"])
def test_append_still_checks_every_byte_without_a_helper(tmp_path, monkeypatch, fallback):
    path, rows = _fixture(tmp_path, monkeypatch)
    store = HistoryIndexStore(tmp_path / "state")
    _page(store, path)
    before = path.stat().st_size
    attempted = []

    def unavailable(*args, **kwargs):
        attempted.append(True)
        raise RuntimeError("worker unavailable")

    monkeypatch.setattr(claude_index.ThreadPoolExecutor, "submit", unavailable)
    if fallback == "few_cpus":
        monkeypatch.setattr(os, "process_cpu_count", lambda: 2)
    elif fallback == "no_pread":
        monkeypatch.delattr(os, "pread", raising=False)
    rows[11]["parentUuid"] = "u00"
    rows.append(record("u16", "u15", "user", "tail", 16))
    write(path, rows)
    page, profile = _page(store, path)
    assert attempted == ([True] if fallback == "no_worker" and hasattr(os, "pread") else [])
    assert page.messages[-1].uuid == "u16"
    assert profile.claude_verified_bytes == before
    assert profile.claude_index_bytes == path.stat().st_size
    _checksum(store, path)


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "background", "prefetch", "capacity", "expected"), [
    ("performance", False, False, 4, True),
    ("performance", True, False, 4, False),
    ("performance", False, True, 4, False),
    ("performance", False, False, 1, False),
    ("balanced", False, False, 4, False),
    ("low_memory", False, False, 4, False),
])
async def test_only_uncontended_interactive_requests_can_parallelize(
        mode, background, prefetch, capacity, expected):
    machine, _ = _mk_machine()
    machine._apply_resource_budget(RESOURCE_PROFILES[mode])
    machine._history_scheduler = HistoryScheduler(capacity=capacity)
    profile = HistoryReadProfile(background=background, prefetch=prefetch)
    token = history_profile.set(profile)

    async def inspect():
        return history_profile.get().parallel_claude_verify

    try:
        assert await machine._run_history_page("claude", SID, None, inspect) is expected
        if expected:
            started, finish = asyncio.Event(), asyncio.Event()

            async def competing():
                started.set()
                await finish.wait()

            task = asyncio.create_task(machine._history_scheduler.run("codex", "other", competing))
            try:
                await asyncio.wait_for(started.wait(), 2)
                assert not await machine._run_history_page("claude", SID, None, inspect)
            finally:
                finish.set()
                await task
    finally:
        history_profile.reset(token)


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(os, "pread"), reason="requires positioned reads")
async def test_cached_first_paint_allows_one_authoritative_parallel_refresh(tmp_path, monkeypatch):
    path, rows = _fixture(tmp_path, monkeypatch)
    machine, transport = _mk_machine()
    machine._apply_resource_budget(RESOURCE_PROFILES["performance"])
    ctx = _mk_ctx(SID, SID)
    ctx.engine = "claude"
    machine.sessions[SID] = ctx
    machine._watch[SID] = dict(path=str(path), engine="claude", external=False, size=path.stat().st_size)
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: str(path))
    monkeypatch.setattr(machine, "HISTORY_DIRECT_READ_BYTES", 1)

    async def no_watch(*args, **kwargs):
        pass

    monkeypatch.setattr(machine, "_watch_session", no_watch)
    args = dict(before=None, limit=4, cwd=ctx.cwd, detail="summary")
    initial = await machine._build_requested_history(SID, **args)
    assert initial.authoritative
    rows.append(record("u16", "u15", "user", "tail", 16))
    write(path, rows)
    machine._watch[SID]["size"] = path.stat().st_size
    checks = []
    verify = history_store.verify_large_prefix

    def capture(source, size, checkpoint):
        p = history_profile.get()
        checks.append((p.background, p.visible_refresh, checkpoint is not None))
        return verify(source, size, checkpoint)

    monkeypatch.setattr(history_store, "verify_large_prefix", capture)
    stale = await machine._build_requested_history(SID, **args)
    assert not stale.authoritative and stale.turns[-1].id == "u15"
    await asyncio.gather(*machine._history_refresh_tasks.values())
    fresh = [m for m in transport.sent if m.type == "history" and m.authoritative]
    assert fresh and fresh[-1].turns[-1].id == "u16"
    assert checks == [(True, True, True)]
