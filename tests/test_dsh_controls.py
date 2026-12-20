"""DSH control boundaries, suspension, and browser-private status streams."""
import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from cc_remote.protocol import ReadDsh, SetDshControl, is_downstream
from cc_remote.wrapper import dsh_connectors, dsh_management, dsh_questions, dsh_workspace
from cc_remote.wrapper.dsh_client import DshError, TESTED_DSH_VERSION
from tests.test_dsh_runtime import setup_runtime
from tests.test_dsh_terminal import cmd as terminal

SID = "dsh@root"


def modern():
    machine, transport, runtime, client = setup_runtime()
    client.generation = "peer"
    client.host_version = AsyncMock(return_value=TESTED_DSH_VERSION)
    return machine, transport, runtime, client


def manage(action, *, sid=SID, browser="browser", **body):
    return SetDshControl(sid=sid, client_id=browser, cmd_id=uuid4().hex, kind="manage",
                         value=json.dumps({"action": action, **body}))


def watch(**body):
    return ReadDsh(sid=SID, client_id="browser", cmd_id=uuid4().hex, kind="diagnostics", query=json.dumps(body))


@pytest.mark.asyncio
async def test_question_clock_claim_lasts_until_release_and_does_not_answer():
    machine, _, runtime, client = modern()
    released = asyncio.Event()

    async def stream(name, args):
        assert name == "userQuestions/attachWait" and args == {"agentId": "root", "callId": "call"}
        try:
            yield {"remainingMs": 1400}
        finally:
            released.set()

    client.stream = stream
    client.rpc = AsyncMock()
    clock = dsh_questions.Clock.from_request("root", {"wait": {"callId": "call", "timed": True}})
    runtime.features.watch.questions[SID, "ask"] = clock
    timer = clock.observe(client)
    assert (await anext(timer)).data == {"ms": 1400}
    wrong = manage("question_hold", ask="ask", sid="dsh@other")
    assert (await machine._handle(wrong)).status == "error"
    control = manage("question_hold", ask="ask")
    assert dsh_management.interactive(control)
    assert (await machine._handle(control)).status == "success"
    assert (await anext(timer)).state == "held"
    assert not released.is_set()
    await timer.aclose()
    assert released.is_set()
    client.rpc.assert_not_awaited()
    await runtime.close()


@pytest.mark.asyncio
async def test_blocking_hold_requires_native_acceptance_and_does_not_become_a_continuation():
    machine, _, runtime, client = modern()
    clock = dsh_questions.Clock.from_request("root", {"timeout": {"id": "deadline"}})
    assert not clock.timed
    assert not dsh_questions.Clock.from_request("root", {"wait": {"callId": "indefinite"}})
    runtime.features.watch.questions[SID, "ask"] = clock
    client.rpc = AsyncMock(side_effect=[False, True])
    for ok in (False, True):
        result = await machine._handle(manage("question_hold", ask="ask"))
        assert (result.status == "success") is ok
        assert clock.held.is_set() is ok
    client.rpc.assert_awaited_with("userQuestions/holdTimeout", {"agentId": "root", "id": "deadline"}, generation="peer")
    await runtime.close()


@pytest.mark.asyncio
async def test_continued_only_excludes_queued_and_revalidates_before_answer():
    machine, _, runtime, client = modern()
    questions = [{"id": "q", "question": "Pick", "multiSelect": True, "options": [{"label": "A"}]}]
    data = {"userQuestions": {"active": [
        {"callId": key, "questions": questions, "state": "open" if key == "blocking" else "continued"}
        for key in ["blocking", "queued", "answerable"]]},
        "inbox": {"next-step": [{"source": {"kind": "user-question-reply", "callId": "queued"}}]}}
    client.history_baseline = AsyncMock(return_value={"values": data})
    client.rpc = AsyncMock(return_value=True)
    assert [row.id for row in await dsh_questions.cards(client, SID)] == ["answerable"]
    for key, generation in [("blocking", "peer"), ("queued", "peer"), ("answerable", "stale")]:
        result = await machine._handle(manage("question_answer", id=key, generation=generation, answers=["A"]))
        assert result.status == "error"
    cmd = manage("question_answer", id="answerable", generation="peer", answers=[["A", "extra"]])
    assert (await machine._handle(cmd)).status == (await machine._handle(cmd)).status == "success"
    client.rpc.assert_awaited_once_with("userQuestions/answer", {"agentId": "root", "callId": "answerable",
        "answer": {"answers": [{"id": "q", "selected": ["A"], "custom": "extra"}]}}, generation="peer")
    await runtime.close()


