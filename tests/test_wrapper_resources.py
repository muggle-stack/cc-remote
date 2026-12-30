"""Read arbitration and local resource counters, without starting any native CLI."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cc_remote.protocol import CommandAck, Delta, GetHistory, GetTurnNavigation, History, Ping, Pong, Takeover
from cc_remote.wrapper import antigravity_runtime, resource_metrics
from cc_remote.wrapper.history_scheduler import HistoryReadBusy, HistoryScheduler
from tests.test_multisession import _mk_ctx, _mk_machine


@pytest.mark.asyncio
async def test_busy_session_does_not_own_both_claude_readers_or_heartbeat():
    machine, transport = _mk_machine()
    ctx = _mk_ctx("a")
    machine.sessions["a"] = ctx
    machine.focused_sid = "a"
    first, release = asyncio.Event(), asyncio.Event()
    seen = []

    async def build(sid, before, *_args, **_kwargs):
        seen.append((sid, before))
        if sid == "a":
            first.set()
            await release.wait()
        return History(session_id=sid, revision="v")

    machine._build_history_source = build
    async with ctx.emit_lock:
        one = asyncio.create_task(machine._build_history("a", before="one"))
        await asyncio.wait_for(first.wait(), 1)
        two = asyncio.create_task(machine._build_history("a", before="two"))
        try:
            await machine._dispatch_incoming_command(Ping(n=12))
            await asyncio.wait_for(machine._command_scheduler.drain(), 1)
            await asyncio.wait_for(machine._build_history("b"), 1)
            assert seen == [("a", "one"), ("b", None)]
            assert len(transport.sent) == 1
            pong, = transport.sent
            assert isinstance(pong, Pong) and pong.sid == "a" and pong.n == 12
            assert pong.seq is None and ctx.seq == ctx.buffer.tail_seq == 0
        finally:
            release.set()
    await asyncio.gather(one, two)
    assert seen[-1] == ("a", "two")
    assert machine._resource_snapshot()["commands"]["dispatched"] == 1


@pytest.mark.asyncio
async def test_heartbeat_keeps_private_sidechat_routing():
    machine, transport = _mk_machine()
    ctx = _mk_ctx("btw-private")
    ctx.btw = True
    ctx.owner_client_id = "only-me"
    machine.sessions[ctx.key] = ctx
    machine.focused_sid = ctx.key
    await machine._emit_focused(Pong(n=1))
    assert transport.sent[0].owner_id == "only-me"
    ctx.owner_client_id = None
    await machine._emit_focused(Pong(n=2))
    assert len(transport.sent) == 1


@pytest.mark.asyncio
async def test_all_four_native_page_paths_share_budget(monkeypatch):
    machine, _ = _mk_machine()
    machine._history_scheduler = scheduler = HistoryScheduler(capacity=1)
    machine._watch_session = AsyncMock()
    machine._watch["cx"] = {"engine": "codex"}
    machine._build_official_codex_history = AsyncMock(
        return_value=History(session_id="cx", revision="v"))
    machine._dsh.client = SimpleNamespace(history_snapshot=AsyncMock(return_value={}))
    native = SimpleNamespace(transcript=SimpleNamespace(total_bytes=7))
    monkeypatch.setattr(antigravity_runtime, "read_native_history", lambda *_: native)
    first, release = asyncio.Event(), asyncio.Event()

    async def build(*args, **kwargs):
        first.set()
        await release.wait()
        return History(session_id="cl", revision="v")

    machine._build_history_source = build
    page = asyncio.create_task(machine._build_history("cl"))
    await asyncio.wait_for(first.wait(), 1)
    others = asyncio.gather(
        machine._read_requested_history("cx", before="older", limit=4, cwd=None, detail="summary"),
        machine._dsh._read_snapshot("dsh", max_messages=12),
        machine._antigravity.history_source("agy@agent"),
    )
    await asyncio.sleep(0)
    assert scheduler.snapshot()["active"] == 1 and scheduler.snapshot()["waiting"] == 3
    assert not others.done()
    release.set()
    await page
    cx, dsh, gemini = await asyncio.wait_for(others, 2)
    assert cx.session_id == "cx" and dsh == {} and gemini == (native, None)
    for name in ("claude", "codex", "dsh", "antigravity"):
        assert scheduler.snapshot()[name + "_reads"] == 1
    assert scheduler.snapshot()["active"] == scheduler.snapshot()["waiting"] == 0


@pytest.mark.asyncio
async def test_background_work_yields_and_cancelled_read_retains_permit():
    scheduler = HistoryScheduler(capacity=1, max_background=1)
    started, release = asyncio.Event(), asyncio.Event()
    order = []

    async def slow():
        started.set()
        await release.wait()

    async def record(label):
        order.append(label)

    worker = asyncio.create_task(scheduler.run("claude", "a", slow))
    await asyncio.wait_for(started.wait(), 1)
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    assert scheduler.snapshot()["active"] == 1
    low = asyncio.create_task(scheduler.run(
        "codex", "b", lambda: record("refresh"), background=True))
    high = asyncio.create_task(scheduler.run("dsh", "c", lambda: record("first paint")))
    cancelled = asyncio.create_task(scheduler.run("claude", "d", lambda: record("cancelled")))
    await asyncio.sleep(0)
    assert not scheduler.can_prefetch()
    with pytest.raises(HistoryReadBusy):
        await scheduler.run("claude", "e", lambda: record("overflow"), background=True)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert scheduler.snapshot()["waiting"] == 2
    release.set()
    await asyncio.wait_for(asyncio.gather(high, low), 1)
    assert order == ["first paint", "refresh"]
    assert scheduler.can_prefetch()


@pytest.mark.asyncio
async def test_full_queue_is_a_correlated_error_and_does_not_block_free_slots():
    machine, transport = _mk_machine()
    machine._history_scheduler = scheduler = HistoryScheduler(capacity=2, max_waiting=1)
    machine._watch_session = AsyncMock()
    started, release = asyncio.Event(), asyncio.Event()

    async def slow():
        started.set()
        await release.wait()

    first = asyncio.create_task(scheduler.run("claude", "busy", slow))
    await asyncio.wait_for(started.wait(), 1)
    queued = asyncio.create_task(scheduler.run("claude", "busy", slow))
    await asyncio.sleep(0)
    await machine._process_command(GetHistory(
        session_id="busy", detail="summary", before="marker", limit=4,
        client_id="phone", cmd_id="retry"))
    page, ack = transport.sent
    assert isinstance(page, History) and not page.authoritative and page.error
    assert page.before == "marker" and page.detail == "summary"
    assert isinstance(ack, CommandAck) and ack.cmd_id == "retry" and page.to == ack.to == "phone"
    await asyncio.wait_for(scheduler.run("claude", "free", AsyncMock()), 1)
    await scheduler.close()
    assert all(isinstance(v, asyncio.CancelledError)
               for v in await asyncio.gather(first, queued, return_exceptions=True))
    assert scheduler.snapshot()["active"] == scheduler.snapshot()["waiting"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex", "dsh", "antigravity"])
@pytest.mark.parametrize("mode", ["index", "page", "archive"])
async def test_navigation_rejects_a_full_background_queue(engine, mode, monkeypatch):
    machine, transport = _mk_machine()
    scheduler = machine._history_scheduler = HistoryScheduler(max_background=1)
    sid = {"dsh": "dsh@session", "antigravity": "agy@agent"}.get(engine, "session")
    machine._watch[sid] = {"engine": engine, "cwd": str(machine.cfg.state_dir)}
    machine._watch_session = AsyncMock()
    machine._refresh_codex_history_path = AsyncMock()
    machine._history_page_source = AsyncMock(return_value=None)
    machine._codex_rollout_for_wire = lambda _: None
    machine._build_history_source = machine._build_official_codex_history = AsyncMock()
    machine._dsh.connection = AsyncMock()
    machine._dsh.client = SimpleNamespace(history_baseline=AsyncMock(), history_snapshot=AsyncMock())
    native = Mock()
    monkeypatch.setattr(antigravity_runtime, "read_native_history", native)
    cmd = GetTurnNavigation(
        session_id=sid, revision=machine._history_revision(sid), client_id="phone",
        request_id="nav", before="dsh-seq-2", limit=4 if mode == "page" else None,
        archive=mode == "archive",
    )

    async def rejected():
        assert scheduler.snapshot()["background_waiting"] == 1
        busy = scheduler.snapshot().get("busy", 0)
        await asyncio.wait_for(machine._handle_get_turn_navigation(cmd), 1)
        response, = transport.sent
        transport.sent.clear()
        assert response.status == "error" and response.to == "phone" and response.request_id == "nav"
        assert scheduler.snapshot()["busy"] == busy + 1
        assert scheduler.snapshot().get("backpressure", 0) == 0

    # Only the background queue is full. A foreground read can still start.
    release = asyncio.Event()
    active = asyncio.create_task(scheduler.run("claude", "active", release.wait, background=True))
    queued = asyncio.create_task(scheduler.run("codex", "queued", AsyncMock(), background=True))
    await asyncio.sleep(0)
    try:
        await rejected()
        if engine == "codex" and mode == "archive":
            # Exercise native navigation as well as its paged fallback.
            machine._codex_rollout_for_wire = lambda _: "rollout.jsonl"
            machine._codex_history.navigation_archive = AsyncMock()
            await rejected()
            machine._codex_history.navigation_archive.assert_not_called()
        machine._build_history_source.assert_not_called()
        machine._dsh.client.history_baseline.assert_not_called()
        machine._dsh.client.history_snapshot.assert_not_called()
        native.assert_not_called()
        machine._watch["foreground"] = {"engine": "claude"}
        machine._build_history_source.return_value = History(
            session_id="foreground", revision=machine._history_revision("foreground"))
        await asyncio.wait_for(machine._handle_get_history(GetHistory(
            session_id="foreground", client_id="phone", detail="summary", limit=4)), 1)
        assert transport.sent[-1].authoritative and not transport.sent[-1].error
    finally:
        await machine._history_navigation.close()
        release.set()
        await asyncio.gather(active, queued)


@pytest.mark.asyncio
async def test_shared_page_survives_waiter_cancellation_but_never_crosses_scope():
    machine, _ = _mk_machine()
    ctx = machine.sessions["s"] = _mk_ctx("s")
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def build(sid, **kwargs):
        calls.append(sid)
        entered.set()
        await release.wait()
        return History(session_id=sid, revision="v")

    machine._build_requested_history = build

    def request(client, owner="shared"):
        cmd = GetHistory(session_id="s", client_id=client, owner_id=owner)
        return asyncio.create_task(machine._history_page_singleflight(cmd, "s"))

    phone = request("phone")
    await asyncio.wait_for(entered.wait(), 1)
    desktop = request("desktop")
    await asyncio.sleep(0)
    phone.cancel()
    with pytest.raises(asyncio.CancelledError):
        await phone
    different_owner = request("other", owner="another")
    machine._bump_history_revision("s")
    new_revision = request("desktop")
    await asyncio.sleep(0)
    ctx.next_seq()
    new_live = request("desktop")
    release.set()
    await asyncio.gather(desktop, different_owner, new_revision, new_live)
    assert len(calls) == 4
    assert machine._resource_snapshot()["totals"]["page_joins"] == 1
    assert not machine._history_page_tasks


def test_telemetry_is_aggregate_and_never_detaches_a_session():
    machine, _ = _mk_machine()
    for index, sdk in enumerate((SimpleNamespace(), SimpleNamespace(service_metadata={"key": "private"}),
                                 SimpleNamespace(is_claude_broker=True), SimpleNamespace(using_daemon_proxy=True))):
        key = f"private-sid-{index}"
        ctx = machine.sessions[key] = _mk_ctx(key)
        ctx.sdk = sdk
        ctx.engine = "codex" if index == 3 else "claude"
    ctx.buffer.append(Delta(message_id="private-id", text="private-text", seq=1))
    machine.focused_sid = ctx.key
    sample = machine._resource_snapshot()
    assert "private" not in json.dumps(sample)
    assert sample["sessions"]["ring_wire_bytes"] == ctx.buffer.retained_bytes > 0
    assert sample["sessions"]["owners"] == {
        "claude_sdk": 1, "claude_service": 1, "claude_broker": 1, "codex_proxy": 1}
    assert sample["sessions"]["capacity"] == {"focused": 1, "capacity_candidate": 3}
    assert len(machine.sessions) == 4


def test_memory_sample_excludes_unrelated_processes_and_unavailable_limits(tmp_path):
    counts = resource_metrics._tree_memory(
        "3 1 100\n4 3 50\n5 4 10\n6 1 20\n7 3 30\n", 3, sampler=7)
    assert counts == {"rss_bytes": 102400, "tree_rss_bytes": 163840, "descendants": 2}
    assert not resource_metrics._tree_memory("", 3)
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self/cgroup").write_text("0::/container\n")
    (proc / "meminfo").write_text("MemAvailable: 1024 kB\n")
    group = tmp_path / "container"
    group.mkdir()
    (group / "memory.current").write_text("2048\n")
    (group / "memory.max").write_text("max\n")
    assert resource_metrics._linux_memory(proc, tmp_path) == {
        "available_bytes": 1024**2, "cgroup_bytes": 2048, "cgroup_limit_bytes": None}
    (group / "memory.max").write_text("4096")
    assert resource_metrics._linux_memory(proc, tmp_path)["cgroup_limit_bytes"] == 4096


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["first", "running", "cursor", "page"])
async def test_busy_claude_history_preserves_alias_revision_and_detail_cursor(case, tmp_path):
    from cc_remote.protocol import GetTurnDetail, TurnDetail
    from tests.test_claude_queued_prompt_history import SID, record, response, write

    machine, transport = _mk_machine()
    path = tmp_path / f"{SID}.jsonl"
    write(path, [record("u", None, "user", "start", 0), response("a", "u", "yes", 1, "end_turn")])
    machine._watch_session = AsyncMock()
    machine._watch[SID] = dict(engine="claude", size=path.stat().st_size, path=str(path))
    machine._claude_transcript_path_for_wire = lambda *_a, **_k: str(path)
    machine._claude_transcript_path = lambda *_a, **_k: str(path)
    machine._remember_session_alias("tmp-old", SID, str(tmp_path), engine="claude")
    revision = machine._bump_history_revision(SID)
    if case == "running":
        ctx = machine.sessions[SID] = _mk_ctx(SID, SID)
        ctx.state = "running"
    machine._history_scheduler = scheduler = HistoryScheduler(capacity=1, max_waiting=0)
    params = dict(session_id="tmp-old", client_id="phone", cmd_id="retry")
    before = {"cursor": "cl1.older", "running": "older"}.get(case)
    cmd = (GetHistory(**params, detail="summary", limit=4) if case == "page"
           else GetTurnDetail(**params, turn_id="u", before=before))
    release = asyncio.Event()
    blocker = asyncio.create_task(scheduler.run("claude", "other", release.wait))
    await asyncio.sleep(0)
    try:
        await asyncio.wait_for(machine._process_command(cmd), 2)
    finally:
        release.set()
        await blocker
    result, ack = transport.sent
    assert isinstance(result, History if case == "page" else TurnDetail)
    assert result.error == str(HistoryReadBusy()) and not result.authoritative
    assert result.sid == result.session_id == SID and result.revision == revision
    assert result.before == before and not getattr(result, "reset_required", False)
    assert result.to == ack.to == "phone" and ack.cmd_id == "retry"


@pytest.mark.asyncio
async def test_overflow_refresh_coalesces_and_recovers_when_background_capacity_returns():
    machine, transport = _mk_machine()
    machine._history_scheduler = scheduler = HistoryScheduler(capacity=1, max_background=1)
    started, release = asyncio.Event(), asyncio.Event()

    async def build(sid, *args, **kwargs):
        started.set()
        await release.wait()
        return History(session_id=sid, revision=machine._history_revision(sid))

    machine._build_history_source = build

    def refresh(sid):
        machine._schedule_history_refresh(sid, before=None, limit=4, cwd=None, detail="summary")

    refresh("active")
    await asyncio.wait_for(started.wait(), 1)
    refresh("waiting")
    refresh("overflow")
    refresh("overflow")
    tasks = list(machine._history_refresh_tasks.values())
    await asyncio.sleep(0)
    assert scheduler.snapshot()["backpressure"] == 1
    release.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 2)
    assert sorted(msg.sid for msg in transport.sent) == ["active", "overflow", "waiting"]
    assert not machine._history_refresh_dirty and not machine._history_refresh_tasks
    assert scheduler.snapshot()["active"] == scheduler.snapshot()["waiting"] == 0


@pytest.mark.asyncio
async def test_claude_preloads_count_against_engine_limit_without_blocking_other_engines():
    machine, _ = _mk_machine()
    seen, both, release = [], asyncio.Event(), asyncio.Event()

    async def preload(ctx, sid):
        seen.append(sid)
        if len(seen) == 2:
            both.set()
        await release.wait()

    machine._preload_claude_history = preload
    machine._build_history_source = AsyncMock(return_value=History(session_id="c", revision="v"))
    preloads = asyncio.gather(*(machine._load_history(_mk_ctx(i, i), i) for i in ["a", "b"]))
    await asyncio.wait_for(both.wait(), 1)
    page = asyncio.create_task(machine._build_history("c"))
    try:
        await asyncio.sleep(0)
        stats = machine._history_scheduler.snapshot()
        assert (stats["active"], stats["waiting"]) == (2, 1)
        assert not machine._history_scheduler.can_prefetch()
        machine._build_history_source.assert_not_awaited()
        await asyncio.wait_for(machine._history_scheduler.run("codex", "d", AsyncMock()), 1)
    finally:
        release.set()
        await asyncio.gather(preloads, page)
    assert machine._history_scheduler.snapshot()["claude_reads"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("done,changed", [(True, False), (False, False), (True, True)])
async def test_older_summary_shares_only_completed_turns_across_live_deltas(tmp_path, done, changed):
    from cc_remote.protocol import ConversationTurn

    machine, _ = _mk_machine()
    ctx = machine.sessions["s"] = _mk_ctx("s")
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(b"first")
    machine._watch_session = AsyncMock()
    machine._claude_transcript_path = lambda *_: str(path)
    entered, release = asyncio.Event(), asyncio.Event()
    revision = machine._history_revision("s")
    builds = []

    async def build(sid, **kwargs):
        seq = ctx.seq
        builds.append(seq)
        entered.set()
        await release.wait()
        return History(session_id=sid, revision=revision, before="older", live_seq=seq,
                       detail="summary", turns=[ConversationTurn(id="first", done=done)])

    machine._read_requested_history = build

    def request(client):
        cmd = GetHistory(session_id="s", detail="summary", before="older", limit=4,
                         client_id=client, owner_id="shared")
        return asyncio.create_task(machine._history_page_singleflight(cmd, "s"))

    first = request("desktop")
    await asyncio.wait_for(entered.wait(), 1)
    ctx.next_seq()
    if changed:
        path.write_bytes(b"other")
    second = request("phone")
    await asyncio.sleep(0)
    release.set()
    desktop, phone = await asyncio.wait_for(asyncio.gather(first, second), 2)
    shared = done and not changed
    assert builds == ([0] if shared else [0, 1])
    assert desktop.live_seq == 0 and phone.live_seq == 1
    assert machine._resource_counts["page_joins"] == int(shared)


@pytest.mark.asyncio
async def test_saved_head_cursor_seed_and_codex_image_reads_are_admitted_before_io(tmp_path):
    from cc_remote.protocol import GetHistoryImage

    machine, transport = _mk_machine()
    machine._watch_session = AsyncMock()
    machine._history_scheduler = sch = HistoryScheduler(capacity=1, max_waiting=0)
    path = tmp_path / "rollout.jsonl"
    path.write_bytes(b"{}\n")
    machine._watch["s"] = dict(path=str(path), engine="codex", saved_head_cursor="older")
    machine._codex_rollout_for_wire = lambda *_a: str(path)
    machine._codex_history_client_message_ids = lambda *_a: SimpleNamespace(native_messages={}, segments={})
    machine._codex_history = SimpleNamespace(
        has_summary_cursor=lambda *_a: False, summary_page=AsyncMock(), turn_events=AsyncMock())
    machine._history_index = SimpleNamespace()
    machine._build_official_codex_history = AsyncMock(return_value=History(session_id="s", revision="v"))
    machine._supplement_codex_history_image_views = AsyncMock(return_value=[])

    def page():
        return machine._read_requested_history("s", before="older", limit=4, cwd=None, detail="summary")

    img = GetHistoryImage(session_id="s", turn_id="t", image_id="i", variant="thumbnail",
                          request_id="photo", client_id="phone")
    release = asyncio.Event()
    active = asyncio.create_task(sch.run("claude", "other", release.wait))
    await asyncio.sleep(0)
    try:
        with pytest.raises(HistoryReadBusy):
            await page()
        machine._codex_history.summary_page.assert_not_awaited()
        assert machine._watch["s"]["saved_head_cursor"] == "older"
        reply = await machine._handle_get_history_image(img)
        assert transport.sent == [reply] and reply.error == str(HistoryReadBusy())
        assert reply.request_id == "photo" and reply.to == "phone" and not reply.data
        machine._codex_history.turn_events.assert_not_awaited()
        machine._supplement_codex_history_image_views.assert_not_awaited()
    finally:
        release.set()
        await active
    await page()
    machine._codex_history.summary_page.assert_awaited_once()
    assert "saved_head_cursor" not in machine._watch["s"]
    assert sch.snapshot()["codex_reads"] == 1


@pytest.mark.asyncio
async def test_gemini_agent_dispatch_and_status_share_a_permit(monkeypatch):
    from cc_remote.protocol import GetAgentDetail
    from tests.test_claude_queued_prompt_history import SID

    machine, transport = _mk_machine()
    sch = machine._history_scheduler = HistoryScheduler(capacity=1, max_waiting=0)
    called = []

    def phase(name, answer):
        def read(*args, **kwargs):
            assert sch.snapshot()["active"] == 1
            called.append(name)
            return answer
        monkeypatch.setattr(antigravity_runtime, "read_native_subagent_" + name, read)

    phase("dispatches", {"agent": SimpleNamespace(child="child")})
    phase("detail", ([], "detail"))
    phase("statuses", {})
    cmd = GetAgentDetail(session_id="agy@" + SID, run_id="agy-subagent-1", client_id="phone",
                         request_id="detail", owner_id="me")
    release = asyncio.Event()
    active = asyncio.create_task(sch.run("codex", "other", release.wait))
    await asyncio.sleep(0)
    try:
        with pytest.raises(antigravity_runtime.AcpError) as exc:
            await machine._antigravity.handle_get_agent_detail(cmd)
        assert exc.value.code == "history_busy" and not called
    finally:
        release.set()
        await active
    await machine._antigravity.handle_get_agent_detail(cmd)
    assert called == ["dispatches", "detail", "statuses"]
    assert sch.snapshot()["antigravity_reads"] == 1
    assert transport.sent[-1].to == "phone" and transport.sent[-1].owner_id == "me"


def test_resource_sample_counts_index_and_dsh_agent_pages_without_reading_content(tmp_path, monkeypatch):
    path = tmp_path / "history-index.sqlite3"
    path.write_bytes(b"private")
    wal = tmp_path / "history-index.sqlite3-wal"
    wal.write_bytes(b"data")
    monkeypatch.setattr(resource_metrics, "_ps_path", lambda: None)
    sample = resource_metrics.host_snapshot(tmp_path, path)
    assert sample["history_index_bytes"] == 7 and sample["history_index_wal_bytes"] == 4
    assert sample["tree_rss_bytes"] is None and str(path) not in json.dumps(sample)
    wal.unlink()
    assert resource_metrics.host_snapshot(tmp_path, path)["history_index_wal_bytes"] is None
    machine, _ = _mk_machine()
    dsh = getattr(machine._dsh, "primary", machine._dsh)
    dsh.agent_pages[("private", "run", "marker")] = ([], {"sensitive": object()})
    counters = machine._resource_snapshot()
    assert counters["cache"]["dsh_agent_pages"] == 1 and "private" not in json.dumps(counters)


def test_ps_falls_back_to_absolute_executable(monkeypatch):
    monkeypatch.setattr(resource_metrics.os, "access", lambda path, _mode: path == "/usr/bin/ps")
    assert resource_metrics._ps_path() == "/usr/bin/ps"
    monkeypatch.setattr(resource_metrics.os, "access", lambda *_: False)
    monkeypatch.setattr(resource_metrics.shutil, "which", lambda _: "/nix/bin/ps")
    assert resource_metrics._ps_path() == "/nix/bin/ps"
    monkeypatch.setattr(resource_metrics.shutil, "which", lambda _: "./ps")
    assert resource_metrics._ps_path() is None


@pytest.mark.asyncio
async def test_cancelled_preload_does_not_publish_into_old_context():
    machine, _ = _mk_machine()
    ctx = _mk_ctx("s", "s")
    started, release = asyncio.Event(), asyncio.Event()

    async def read(*args):
        started.set()
        await release.wait()
        return [Delta(message_id="old", text="old")], None

    machine._preload_claude_history = read
    preload = asyncio.create_task(machine._load_history(ctx, "s"))
    await asyncio.wait_for(started.wait(), 1)
    preload.cancel()
    with pytest.raises(asyncio.CancelledError):
        await preload
    assert machine._history_scheduler.snapshot()["active"] == 1
    release.set()
    await asyncio.wait_for(machine._history_scheduler.run("claude", "s", AsyncMock()), 1)
    assert ctx.seq == ctx.buffer.tail_seq == 0


@pytest.mark.asyncio
async def test_image_delivery_never_occupies_reader_or_publishes_after_invalidation():
    from cc_remote.protocol import GetHistoryImage

    machine, transport = _mk_machine()
    machine._watch_session = AsyncMock()
    scheduler = machine._history_scheduler
    machine._watch["s"] = dict(engine="codex")

    async def read(cmd, sid, engine, revision, reply):
        assert scheduler.snapshot()["active"] == 1
        assert engine == "codex"
        machine._bump_history_revision(sid)
        return reply(data=b"obsolete")

    async def send(frame):
        assert scheduler.snapshot()["active"] == 0
        transport.sent.append(frame)

    machine._read_history_image = read
    transport.send = send
    cmd = GetHistoryImage(session_id="s", turn_id="t", image_id="i", variant="thumbnail",
                          request_id="photo", client_id="phone")
    res = await machine._handle_get_history_image(cmd)
    assert res.error and res.data is None and transport.sent == [res]
    cached = await machine._handle_get_history_image(cmd, publish=False)
    assert cached.error and cached.data is None and transport.sent == [res]


@pytest.mark.asyncio
async def test_refresh_backlog_is_bounded_and_obsolete_cursor_is_not_retried():
    machine, transport = _mk_machine()
    machine.HISTORY_REFRESH_LIMIT = 1
    sch = machine._history_scheduler = HistoryScheduler(capacity=1, max_background=0)
    machine._build_history_source = AsyncMock()

    def refresh(sid):
        machine._schedule_history_refresh(sid, before="old", limit=4, cwd=None, detail="summary")

    release = asyncio.Event()
    active = asyncio.create_task(sch.run("claude", "other", release.wait))
    await asyncio.sleep(0)
    try:
        refresh("s")
        await asyncio.sleep(0)
        refresh("s")
        refresh("other")
        assert len(machine._history_refresh_tasks) == len(machine._history_refresh_dirty) == 1
        assert machine._resource_counts["refresh_overflow"] == 1
        machine._bump_history_revision("s")
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(active, *machine._history_refresh_tasks.values()), 1)
    assert not machine._history_refresh_dirty and not machine._history_refresh_tasks
    machine._build_history_source.assert_not_awaited()
    assert not transport.sent


@pytest.mark.asyncio
async def test_refresh_pressure_does_not_repeat_async_preflight_or_count_rejections():
    machine, transport = _mk_machine()
    machine._history_scheduler = scheduler = HistoryScheduler(capacity=1, max_background=1)
    machine._refresh_codex_history_path = AsyncMock()
    machine._codex_terminal_snapshot = AsyncMock(return_value=[])
    machine._annotate_timed_history = AsyncMock(side_effect=lambda sid, page: page)
    release = asyncio.Event()

    async def visit(*args, **kwargs):
        await asyncio.sleep(0)  # Real catalog checks yield before scheduler admission.

    async def build(sid, **kwargs):
        await release.wait()
        await asyncio.sleep(0)
        return History(session_id=sid, revision=machine._history_revision(sid))

    machine._watch_session = AsyncMock(side_effect=visit)
    machine._build_official_codex_history = build
    for i in range(11):
        sid = f"codex-{i}"
        machine._watch[sid] = {"engine": "codex"}
        machine._schedule_history_refresh(sid, before=None, limit=4, cwd=None, detail="summary")
    try:
        async with asyncio.timeout(1):
            while scheduler.snapshot()["waiting"] != 1:
                await asyncio.sleep(0)
        with pytest.raises(HistoryReadBusy):
            await machine._build_requested_history(
                "codex-0", before=None, limit=4, cwd=None, detail="summary", _background=True,
                _prefetch=True)
        assert machine._resource_counts["pages"] == 0
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*machine._history_refresh_tasks.values()), 3)
    assert len({msg.sid for msg in transport.sent}) == 11
    assert machine._resource_counts["pages"] == 11
    assert machine._watch_session.await_count <= 2 * 12
    assert scheduler.snapshot()["busy"] == 1


@pytest.mark.asyncio
async def test_watch_pressure_keeps_ownership_available_and_replays_missed_heads(tmp_path):
    from tests.test_claude_external import HolderScan, _watch

    machine, transport = _mk_machine()
    machine._history_scheduler = scheduler = HistoryScheduler(capacity=1, max_waiting=0)
    machine._probe_claude_holders = AsyncMock(return_value=HolderScan({}, True))
    machine._watch_session = AsyncMock()
    for sid in ("first", "second"):
        path = tmp_path / f"{sid}.jsonl"
        path.write_bytes(b"")
        machine._watch[sid] = dict(_watch(path), scan_complete=False)
    ctx = machine.sessions["first"] = _mk_ctx("first", "first")
    machine._watch["first"].update(external=True, takeover_pending=True)

    async def build(sid, *args, **kwargs):
        assert not machine._codex_watch_lock.locked()
        return History(session_id=sid, revision=machine._history_revision(sid))

    machine._build_history_source = build
    machine._claude_plans = None
    release = asyncio.Event()
    reader = asyncio.create_task(scheduler.run("claude", ctx.key, release.wait))
    await asyncio.sleep(0)
    try:
        await asyncio.wait_for(machine._poll_watches_once(), 1)
        assert all(w["scan_complete"] for w in machine._watch.values())
        assert not await asyncio.wait_for(machine._prime_claude_ownership("second"), 1)
        assert not any(e.type == "takeover_state" for e in transport.sent)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(reader, *machine._history_refresh_tasks.values()), 2)
    assert sorted(m.sid for m in transport.sent if m.type == "history") == ["first", "second"]
    assert [m.type for m in transport.sent if m.sid == "first"][-2:] == ["history", "takeover_state"]


@pytest.mark.asyncio
async def test_broker_busy_mirror_cannot_fail_a_completed_turn(tmp_path, monkeypatch):
    from tests import test_claude_broker_machine as broker

    machine, transport = _mk_machine()
    machine._history_scheduler = scheduler = HistoryScheduler(capacity=1, max_waiting=0)
    sid = broker.SESSION_ID
    path = tmp_path / "session.jsonl"
    path.write_bytes(b"")
    ctx = machine.sessions[sid] = broker._broker_ctx(tmp_path, transcript=path, append_completion=True)
    ctx.state, ctx.active_msg_id = "running", "managed"
    monkeypatch.setattr(broker.machine_module, "transcript_path", lambda _: str(path))
    machine._watch_session = AsyncMock()
    machine._build_history_source = AsyncMock(return_value=History(
        session_id=sid, revision=machine._history_revision(sid)))
    release = asyncio.Event()
    reader = asyncio.create_task(scheduler.run("claude", sid, release.wait))
    try:
        ctx.turn_task = asyncio.create_task(machine._run_claude_broker_turn(ctx, "managed prompt"))
        await asyncio.wait_for(ctx.turn_task, 2)
        assert ctx.state == "idle" and ctx.sdk.submitted == ["managed prompt"]
        assert [m.result.subtype for m in transport.sent if m.type == "turn_end"] == ["success"]
        assert not any(m.type == "error" for m in transport.sent)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(reader, *machine._history_refresh_tasks.values()), 2)
    assert any(m.type == "history" for m in transport.sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude", "codex"])
@pytest.mark.parametrize("change", ["unchanged", "owner", "append", "blocked"])
async def test_takeover_mirrors_once_with_final_ownership(tmp_path, engine, change):
    from tests import test_claude_external as claude, test_codex_external as codex

    machine, transport = _mk_machine()
    path = tmp_path / "session.jsonl"
    path.write_bytes(b"")
    ctx = machine.sessions["sid"] = _mk_ctx("sid", "sid")
    ctx.engine = engine
    holder = claude.ProcessIdentity(103, 1003)
    scan = claude.HolderScan({"sid": {holder}}, True)
    if engine == "claude":
        ctx.sdk = claude._ClaudeRunSdk()
        watch = claude._watch(path)
        machine._adopt_claude_broker_handle = AsyncMock()
        machine._probe_claude_holders = AsyncMock(return_value=scan)
        machine._terminate_external_claude_holders = AsyncMock(
            return_value={holder} if change == "blocked" else set())
        machine._claude_transcript_path = lambda *_args, **_kw: None
        row = {"type": "user", "uuid": "x", "entrypoint": "cli", "message": {"role": "user", "content": "test"}}
    else:
        ctx.sdk = codex._CodexSdk()
        watch = codex._watch(path)
        machine._probe_codex_holders = AsyncMock(return_value=scan)
        machine._refresh_codex_collaboration_mode = AsyncMock()
        machine._codex_terminal_snapshot = AsyncMock(return_value=[])
        if change == "blocked":
            watch["active_external_turns"] = {"terminal": 1000.0}
        row = {"type": "event_msg", "payload": {"type": "user_message", "message": "test"}}
    if change in ("unchanged", "append"):
        watch.update(external=True, holders={holder})
    if change == "append":
        path.write_text(json.dumps(row) + "\n")
    machine._watch["sid"] = watch
    machine._watch_session = AsyncMock()
    machine._refresh_codex_history_path = AsyncMock()

    async def build(sid, *args, **kwargs):
        assert not machine._codex_watch_lock.locked()
        return History(session_id=sid, revision=machine._history_revision(sid),
                       external=machine._is_external(sid), detail="summary")

    machine._build_history_source = machine._build_official_codex_history = AsyncMock(side_effect=build)
    await machine._process_command(Takeover(sid="sid", cmd_id="takeover", client_id="desktop"))
    events = [m.type for m in transport.sent]
    machine._build_history_source.assert_awaited_once()
    page, = [m for m in transport.sent if m.type == "history"]
    if change == "blocked":
        assert page.external and watch["external"]
        if engine == "codex":
            assert watch["takeover_pending"] and not watch["takeover_holders"]
        else:
            assert "error" in events and ctx.sdk.reconnects == 0
        return
    assert "error" not in events and events[-1] == "command_ack"
    assert not page.external and not watch["external"]
    assert "session_control" not in events[events.index("history"):]
    if engine == "claude":
        machine._terminate_external_claude_holders.assert_awaited_once()
        assert ctx.sdk.reconnects == 1 and events.count("claude_plan_state") == 1
    else:
        assert holder in watch["takeover_holders"]


@pytest.mark.asyncio
async def test_takeover_ack_does_not_cache_busy_after_success(tmp_path):
    from tests import test_claude_external as external

    machine, transport = _mk_machine()
    machine._history_scheduler = scheduler = HistoryScheduler(capacity=1, max_waiting=0)
    ctx = machine.sessions["sid"] = _mk_ctx("sid", "sid")
    ctx.sdk = external._ClaudeRunSdk()
    path = tmp_path / "session.jsonl"
    path.write_bytes(b"")
    holder = external.ProcessIdentity(103, 1003)
    machine._watch["sid"] = dict(external._watch(path), external=True, holders={holder})
    machine._probe_claude_holders = AsyncMock(return_value=external.HolderScan({"sid": {holder}}, True))
    machine._terminate_external_claude_holders = AsyncMock(return_value=set())
    machine._watch_session = AsyncMock()
    machine._build_history_source = AsyncMock(return_value=History(
        session_id="sid", revision=machine._history_revision("sid")))
    release = asyncio.Event()
    reader = asyncio.create_task(scheduler.run("claude", "sid", release.wait))
    cmd = external.Takeover(sid="sid", cmd_id="takeover-1", client_id="desktop")
    try:
        await asyncio.wait_for(machine._process_command(cmd), 1)
        assert not machine._is_external("sid") and ctx.sdk.reconnects == 1
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(reader, *machine._history_refresh_tasks.values()), 2)
    await machine._process_command(cmd)
    assert not any(m.type == "error" for m in transport.sent)
    assert sum(m.type == "command_ack" for m in transport.sent) == 2
    assert sum(m.type == "history" for m in transport.sent) == 1
    machine._terminate_external_claude_holders.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_saturated_admission_handles_head_cancellation_and_shutdown(shutdown):
    scheduler = HistoryScheduler(capacity=1, max_background=0)
    release = asyncio.Event()
    reader = asyncio.create_task(scheduler.run("claude", "hold", release.wait))
    calls = []

    async def record(i):
        calls.append(i)

    jobs = [asyncio.create_task(scheduler.run(
        "codex", str(i), lambda i=i: record(i), background=True, wait_for_space=True))
        for i in range(5)]
    await asyncio.sleep(0)
    assert scheduler.snapshot()["backpressure"] == len(jobs)
    jobs[0].cancel()
    await asyncio.gather(jobs[0], return_exceptions=True)
    if shutdown:
        await scheduler.close()
    else:
        release.set()
    results = await asyncio.wait_for(asyncio.gather(reader, *jobs, return_exceptions=True), 2)
    if shutdown:
        assert all(isinstance(r, asyncio.CancelledError) for r in results)
    assert calls == ([] if shutdown else [1, 2, 3, 4])
    assert scheduler.snapshot()["active"] == scheduler.snapshot()["waiting"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["codex", "claude"])
async def test_owner_preflight_does_not_hold_global_lock_or_trust_stale_unlock(tmp_path, engine):
    from tests import test_claude_external, test_codex_external

    machine, _ = _mk_machine()
    path = tmp_path / "session.jsonl"
    path.write_bytes(b"")
    if engine == "codex":
        watch = test_codex_external._watch(path)
        preflight = machine._prime_codex_ownership
    else:
        watch = test_claude_external._watch(path)
        preflight = machine._prime_claude_ownership
    watch["external"] = True
    machine._watch["s"] = watch
    empty = test_claude_external.HolderScan({}, True)
    machine._probe_codex_holders = machine._probe_claude_holders = AsyncMock(return_value=empty)

    async def mirror(sid):
        assert not machine._codex_watch_lock.locked()
        async with machine._codex_watch_lock:
            watch["external"] = True

    machine._push_mirrored_history = AsyncMock(side_effect=mirror)
    assert await preflight("s")
    machine._push_mirrored_history.assert_awaited_once_with("s")


@pytest.mark.asyncio
async def test_missed_mirror_survives_task_limit_and_does_not_cross_reopened_watch(tmp_path):
    from tests.test_claude_external import HolderScan, _watch

    machine, transport = _mk_machine()
    machine.HISTORY_REFRESH_LIMIT = 1
    machine._watch_session = AsyncMock()
    machine._probe_claude_holders = AsyncMock(return_value=HolderScan({}, True))
    machine._claude_plans = None
    path = tmp_path / "session.jsonl"
    path.write_bytes(b"")
    machine._watch["s"] = _watch(path)
    release = asyncio.Event()
    scheduler = machine._history_scheduler

    async def build(sid, *args, **kwargs):
        return History(session_id=sid, revision=machine._history_revision(sid))

    machine._build_history_source = build
    reader = asyncio.create_task(scheduler.run("claude", "s", release.wait))
    await asyncio.sleep(0)
    await machine._mirror_or_defer("s")
    assert len(machine._history_refresh_tasks) == 1
    # The old task is still queued when the new observation arrives.
    machine._watch["s"] = new = _watch(path)
    await machine._mirror_or_defer("s")
    assert new.get("mirror_retry")
    release.set()
    await asyncio.wait_for(asyncio.gather(reader, *machine._history_refresh_tasks.values()), 1)
    assert not transport.sent
    await machine._poll_watches_once()
    assert [msg.sid for msg in transport.sent if msg.type == "history"] == ["s"]
    assert not new.get("mirror_retry")


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
async def test_shared_history_fairness_and_cancelled_active_reader(tmp_path, background):
    from cc_remote.wrapper.history_scheduler import HistoryReadDeferred

    capacity = 2 if background else 1
    wrapper, service = [HistoryScheduler(capacity=capacity, shared_owner=tmp_path) for _ in range(2)]
    started, release = asyncio.Event(), asyncio.Event()
    admitted, finish = asyncio.Event(), asyncio.Event()
    order = []

    async def first():
        started.set()
        await release.wait()

    async def peer():
        order.append("remote")
        admitted.set()
        await finish.wait()

    async def local():
        order.append("local")

    tasks = [asyncio.create_task(wrapper.run("dsh", "a", first, background=background))]
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert not service.can_prefetch()
        with pytest.raises(HistoryReadDeferred):
            await service.run("antigravity", "probe", peer, background=background, wait=False)
        remote = asyncio.create_task(service.run("antigravity", "b", peer, background=background))
        tasks.append(remote)
        await asyncio.sleep(0)
        assert service.snapshot()["waiting"] == 1
        tasks.append(asyncio.create_task(wrapper.run("claude", "c", local, background=background)))
        if background:
            await wrapper.run("codex", "d", AsyncMock(), wait=False)
        release.set()
        await asyncio.wait_for(admitted.wait(), 2)
        assert order == ["remote"]
        remote.cancel()
        with pytest.raises(asyncio.CancelledError):
            await remote
        # A disconnected waiter cannot return its worker's permit.
        with pytest.raises(HistoryReadDeferred):
            await wrapper.run("codex", "e", local, background=background, wait=False)
        finish.set()
        await asyncio.wait_for(tasks[-1], 2)
        assert order == ["remote", "local"]
        assert wrapper.can_prefetch()
    finally:
        release.set()
        finish.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(wrapper.close(), service.close())


@pytest.mark.asyncio
async def test_shared_reservation_cancelled_and_separate_owner_isolated(tmp_path):
    held, waiting = [HistoryScheduler(capacity=1, shared_owner=tmp_path) for _ in range(2)]
    other = HistoryScheduler(capacity=1, shared_owner=tmp_path / "other")
    entered, release = asyncio.Event(), asyncio.Event()

    async def work():
        entered.set()
        await release.wait()

    active = asyncio.create_task(held.run("dsh", "a", work, background=True))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await other.run("antigravity", "a", AsyncMock(), background=True, wait=False)
        pending = asyncio.create_task(waiting.run("antigravity", "b", AsyncMock(), background=True))
        await asyncio.sleep(0)
        assert waiting.snapshot()["waiting"] == 1
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        release.set()
        await active
        await held.run("codex", "c", AsyncMock(), background=True, wait=False)
    finally:
        release.set()
        await active
        await asyncio.gather(held.close(), waiting.close(), other.close())


@pytest.mark.asyncio
async def test_shared_history_process_exit_returns_permits(tmp_path):
    import sys

    from cc_remote.wrapper.history_scheduler import HistoryReadDeferred

    scheduler = HistoryScheduler(capacity=1, shared_owner=tmp_path)
    code = """
