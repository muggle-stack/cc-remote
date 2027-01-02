"""Side chats survive a Wrapper restart as owner-scoped, read-only text."""
import asyncio
import sqlite3
import threading
from unittest.mock import AsyncMock
import zlib

import pytest

from cc_remote.protocol import (
    AssistantMsgEnd, AssistantMsgStart, BtwSessionInfo, BtwSync, CloseBtw, Delta, Error, Hello,
    OpenBtw, Query, SyncBtw, TurnBinding, TurnEnd, TurnResult, UserMsg, deserialize, serialize,
)
from cc_remote.wrapper import btw_records
from cc_remote.wrapper.btw_history import CodexBtwCompletions
from cc_remote.wrapper.machine import WrapperMachine
from tests.test_btw_lifecycle import _fork
from tests.test_multisession import _mk_ctx, _mk_machine, _StubTransport

PNG = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
       "/x8AAwMCAO+j7lQAAAAASUVORK5CYII=")


async def catalog(machine, owner="owner", client="phone"):
    await machine._send_btw_sync(Hello(role="client", client_id=client, owner_id=owner))
    reply = deserialize(serialize(machine.transport.sent[-1]))
    assert isinstance(reply, BtwSync) and reply.to == client and reply.owner_id == (owner or client)
    return reply.sessions


async def populate(machine, engine="codex", *, account="owner"):
    parent = _mk_ctx("parent", "parent")
    parent.engine = engine
    machine.sessions[parent.key] = parent

    async def spawn(_parent, owner_client_id):
        ctx = _fork(machine, gone=False)
        ctx.engine = engine
        ctx.btw_announced = False
        ctx.btw_created_at = 101
        ctx.owner_client_id = owner_client_id
        ctx.sdk.activate_runtime_events = AsyncMock()
        return ctx

    machine._spawn_btw = spawn
    await machine._handle(OpenBtw(sid="parent", client_id="tab", owner_id=account, request_id="open"))
    ctx = machine.sessions["btw-retained"]
    assert ctx.btw_record_enabled == bool(account)
    for event in (
        UserMsg(msg_id="u", prompt="只给这个账号", ts=102, files=[{"filename": "test.txt"}],
                images=[{"media_type": "image/png", "data": PNG}]),
        Delta(message_id="t", text="private-thinking", channel="thinking"),
        AssistantMsgStart(message_id="a"),
        Delta(message_id="a", text="保留"),
        Delta(message_id="a", text="回答"),
        AssistantMsgEnd(message_id="a", channel="final"),
        TurnEnd(result=TurnResult(subtype="success", duration_ms=333, is_error=False)),
    ):
        await machine._emit(ctx, event)
    if ctx.btw_save_task:
        await ctx.btw_save_task
    assert not ctx.btw_save_failed
    return ctx


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_restart_cross_device_isolation_and_manual_close(engine):
    async def run():
        first, _ = _mk_machine()
        ctx = await populate(first, engine)
        sid = ctx.key
        live, = await catalog(first)
        assert not live.read_only and live.btw_sid == sid
        assert first._btw_records.path.stat().st_mode & 0o777 == 0o600
        with sqlite3.connect(first._btw_records.path) as db:
            stored = zlib.decompress(db.execute("SELECT body FROM records").fetchone()[0])
            assert PNG.encode() not in stored and b"private-thinking" not in stored

        machine = WrapperMachine(first.cfg, _StubTransport())
        saved, = await catalog(machine)
        assert saved.read_only and saved.btw_sid == sid and saved.engine == engine
        assert saved.parent_sid == "parent" and saved.created_at == 101
        different_device = btw_records.BtwRecords(first.cfg.state_dir, "different")
        assert not await different_device.catalog("owner")
        assert await different_device.read("owner", sid) is None
        assert await catalog(machine, client="laptop") == [saved]
        assert not machine._owned_btw_sessions("owner")
        assert not await catalog(machine, "other", "owner")
        assert not await catalog(machine, None, "owner")
        sync = SyncBtw(client_id="phone", owner_id="owner", sid=sid, route_id="conn")
        close = CloseBtw(client_id="laptop", owner_id="owner", sid=sid)
        for cmd in (sync, close):
            machine.transport.sent.clear()
            await machine._handle(cmd.model_copy(update={"owner_id": "other"}))
            await machine._handle(cmd.model_copy(update={"owner_id": None, "client_id": "owner"}))
            assert all(e.type == "error" for e in machine.transport.sent)
        machine.transport.sent.clear()
        await machine._handle(sync)
        frames = [deserialize(serialize(e)) for e in machine.transport.sent]
        assert all(e.sid == sid and e.owner_id == "owner" and e.to == "phone"
                   and e.route_id == "conn" and e.seq is None for e in frames)
        assert [e.type for e in frames] == [
            "replay_start", "user_msg", "assistant_msg_start", "delta", "assistant_msg_end",
            "turn_end", "state", "replay_end", "snapshot", "session_control",
        ]
        assert frames[1].prompt == "只给这个账号\n〔图片 × 1〕" and frames[1].ts == 102
        assert not frames[1].images and frames[1].files == [{"filename": "test.txt"}]
        assert frames[3].text == "保留回答" and frames[3].channel == "final"
        assert frames[5].result.duration_ms == 333
        assert frames[-2].control.write_state == frames[-1].write_state == "read_only"
        assert isinstance(await machine._handle(Query(
            client_id="phone", owner_id="owner", sid=sid, msg_id="late", prompt="late")), Error)
        assert not machine.sessions and not machine.focused_sid
        receipt = await machine._handle(close)
        assert receipt.type == "btw_closed" and receipt.owner_id == "owner" and receipt.to is None
        assert not await catalog(WrapperMachine(first.cfg, _StubTransport()))
    asyncio.run(run())