@pytest.mark.asyncio
async def test_agent_terminal_claims_only_user_input_and_requires_fresh_handback_confirmation():
    machine, _, runtime, client = modern()
    frames = asyncio.Queue()
    sent = []

    async def stream(name, args, *, on_open):
        async def send(frame):
            sent.append(frame)
            await frames.put({"type": "ack", "sequence": frame["sequence"]})
        on_open(send)
        yield {"type": "snapshot", "sequence": 0, "screen": "", "writable": True,
               "info": {"origin": "agent", "control": "user", "state": "running"}}
        while True:
            yield await frames.get()

    client.stream = stream
    client.rpc = AsyncMock(side_effect=["needs-confirmation", "needs-confirmation", "returned"])
    assert (await machine._handle(terminal("attach", id="pty", key="lease"))).status == "success"

    async def hand_back(confirmed, browser="browser"):
        return await machine._handle(terminal("hand_back", browser, id="pty", lease="lease", confirmed=confirmed))

    assert (await hand_back(True)).status == "error"
    assert (await hand_back(False, "other")).status == "error"
    assert (await hand_back(False)).text == "needs-confirmation"
    for typed, data in [(False, "\x1b[5;1R"), (True, "z")]:
        cmd = terminal("input", lease="lease", value={"type": "write", "data": data, "typed": typed})
        assert (await machine._handle(cmd)).status == "success"
        assert bool(sent[-1].get("typed")) is typed
    assert (await hand_back(True)).status == "error"
    assert (await hand_back(False)).text == "needs-confirmation"
    assert (await hand_back(True)).status == "success"
    client.rpc.assert_awaited_with("terminal/handBack", {"agentId": "root", "id": "pty", "confirmed": True},
                                   generation="peer")
    await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["inspect", "install"])
async def test_install_cancel_is_bound_to_caller_and_phase(phase):
    machine, _, runtime, client = modern()
    ready, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def rpc(name, args, **kwargs):
        calls.append((name, args))
        if name == "pluginManager/inspect":
            if phase == "inspect":
                ready.set()
                await cancelled.wait()
            return {"status": "accepted"}
        assert kwargs == {"generation": "peer"}
        if name == "pluginManager/installBundle":
            ready.set()
            await cancelled.wait()
            return {"application": "cancelled"}
        assert name == "pluginManager/cancelInstall"
        assert args["requestId"] == calls[-2][1]["options"]["requestId"]
        cancelled.set()
        return {"status": "cancelled"}

    client.rpc = rpc
    operation = "browser-token"
    start = manage("bundle_install", spec="@example/plugin", operation=operation)
    assert not dsh_management.interactive(start)
    task = asyncio.create_task(machine._handle(start))
    await asyncio.wait_for(ready.wait(), 2)
    wrong = manage("bundle_cancel", browser="other", operation=operation)
    assert (await machine._handle(wrong)).status == "error"
    cmd = manage("bundle_cancel", operation=operation)
    assert dsh_management.interactive(cmd)
    assert (await machine._handle(cmd)).status == "success"
    cancelled.set()
    assert "取消" in (await task).text
    assert not runtime.features.installations
    assert (await machine._handle(manage("bundle_cancel", operation=operation))).status == "error"
    assert len(calls) == (1 if phase == "inspect" else 3)
    await runtime.close()


@pytest.mark.asyncio
async def test_version_exemption_needs_current_full_identity_and_acceptance():
    machine, _, runtime, client = modern()
    version = TESTED_DSH_VERSION
    issue = {"runtimeVersion": version, "name": "@example/tool", "version": "1.1"}
    client.rpc = AsyncMock(side_effect=[
        {"status": "listed", "versions": [{"version": "1.1", "bundle": True, "incompatible": issue}]},
        {"application": "applied"}, {"exemptions": {"@example/tool@1.1": [version]}}, {"application": "applied"}])
    args = {"package": "@example/tool@1.1", "enabled": True, "runtime": version}
    assert (await machine._handle(manage("exemption", **args))).status == "error"
    assert (await machine._handle(manage("exemption", **args, acceptRisk=True))).status == "success"
    args["enabled"] = False
    assert (await machine._handle(manage("exemption", **args))).status == "success"
    client.rpc.assert_awaited_with("pluginManager/setVersionExemption", {"packageVersion": "@example/tool@1.1",
        "runtimeVersion": version, "enabled": False}, generation="peer")
    await runtime.close()


@pytest.mark.asyncio
async def test_private_watch_redacts_configuration_and_only_owner_can_release():
    machine, transport, runtime, client = modern()
    ready = asyncio.Event()

    async def stream(name, args):
        assert name == "pluginEvents/follow"
        yield {"type": "baseline", "config": "secret"}
        yield {"type": "graph", "token": "secret"}
        ready.set()
        await asyncio.Future()

    client.stream = stream
    cmd = watch(watch="plugins")
    await machine._handle(cmd)
    await asyncio.wait_for(ready.wait(), 1)
    frames = [m for m in transport.sent if getattr(m, "request_id", None) == cmd.cmd_id]
    assert [m.items[0].state for m in frames] == ["baseline", "graph"]
    assert all(m.has_more and m.to == cmd.client_id and "secret" not in m.model_dump_json()
               and not is_downstream(m) for m in frames)
    task = next(iter(runtime.features.watch.tasks.values()))
    for different in [{"client_id": "peer"}, {"sid": "dsh@other"}]:
        await machine._handle(watch(stop=True, lease=cmd.cmd_id).model_copy(update=different))
        assert not task.cancelling()
    await machine._handle(watch(stop=True, lease=cmd.cmd_id))
    await asyncio.gather(task, return_exceptions=True)
    assert not runtime.features.watch.tasks and not runtime.features.watch.deadlines
    await runtime.close()