import asyncio, os, sys
from pathlib import Path
from cc_remote.wrapper.history_scheduler import HistoryScheduler

async def hold():
    print("ready", flush=True)
    sys.stdin.readline()
    os._exit(0)

asyncio.run(HistoryScheduler(capacity=1, shared_owner=Path(sys.argv[1])).run(
    "antigravity", "a", hold, background=True))
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-B", "-c", code, str(tmp_path),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        assert await asyncio.wait_for(process.stdout.readline(), 10) == b"ready\n"
        with pytest.raises(HistoryReadDeferred):
            await scheduler.run("claude", "b", AsyncMock(), wait=False)
        process.stdin.close()
        assert await asyncio.wait_for(process.wait(), 5) == 0
        await scheduler.run("claude", "b", AsyncMock(), background=True, wait=False)
    finally:
        process.stdin.close()
        if process.returncode is None:
            process.kill()
            await process.wait()
        await scheduler.close()
    assert all(p.stat().st_size == 0 and p.stat().st_mode & 0o077 == 0
               for p in (tmp_path / "history-slots").iterdir())


def test_shared_history_never_follows_slot_symlinks(tmp_path):
    target = tmp_path / "unexpected"
    target.write_bytes(b"unchanged")
    root = tmp_path / "history-slots"
    root.mkdir(mode=0o700)
    (root / "next-read").symlink_to(target)
    with pytest.raises(OSError):
        HistoryScheduler(shared_owner=tmp_path)
    assert target.read_bytes() == b"unchanged"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["snapshot", "baseline", "codex"])
