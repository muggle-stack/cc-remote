"""DSH management and stream lifetimes across reconnects and late replies."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from cc_remote.protocol import SwitchSession
from cc_remote.wrapper import dsh_management, dsh_questions, dsh_workspace
from cc_remote.wrapper.dsh_card_blocks import stream_text
from cc_remote.wrapper.dsh_client import DshClient, DshError, PANEL_STREAM_LIMIT
from cc_remote.wrapper.dsh_connectors import draft
from cc_remote.wrapper.dsh_terminal import Attachment
from tests.test_dsh_controls import SID, manage, modern, terminal, watch


@pytest.mark.asyncio
async def test_duplicate_slot_limit_and_late_stop_are_independent():
    machine, _, runtime, client = modern()

    async def stream(*args):
        yield {"type": "baseline"}
        await asyncio.Future()

    client.stream = stream
    watches = runtime.features.watch
    first = watch(watch="plugins", slot="tab")
    await machine._handle(first)
    original = next(iter(watches.tasks.values()))
    assert await machine._handle(first) is None
    assert list(watches.tasks.values()) == [original]
    for _ in range(9):
        await machine._handle(watch(watch="plugins"))
    assert "订阅过多" in (await machine._handle(watch(watch="plugins"))).error
    second = watch(watch="plugins", slot="tab")
    assert await machine._handle(second) is None
    await machine._handle(watch(stop=True, lease=first.cmd_id))
    await asyncio.gather(original, return_exceptions=True)
    key = ("browser", SID, second.cmd_id)
    assert len(watches.tasks) == 10 and not watches.tasks[key].cancelling()
    assert (await machine._handle(watch(lease=second.cmd_id))).error is None
    client.generation = "replacement"
    assert "订阅已结束" in (await machine._handle(watch(lease=second.cmd_id))).error
    await runtime.close()
    assert not watches.tasks and not watches.deadlines and not watches.slots


@pytest.mark.asyncio
async def test_watchdog_removes_expired_lease_before_new_keepalive():
    machine, _, runtime, client = modern()

    async def stream(*args):
        await asyncio.Future()
        yield {}

    client.stream = stream
    cmd = watch(watch="plugins")
    await machine._handle(cmd)
    watches = runtime.features.watch
    key = ("browser", SID, cmd.cmd_id)
    watches.deadlines[key] = 0
    await asyncio.wait_for(asyncio.gather(watches.tasks[key], return_exceptions=True), 1)
    assert not watches.tasks
    assert "订阅已结束" in (await machine._handle(watch(lease=cmd.cmd_id))).error
    await runtime.close()


@pytest.mark.asyncio
async def test_stream_limit_leaves_capacity_for_follow_and_closed_http_is_typed():
    http = httpx.AsyncClient()
    await http.aclose()
    peer = SimpleNamespace(http=http, socket=AsyncMock(), queued_bytes=0,
                           streams={i: None for i in range(PANEL_STREAM_LIMIT)})
    client = SimpleNamespace(_peer=peer, _connection=AsyncMock(return_value=peer))
    with pytest.raises(DshError, match="订阅数量"):
        await anext(DshClient.stream(client, "terminal/attach"))
    peer.socket.send.side_effect = OSError("connection closed")
    with pytest.raises(DshError, match="实时连接中断"):
        await anext(DshClient.stream(client, "session/follow"))
    assert len(peer.streams) == PANEL_STREAM_LIMIT
    with pytest.raises(DshError, match="连接已变化"):
        await DshClient.read_route(client, "/api/cc-remote.metadata", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["timeout", "oversize", "bad_ask", "no_id", "unexpected"])
async def test_errors_persist_sanitized_mutation_receipts(kind, monkeypatch):
    machine, _, runtime, client = modern()
    calls = []

    async def stream(*args):
        calls.append(args)
        if kind == "timeout":
            raise TimeoutError("private")
        yield [{"name": "private" * 500, "status": {"state": "connected"}, "configured": True}]

    client.stream = stream
    failing = AsyncMock(side_effect=RuntimeError("private"))
    if kind == "unexpected":
        monkeypatch.setattr(dsh_management, "apply", failing)
    cmd = {"bad_ask": manage("question_hold", ask=[]), "no_id": manage("preset_default")}.get(
        kind, manage("mcp_probe", name="demo"))
    result = await machine._handle(cmd)
    assert result.status == ("unknown" if kind == "unexpected" else "error")
    assert "private" not in result.text
    _, fresh, receipt = await runtime.mutation_intent(cmd, "management", {"sid": cmd.sid, "value": cmd.value})
    assert not fresh and receipt["result"] and "private" not in receipt["result"]
    assert (await machine._handle(cmd)).text == result.text
    if kind == "unexpected":
        failing.assert_awaited_once()
    assert len(calls) == int(kind in ("timeout", "oversize"))
    await runtime.close()


@pytest.mark.asyncio
async def test_question_hold_expires_releases_and_stops_on_answer():
    machine, _, runtime, client = modern()
    remaining = 5000

    async def stream(*args):
        yield {"remainingMs": remaining}
        await asyncio.Future()

    client.stream = stream
    clock = dsh_questions.Clock("root", "call", True)
    runtime.features.watch.questions[SID, "ask"] = clock
    timer = clock.observe(client, "browser")
    assert (await anext(timer)).state == "continue"
    assert (await machine._handle(manage("question_hold", browser="other", ask="ask"))).status == "error"
    assert (await machine._handle(manage("question_hold", ask="ask"))).status == "success"
    assert (await anext(timer)).state == "held"
    viewer = clock.observe(client, "other")
    assert (await anext(viewer)).state == "continue"
    await timer.aclose()
    assert not clock.pause("browser", "peer")
    await viewer.aclose()
    assert not clock.held.is_set()
    remaining = 0
    timer = clock.observe(client, "browser")
    assert (await anext(timer)).state == "continue"
    assert (await machine._handle(manage("question_hold", ask="ask"))).status == "error"
    assert await anext(timer, None) is None
    remaining = 5000
    timer = clock.observe(client, "browser")
    assert (await anext(timer)).state == "continue"
    clock.closed.set()
    assert await asyncio.wait_for(anext(timer, None), 0.25) is None
    assert not clock.claims
    await runtime.close()


@pytest.mark.asyncio
async def test_agent_input_invalidates_other_client_confirmation():
    machine, _, runtime, _ = modern()
    registry = runtime.features.terminals.attachments
    first, second = [Attachment(SID, key, "pty", writable=True, agent_terminal=True, control="user",
                                handback_pending=True, generation="peer") for key in ("browser", "other")]
    registry.update(first=first, second=second)
    sent = []

    async def send(frame):
        sent.append(frame)
        second.acks[frame["sequence"]][0].set_result(None)

    second.send = send
    for data in ["\x1b]11;rgb:ffff/ffff/ffff\x1b\\", "\x1b[?25;1$y", "中文"]:
        value = {"type": "write", "data": data, "typed": False}
        assert (await machine._handle(terminal("input", "other", lease="second", value=value))).status == "success"
        assert first.handback_pending == (data != "中文")
    assert [bool(frame.get("typed")) for frame in sent] == [False, False, True]
    registry.clear()
    await runtime.close()


def test_stdio_rejects_embedded_delimiters():
    for arg in ["-y\r", "x\ny", "a\0b"]:
        with pytest.raises(DshError):
            draft({"name": "demo", "transport": "stdio", "command": "node", "args": [arg]})


@pytest.mark.asyncio
async def test_workspace_path_alias_and_invalid_baseline(tmp_path):
    _, _, runtime, client = modern()
    real = tmp_path / "real"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    frame = {"type": "baseline", "value": {"archivedSessionIds": [], "items": [
        {"path": str(alias), "workspaceId": "project", "sessionIds": []}]}}

    async def stream(*args):
        yield frame

    client.stream = stream
    assert await dsh_workspace.destination(runtime, str(real)) == {"workspaceId": "project"}
    frame["type"] = "changed"
    with pytest.raises(DshError):
        await dsh_workspace.destination(runtime, str(real))
    await runtime.close()


@pytest.mark.asyncio
async def test_preset_changed_before_command_refresh_republishes():
    machine, transport, runtime, client = modern()
    await machine._handle(SwitchSession(session_id=SID, engine="dsh", client_id="viewer"))
    ctx = machine.sessions[SID]
    baseline = {"asOfSeq": 1, "values": {"agentPreset": "old", "agentPresetSelectable": True}}
    client.history_baseline = AsyncMock(return_value=baseline)
    runtime.archived = {"root"}
    assert not (await dsh_management.preset_state(runtime, SID))["selectable"]
    runtime.archived.clear()

    async def rpc(name, *args, **kwargs):
        if name == "agentPresets/list":
            return {"presets": [{"id": "new"}]}
        assert name == "agentPresets/select"
        baseline["values"]["agentPreset"] = "new"
        await runtime.projections(ctx, baseline["values"], seq=1)
        return "new"

    client.rpc = rpc
    client.metadata = AsyncMock(return_value={"commands": [{"name": "changed"}]})
    result = await machine._handle(manage("preset_select", id="new", current="old", generation="peer"))
    assert result.status == "success"
    last = [e for e in transport.sent if e.type == "dsh_state"][-1]
    assert last.agent_preset == "new" and [c.name for c in last.commands] == ["changed"]
    await runtime.close()


@pytest.mark.asyncio
async def test_side_status_never_broadcasts():
    _, transport, runtime, client = modern()
    client.summaries = {"root": {"sessionId": "root", "agentAvailable": True},
                        "private": {"sessionId": "private", "origin": "side"}}

    async def events(*args):
        yield {"type": "emit", "event": "api-session/status", "args": ["private", True]}
        raise asyncio.CancelledError

    client.stream = events
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(runtime._events(), 1)
    assert not [e for e in transport.sent if e.type == "session_activity"]
    await runtime.close()


@pytest.mark.asyncio
async def test_activity_recovers_in_same_generation():
    _, _, runtime, client = modern()
    activity = runtime.features.activity
    activity.generation = "peer"
    calls = []

    async def stream(name):
        calls.append(name)
        if len(calls) == 1:
            raise DshError("stream_limit", "busy")
        yield {"type": "baseline", "items": [{"sessionId": "root"}]}
        await asyncio.Future()

    client.stream = stream
    ready = asyncio.Event()
    task = asyncio.create_task(activity._follow(client, "peer", "reading", ready))
    try:
        await asyncio.wait_for(ready.wait(), 2)
        assert "root" in activity.reading and len(calls) == 2
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runtime.close()


@pytest.mark.asyncio
async def test_fork_pagination_ignores_turns_before_descriptor():
    def row(seq, kind):
        return {"type": "event", "event": {"seq": seq, "type": kind}}

    client = SimpleNamespace(
        host_version=AsyncMock(return_value="0.3.0-rc.4"), generation="peer",
        list_sessions=AsyncMock(return_value=[dict(sessionId="kid", origin="subagent", parentSessionId="root")]),
        rpc=AsyncMock(side_effect=[
            {"records": [row(12, "turn/start"), row(13, "turn/end")], "hasMore": True},
            {"records": [row(9, "turn/end"), row(10, "subagent/descriptor"), row(11, "settings")], "hasMore": True},
        ]))
    result = await DshClient.history_snapshot(client, "dsh@kid",
        baseline={"asOfSeq": 13, "values": {"subagent": {"seq": 10}}})
    assert not result["hasMore"] and result["delegated_by"] == "root"
    assert [row["event"]["seq"] for row in result["records"]] == [12, 13]


def test_card_prefixes_and_inline_ticks_across_every_chunk_boundary():
    def render(chunks):
        prior = output = ""
        pending = {}
        for chunk in chunks:
            output += stream_text(pending, 0, chunk, prior)
            prior += chunk
        return output

    ticks = chr(96) * 3
    inline = "inline " + ticks + "action-card\nordinary text\n"
    assert render(list(inline)) == inline
    for prefix in ("- ", "  + ", "42. ", "1) ", ""):
        text = "Intro\n" + prefix + ticks + "action-card\n{payload}\n" + ticks
        assert render(list(text)) == "Intro\n"
        for i in range(len(text)):
            assert render([text[:i], text[i:]]) == "Intro\n"


@pytest.mark.asyncio
async def test_next_question_batch_preserves_only_editor_claim():
    _, _, runtime, client = modern()
    old = dsh_questions.Clock("root", "call", True)
    new = dsh_questions.Clock("root", "call", True)
    released = asyncio.Event()

    async def stream(*args):
        try:
            yield {"remainingMs": 500}
            await asyncio.Future()
        finally:
            released.set()

    client.stream = stream
    first = old.observe(client, "editor")
    await anext(first)
    assert old.pause("editor", "peer")
    assert (await anext(first)).state == "held"
    old.handoff(new)
    old.closed.set()
    finish = asyncio.create_task(anext(first, None))
    await asyncio.sleep(0)
    assert not released.is_set()
    second = new.observe(client, "editor")
    assert (await anext(second)).state == "held"
    await asyncio.wait_for(finish, 0.25)
    assert released.is_set()
    await second.aclose()
    await runtime.close()