def test_codex_repaired_command_keeps_live_tools_and_saves_only_conversation_text():
    async def run():
        machine, transport = _mk_machine()
        ctx = await populate(machine)
        ctx.state = "running"
        await machine._emit(ctx, UserMsg(msg_id="u2", prompt="查看结果"))
        await machine._emit(ctx, TurnBinding(msg_id="u2", turn_id="native"))
        completions = CodexBtwCompletions(50_000, 100, 1000)
        ctx.sdk.btw_completions = completions
        completions.initial_owner = "u2"
        for item in (
            {"type": "agentMessage", "id": "progress", "phase": "commentary", "text": "正在检查"},
            {"type": "commandExecution", "id": "cmd", "command": "echo private-tool-arg",
             "cwd": "/tmp", "status": "completed", "aggregatedOutput": "private-tool-output",
             "exitCode": 0, "durationMs": 1},
            {"type": "mcpToolCall", "id": "mcp", "server": "tasks", "tool": "task_start",
             "status": "completed", "arguments": {"query": "private-tool-input"},
             "result": {"content": [{"type": "text", "text": "private-tool-result"}]}},
        ):
            completions.observe({"method": "item/completed", "params": {
                "threadId": "native-fork", "turnId": "native", "item": item,
            }})
        # Reopening a live tab repairs completed items before the next save.
        sync = SyncBtw(client_id="phone", owner_id="owner", sid=ctx.key, route_id="conn")
        await machine._handle(sync)
        assert {e.tool_use_id for e in transport.sent if e.type == "tool_result"} == {"cmd", "mcp"}
        for frame in (AssistantMsgStart(message_id="answer"),
                      Delta(message_id="answer", text="检查完毕"),
                      AssistantMsgEnd(message_id="answer", channel="final")):
            await machine._emit(ctx, frame)
        await ctx.btw_save_task
        saved, truncated = await machine._btw_records.read("owner", ctx.key)
        assert not truncated
        expected = ["保留回答", "正在检查", "检查完毕"]
        assert [e.text for e in saved if isinstance(e, Delta)] == expected
        await machine._handle(sync)
        await machine._emit(ctx, TurnEnd(turn_id="native", result=TurnResult(
            subtype="success", duration_ms=987, is_error=False)))
        await machine._flush_btw_record(ctx)
        assert not ctx.btw_save_failed
        assert not any(e.type == "notice" and e.notice_id == "btw-record" for e in transport.sent)
        with sqlite3.connect(machine._btw_records.path) as db:
            stored = zlib.decompress(db.execute("SELECT body FROM records").fetchone()[0])
            assert b"private-tool" not in stored and b"private-thinking" not in stored

        restarted = WrapperMachine(machine.cfg, _StubTransport())
        await restarted._handle(sync)
        frames = restarted.transport.sent
        assert [e.msg_id for e in frames if isinstance(e, UserMsg)] == ["u", "u2"]
        assert [e.text for e in frames if isinstance(e, Delta)] == expected
        assert [e.result.duration_ms for e in frames if isinstance(e, TurnEnd)] == [333, 987]
        assert not any(e.type.startswith("tool_") for e in frames)
    asyncio.run(run())