async def test_shared_shutdown_cancels_native_history_rpc_after_client_leaves(tmp_path, operation):
    from cc_remote.wrapper.codex_history import CodexOfficialHistory
    from tests.test_dsh_runtime import setup_runtime

    machine, _, runtime, client = setup_runtime()
    scheduler = machine._history_scheduler = HistoryScheduler(capacity=1, shared_owner=tmp_path)
    started, stop, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def rpc(*args, **kwargs):
        started.set()
        try:
            await stop.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    if operation == "codex":
        reader = CodexOfficialHistory(4096, rpc=rpc)
        request = scheduler.run("codex", "x", lambda: reader._fetch_summary("x", None, 4))
    elif operation == "snapshot":
        client.history_snapshot = rpc
        request = runtime._read_snapshot("dsh@session")
    else:
        runtime.connection = AsyncMock()
        client.history_baseline = rpc
        request = runtime.navigation_archive("dsh@session")

    waiter = asyncio.create_task(request)
    await asyncio.wait_for(started.wait(), 2)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not cancelled.is_set() and scheduler.snapshot()["active"] == 1
    closing = asyncio.create_task(scheduler.close())
    try:
        await asyncio.wait_for(cancelled.wait(), 1)
    finally:
        stop.set()
        await asyncio.wait_for(closing, 2)
    assert scheduler.snapshot()["active"] == 0