@pytest.mark.parametrize("url", ["http://external.invalid", "https://user:pwd@site", "https://host/path?q=token",
                                   "https://host#key", "https://host:99999", "https://host:abc",
                                   "https://host/\x00", "file:///tmp/file", "https://localhost\\@site"])
def test_connector_rejects_unsafe_or_secret_bearing_urls(url):
    with pytest.raises(DshError):
        dsh_connectors.draft({"name": "server", "url": url, "transport": "streamable-http"})


@pytest.mark.asyncio
async def test_connector_import_revalidates_exact_digest_and_no_raw_configuration_is_forwarded():
    _, _, runtime, client = modern()
    server = {"id": "external", "name": "import", "digest": "d1", "raw": "private", "env": ["private"]}
    client.rpc = AsyncMock(return_value=[{"state": "read", "kind": "codex", "servers": [server]}])
    source = (await dsh_connectors.imports(client))[0]
    assert "private" not in source.model_dump_json()
    server["digest"] = "d2"
    with pytest.raises(DshError, match="来源已变化"):
        await dsh_connectors.manage(client, {"action": "mcp_import", "generation": "peer",
                                            "picks": [{"id": source.id, "digest": "d1"}]})
    assert all(call.args[0] == "connectors/scanImports" for call in client.rpc.await_args_list)
    assert "private" not in dsh_connectors.server_items("mcp", [{
        "name": "test", "configured": True, "status": {"state": "failed", "error": "private"}}])[0].model_dump_json()
    await runtime.close()


@pytest.mark.asyncio
async def test_workspace_archive_rechecks_membership_and_skips_running_private_or_queued_entries():
    machine, _, runtime, client = modern()
    ids = ["root", "next", "busy", "sub", "side", "archived", "queued"]
    items = [{"sessionId": key, "cwd": "/tmp", "running": key == "busy", "origin": {"side": "side", "sub": "subagent"}.get(key)}
             for key in ids]
    client.list_sessions = AsyncMock(return_value=items)

    async def stream(name, args):
        yield {"type": "baseline", "value": {"archivedSessionIds": ["archived"], "items": [
            {"workspaceId": "project", "title": "project", "path": "/tmp", "sessionIds": ids}]}}

    client.stream = stream
    ctx = await runtime.ctx("dsh@queued")
    ctx.queued_queries.append(object())
    live = (await dsh_workspace.read(runtime, SID))[0]
    assert live.data["eligible"] == 2 and live.data["count"] == 4
    assert live.data["includes_current"]
    cmd = {"action": "workspace_archive", "confirm": True, "id": live.id, **live.data}
    items[1]["running"] = True
    with pytest.raises(DshError, match="可归档会话已变化"):
        await dsh_workspace.manage(runtime, SID, cmd)
    items[1]["running"] = False

    async def archive(name, args, **kwargs):
        assert name == "workspace/archiveSession" and kwargs["generation"] == "peer"
        assert runtime.context_lock.locked()
        assert args["request"] == {"sessionId": "root", "stopActivity": False}
        items[1]["running"] = True
        return {"archivedSessionIds": ["root", "archived"]}

    client.rpc = archive
    assert "跳过 1 个" in await dsh_workspace.manage(runtime, SID, cmd)
    ctx.queued_queries.clear()
    await runtime.close()


@pytest.mark.asyncio
async def test_old_host_keeps_cwd_and_does_not_mutate_or_subscribe():
    machine, _, runtime, client = setup_runtime()
    assert await dsh_workspace.destination(client, "/tmp") == {"cwd": "/tmp"}
    assert (await machine._handle(watch(watch="plugins"))).error
    for action in ("workspace_add", "question_answer", "mcp_add", "exemption", "preset_select"):
        assert (await machine._handle(manage(action))).status == "error"
    assert not runtime.features.watch.tasks
    await runtime.close()


@pytest.mark.asyncio
async def test_workspace_listener_rejects_traversal_and_external_symlinks(tmp_path):
    _, _, runtime, client = modern()
    root = tmp_path / "project"
    root.mkdir()
    link = root / "link"
    link.symlink_to(tmp_path / "outside")
    client.history_baseline = AsyncMock(return_value={"values": {"workingDirectory": str(root)}})
    client.rpc = AsyncMock(return_value={"absolutePath": str(link)})
    for path in ("link", "../outside", str(link)):
        with pytest.raises(ValueError):
            await dsh_workspace.watch_path(client, SID, {"path": path})
    client.rpc.assert_awaited_once()
    await runtime.close()