def test_close_live_deletes_backup_and_late_save_cannot_resurrect():
    async def run():
        machine, _ = _mk_machine()
        ctx = await populate(machine)
        await machine._handle(CloseBtw(client_id="phone", owner_id="owner", sid=ctx.key))
        await machine._flush_btw_record(ctx)
        assert not await catalog(WrapperMachine(machine.cfg, _StubTransport()))
        ctx.sdk.disconnect.assert_awaited_once()
    asyncio.run(run())


def test_legacy_client_ids_do_not_create_reading_copies():
    async def run():
        machine, _ = _mk_machine()
        await populate(machine, account=None)
        assert not machine._btw_records.path.exists()
    asyncio.run(run())


def test_record_follows_parent_rekey_keeps_partial_reply_and_has_separate_capacity(monkeypatch):
    async def run():
        first, _ = _mk_machine()
        ctx = await populate(first)
        monkeypatch.setattr(btw_records, "MAX_EVENTS", 5)
        await first._emit(ctx, UserMsg(msg_id="new", prompt="second question"))
        ctx.btw_saved_at = -10
        await first._emit(ctx, Delta(message_id="b", channel="final", text="partial"))
        await ctx.btw_save_task
        await first._btw_records.reparent("parent", "renamed")
        machine = WrapperMachine(first.cfg, _StubTransport())
        saved, = await catalog(machine)
        assert saved.parent_sid == "renamed"
        frames, truncated = await machine._btw_records.read("owner", ctx.key)
        assert truncated and frames[0].msg_id == "new"
        assert [e.text for e in frames if isinstance(e, Delta)] == ["partial"]
        assert not any(isinstance(e, TurnEnd) for e in frames)
        assert not machine._btw_limit("owner", "renamed")
        live = [BtwSessionInfo(btw_sid=f"btw-{i}", parent_sid=f"parent-{i}",
                               engine="claude", created_at=i) for i in range(64)]
        assert len(BtwSync(generation="g", revision=0, sessions=[saved, *live]).sessions) == 65
        with pytest.raises(ValueError):
            BtwSync(generation="g", revision=0, sessions=[*live, live[0]])
    asyncio.run(run())


@pytest.mark.parametrize("engine", ["claude", "codex"])
def test_blocked_save_does_not_hold_live_delivery_and_coalesces_checkpoints(monkeypatch, engine):
    async def run():
        machine, transport = _mk_machine()
        ctx = await populate(machine, engine)
        entered, release = threading.Event(), threading.Event()
        original = machine._btw_records._save
        writes = 0

        def write(*args):
            nonlocal writes
            writes += 1
            entered.set()
            assert release.wait(5)
            original(*args)

        monkeypatch.setattr(machine._btw_records, "_save", write)
        transport.sent.clear()
        try:
            await machine._emit(ctx, UserMsg(msg_id="next", prompt="next question"))
            writer = ctx.btw_save_task
            assert await asyncio.to_thread(entered.wait, 5)
            events = (
                AssistantMsgStart(message_id="b"),
                Delta(message_id="b", text="one"),
                Delta(message_id="b", text="two"),
                AssistantMsgEnd(message_id="b", channel="final"),
                TurnEnd(result=TurnResult(subtype="success", duration_ms=333, is_error=False)),
            )
            ctx.btw_saved_at = -10
            for event in events:
                await asyncio.wait_for(machine._emit(ctx, event), 1)
            assert [e.type for e in transport.sent] == ["user_msg", *(e.type for e in events)]
            assert ctx.btw_save_task is writer and not writer.done() and writes == 1
        finally:
            release.set()
        await writer
        assert writes == 2
        restarted = WrapperMachine(machine.cfg, _StubTransport())
        frames, _ = await restarted._btw_records.read("owner", ctx.key)
        assert frames[-3].text == "onetwo" and isinstance(frames[-1], TurnEnd)
    asyncio.run(run())