@pytest.mark.asyncio
async def test_shared_shutdown_drains_thread_between_codex_rpcs(tmp_path):
    import threading

    from cc_remote.wrapper.codex_history import CodexOfficialHistory
    from cc_remote.wrapper.history_scheduler import HistoryReadDeferred

    scheduler, peer = [HistoryScheduler(capacity=1, shared_owner=tmp_path) for _ in range(2)]
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    rpc = AsyncMock()
    reader = CodexOfficialHistory(4096, rpc=rpc)

    def disk():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)

    async def mixed():
        await reader._fetch_summary("a", None, 4)
        await asyncio.to_thread(disk)
        await reader._fetch_summary("a", "next", 4)

    waiter = asyncio.create_task(scheduler.run("codex", "a", mixed))
    await asyncio.wait_for(entered.wait(), 2)
    closing = asyncio.create_task(scheduler.close())
    try:
        await asyncio.sleep(0)
        assert not closing.done()
        with pytest.raises(HistoryReadDeferred):
            await peer.run("antigravity", "b", AsyncMock(), wait=False)
    finally:
        release.set()
        await asyncio.wait_for(closing, 2)
        await peer.run("antigravity", "b", AsyncMock(), wait=False)
        await peer.close()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert rpc.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_full_background_queue_preserves_peer_turn_for_blocked_producer(tmp_path, cancel):
    wrapper, service = [HistoryScheduler(shared_owner=tmp_path) for _ in range(2)]
    local, remote = asyncio.Event(), asyncio.Event()
    order = []

    async def mark(name):
        order.append(name)

    tasks = [asyncio.create_task(wrapper.run("claude", "same", local.wait)),
             asyncio.create_task(service.run("antigravity", "start", remote.wait, background=True))]
    try:
        await asyncio.sleep(0)
        # Fill the queue with ineligible reads. A different engine could run
        # immediately if the remote process yielded its background permit.
        tasks.extend(asyncio.create_task(wrapper.run(
            "claude", "same", AsyncMock(), background=True)) for _ in range(16))
        tasks.append(asyncio.create_task(service.run(
            "antigravity", "next", lambda: mark("service"), background=True)))
        head = asyncio.create_task(wrapper.run(
            "codex", "producer", lambda: mark("wrapper"), background=True, wait_for_space=True))
        await asyncio.sleep(0)
        assert wrapper.snapshot()["backpressure"] == 1
        assert wrapper.snapshot()["background_waiting"] == 16
        if cancel:
            head.cancel()
            with pytest.raises(asyncio.CancelledError):
                await head
        remote.set()
        await asyncio.wait_for(tasks[-1], 2)
        if not cancel:
            await asyncio.wait_for(head, 2)
        assert order == (["service"] if cancel else ["wrapper", "service"])
    finally:
        local.set()
        remote.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(wrapper.close(), service.close())


def test_shared_slots_close_partial_initialization_with_live_traceback(tmp_path, monkeypatch):
    from cc_remote.wrapper import history_slots

    with_string = history_slots.HistorySlots(str(tmp_path), 1)
    with_string.close()
    opened = []
    real_open = history_slots._open

    def fail(path):
        if path.name == "1":
            raise OSError("no file descriptors")
        opened.append(real_open(path))
        return opened[-1]

    monkeypatch.setattr(history_slots, "_open", fail)
    with pytest.raises(OSError, match="no file descriptors") as exc:
        history_slots.HistorySlots(tmp_path, 4)
    assert exc.value.__traceback__ and len(opened) == 4
    assert all(file.closed for file in opened)


@pytest.mark.asyncio
async def test_full_queue_promotes_head_on_cancellation_even_when_sid_still_busy(tmp_path):
    scheduler = HistoryScheduler(max_waiting=1, shared_owner=tmp_path)
    release = asyncio.Event()
    running = asyncio.create_task(scheduler.run("claude", "a", release.wait))
    queued = asyncio.create_task(scheduler.run("claude", "a", AsyncMock()))
    head = asyncio.create_task(scheduler.run("claude", "a", AsyncMock(), wait_for_space=True))
    try:
        await asyncio.sleep(0)
        assert scheduler.snapshot()["backpressure"] == 1
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        await asyncio.sleep(0)
        assert scheduler.snapshot()["waiting"] == 1
        assert not head.done()
    finally:
        release.set()
        await asyncio.gather(running, head)
        await scheduler.close()


@pytest.mark.asyncio
async def test_full_queue_cancel_after_grant_returns_shared_permit(tmp_path):
    from cc_remote.wrapper.history_slots import HistorySlots

    peer = HistorySlots(tmp_path, 1)
    slot = peer.take(False)
    scheduler = HistoryScheduler(capacity=1, max_waiting=0, shared_owner=tmp_path)
    read = AsyncMock()
    waiting = asyncio.create_task(scheduler.run("codex", "a", read, wait_for_space=True))
    try:
        await asyncio.sleep(0)
        assert scheduler.snapshot()["backpressure"] == 1
        peer.release(slot, False)
        scheduler._dispatch()
        assert scheduler.snapshot()["active"] == 1
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        read.assert_not_awaited()
        assert scheduler.snapshot()["active"] == 0
        assert peer.take(False) == slot
        peer.release(slot, False)
    finally:
        peer.close()
        await scheduler.close()