def test_shutdown_flush_keeps_partial_reply_before_next_checkpoint():
    async def run():
        machine, _ = _mk_machine()
        ctx = await populate(machine)
        await machine._emit(ctx, UserMsg(msg_id="new", prompt="second"))
        await ctx.btw_save_task
        await machine._emit(ctx, Delta(message_id="b", text="latest", channel="final"))
        assert ctx.btw_save_task.done()
        await machine._flush_btw_record(ctx)
        restarted = WrapperMachine(machine.cfg, _StubTransport())
        frames, _ = await restarted._btw_records.read("owner", ctx.key)
        assert frames[-2].text == "latest"
    asyncio.run(run())


@pytest.mark.parametrize("discard", [True, False])
def test_detach_before_queued_writer_runs_preserves_only_passive_copies(discard):
    async def run():
        machine, _ = _mk_machine()
        ctx = await populate(machine)
        await machine._emit(ctx, UserMsg(msg_id="final", prompt="last"))
        assert ctx.btw_save_pending
        detached, _ = await machine._detach_btw_catalog(ctx, discard_record=discard)
        assert detached
        await ctx.btw_save_task
        saved = await machine._btw_records.read("owner", ctx.key)
        if discard:
            assert saved is None
        else:
            assert saved[0][-1].prompt == "last"
    asyncio.run(run())


@pytest.mark.parametrize("cancel_writer", [True, False])
def test_close_waits_for_inflight_save_and_cannot_leave_a_copy(monkeypatch, cancel_writer):
    async def run():
        machine, _ = _mk_machine()
        ctx = await populate(machine)
        entered, release = threading.Event(), threading.Event()
        original = machine._btw_records._save

        def write(*args):
            entered.set()
            assert release.wait(5)
            original(*args)

        monkeypatch.setattr(machine._btw_records, "_save", write)
        writing = machine._queue_btw_record(ctx)
        assert await asyncio.to_thread(entered.wait, 5)
        await machine._emit(ctx, UserMsg(msg_id="late", prompt="pending"))
        assert ctx.btw_save_pending
        if cancel_writer:
            writing.cancel()
        closing = asyncio.create_task(machine._handle(
            CloseBtw(client_id="phone", owner_id="owner", sid=ctx.key)))
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        if cancel_writer:
            with pytest.raises(asyncio.CancelledError):
                await writing
        else:
            await writing
        assert (await closing).type == "btw_closed"
        assert not ctx.btw_save_pending
        assert not await catalog(WrapperMachine(machine.cfg, _StubTransport()))
    asyncio.run(run())


def test_quota_and_unsafe_storage_dont_interfere_with_live_conversation(monkeypatch):
    async def run():
        machine, transport = _mk_machine()
        ctx = await populate(machine)
        original = await machine._btw_records.read("owner", ctx.key)
        monkeypatch.setattr(btw_records, "MAX_STORED", 1)
        await machine._emit(ctx, UserMsg(msg_id="second", prompt="new"))
        assert transport.sent[-1].type == "user_msg"
        await ctx.btw_save_task
        assert ctx.btw_save_failed and transport.sent[-1].type == "notice"
        assert transport.sent[-1].notice_id == "btw-record" and transport.sent[-1].sid == ctx.key
        await machine._emit(ctx, UserMsg(msg_id="third", prompt="another"))
        await ctx.btw_save_task
        assert sum(e.type == "notice" for e in transport.sent) == 1
        monkeypatch.undo()
        assert await machine._btw_records.read("owner", ctx.key) == original
        machine._btw_records.path.parent.chmod(0o755)
        assert not await catalog(WrapperMachine(machine.cfg, _StubTransport()))
        with pytest.raises(OSError):
            await machine._btw_records.read("owner", ctx.key)
    asyncio.run(run())
