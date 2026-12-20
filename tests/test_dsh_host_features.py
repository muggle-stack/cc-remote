"""DSH Host read reminders, startup reports, team boundaries and Git sources."""
import asyncio
from uuid import uuid4

import pytest

from cc_remote.protocol import ReadDsh
from cc_remote.wrapper.dsh_client import DshClient, DshError, TESTED_DSH_VERSION
from cc_remote.wrapper.dsh_plugins import git_index, public_url, sources_revision
from tests.test_dsh_022 import command
from tests.test_dsh_runtime import setup_runtime


async def modern():
    return TESTED_DSH_VERSION


def read(kind="diagnostics", query="session-activity", **fields):
    return ReadDsh(sid="dsh@root", kind=kind, query=query, client_id="browser", cmd_id=uuid4().hex, **fields)


def record(native, turn=4):
    return {"sessionId": native, "completedTurn": turn, "readTurn": 2, "manualUnread": False,
            "failed": False, "internal": "not-for-web"}


def activity_runtime():
    machine, _, runtime, client = setup_runtime()
    client.host_version = modern
    client.generation = "peer"
    client.summaries.update(root={"sessionId": "root"}, private={"sessionId": "private", "origin": "side"},
                            child={"sessionId": "child", "origin": "subagent", "parentSessionId": "private"})
    client.frames = {name: asyncio.Queue() for name in ("sessionStatus/follow", "sessionAutoResume/watch")}

    async def stream(endpoint):
        client.calls.append(("stream", endpoint))
        while True:
            frame = await client.frames[endpoint].get()
            if frame is None:
                raise DshError("unsupported", "not-for-web")
            yield frame

    async def rpc(endpoint, args, *, generation):
        assert generation == client.generation
        client.calls.append((endpoint, args))

    client.stream, client.rpc = stream, rpc
    return machine, runtime, client


@pytest.mark.asyncio
async def test_reading_shares_one_baseline_pages_and_does_not_mark_unseen_turns():
    machine, runtime, client = activity_runtime()
    client.summaries.update({str(n): {"sessionId": str(n)} for n in range(300)})
    client.frames["sessionStatus/follow"].put_nowait({"type": "baseline", "items": [
        record(n) for n in [*client.summaries, "missing"]]})
    client.frames["sessionAutoResume/watch"].put_nowait(None)
    try:
        first, duplicate = await asyncio.gather(machine._handle(read()), machine._handle(read()))
        assert first.items == duplicate.items and len(first.items) == 256 and first.has_more
        second = await machine._handle(read(before_seq=first.next_seq))
        assert not second.has_more
        all_items = first.items[1:] + second.items[1:]
        assert len(all_items) == len({i.id for i in all_items}) == 301
        assert all(i.sid not in {"dsh@private", "dsh@child", "dsh@missing"} for i in all_items)
        assert "not-for-web" not in first.model_dump_json()
        assert first.items[0].data["reading"] and not first.items[0].data["recovery"]
        assert sum(c[0] == "stream" for c in client.calls) == 2
        client.frames["sessionStatus/follow"].put_nowait({"type": "changed", "state": record("root", 5)})
        async with asyncio.timeout(1):
            while runtime.features.activity.reading["root"]["completedTurn"] != 5:
                await asyncio.sleep(0)
        for turn in [True, -1, 6, "5"]:
            assert (await machine._handle(command("session_read", mark="read", throughTurn=turn, generation="peer"))).status == "error"
        old_view = command("session_read", mark="acknowledge", throughTurn=4, generation="peer")
        for _ in range(2):
            assert (await machine._handle(old_view)).status == "success"
        assert [c[1] for c in client.calls if c[0] == "sessionStatus/mark"] == [
            {"sessionId": "root", "action": {"type": "acknowledge", "throughTurn": 4}}]
        client.generation = "replacement"
        assert (await machine._handle(command("session_read", mark="unread", generation="peer"))).status == "error"
        client.frames["sessionStatus/follow"].put_nowait({"type": "baseline", "items": []})
        client.frames["sessionAutoResume/watch"].put_nowait(None)
        assert len((await machine._handle(read())).items) == 1
    finally:
        await runtime.close()
    assert not runtime.features.activity.tasks


@pytest.mark.asyncio
async def test_startup_decision_bound_to_public_sessions_current_host_and_exact_status():
    machine, runtime, client = activity_runtime()
    client.frames["sessionStatus/follow"].put_nowait(None)
    root = {"sessionId": "root", "status": "awaiting-decision", "title": "not-for-web"}
    private = {"sessionId": "private", "status": "failed", "error": "not-for-web"}
    previous = {**root, "status": "resumed"}
    view = {"items": [root, private], "previousRun": "unsettled", "earlierRuns": [
        {"runId": "hidden", "startedAt": 10, "items": [private, previous]},
        {"runId": "visible", "startedAt": 20, "items": [previous]}]}
    client.frames["sessionAutoResume/watch"].put_nowait(view)
    try:
        page = await machine._handle(read())
        assert "not-for-web" not in page.model_dump_json()
        header, current, report = page.items
        assert not header.data["reading"] and header.data["recovery"] and header.data["unsettled"]
        assert current.sid == "dsh@root" and report.state == "report" and report.data["count"] == 1
        def decide(choice, status=None, report=None):
            return command("recovery_decide", choice=choice, status=status, report=report, generation="peer")
        for cmd in (decide("resume", "queued"), decide("dismiss", "resumed"), decide("acknowledge", report="hidden")):
            assert (await machine._handle(cmd)).status == "error"
        runtime.archived.add("root")
        assert (await machine._handle(decide("resume", current.state))).status == "error"
        runtime.archived.clear()
        cmd = decide("resume", current.state)
        assert (await machine._handle(cmd)).status == (await machine._handle(cmd)).status == "success"
        assert (await machine._handle(decide("acknowledge", report=report.id))).status == "success"
        assert [c for c in client.calls if c[0].endswith("/decide")] == [
            ("sessionAutoResume/decide", {"decision": {"resume": ["root"], "dismiss": []}}),
            ("sessionAutoResume/decide", {"decision": {"resume": [], "dismiss": [], "acknowledge": ["visible"]}})]
        assert not any(c[0] == "session/prompt" for c in client.calls)
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_team_requires_root_direct_continuable_child_and_current_model():
    machine, _, runtime, client = setup_runtime()
    client.host_version = modern
    client.generation = "peer"
    client.summaries.update(root={"sessionId": "root", "agentAvailable": True},
        child={"sessionId": "child", "parentSessionId": "root", "origin": "subagent"},
        foreign={"sessionId": "foreign", "parentSessionId": "other", "origin": "subagent"})
    children = [{"id": "child", "mode": "continuable"}, {"id": "foreign", "mode": "continuable"}]
    team = {"enabled": False, "tasks": [{"id": "1", "subject": "检查代码", "status": "pending",
            "ownerName": "tester", "private": "not-for-web", "blockedBy": ["2"]}]}
    saved = []
    original = client.rpc

    async def rpc(endpoint, args=None, *, generation=None):
        if endpoint == "session/projections":
            return {"kind": "sequenced", "values": {"subagentCatalog": children, "agentTeam": team}}
        if endpoint == "models/catalog":
            return client.catalog
        if generation:
            assert generation == "peer"
            saved.append((endpoint, args))
            return {"selected": args.get("request")}
        return await original(endpoint, args)

    client.rpc = rpc
    client.list_subagents = DshClient.list_subagents.__get__(client)
    try:
        page = await machine._handle(read("subagents", "team"))
        board, child, foreign = page.items
        assert board.data["tasks"][0]["blockedBy"] == ["2"] and "not-for-web" not in page.model_dump_json()
        assert child.data["generation"] == "peer" and foreign.data is None
        children.extend({"id": f"agent-{index}", "mode": "one-shot"} for index in range(254))
        first = await machine._handle(read("subagents", "team"))
        assert len(first.items) == 256 and first.has_more and first.next_seq == 255
        last = await machine._handle(read("subagents", "team", before_seq=first.next_seq))
        assert not last.has_more and [r.id for r in last.items] == ["agent-253"]
        assert (await machine._handle(command("team_enabled", enabled=True, generation="peer"))).status == "success"
        client.summaries["root"]["origin"] = "subagent"
        assert (await machine._handle(command("team_enabled", enabled=True, generation="peer"))).status == "error"
        def select(target="child", model="dsh:deepseek-official:deepseek-flash", effort="off"):
            return command("child_model", generation="peer", child="dsh@" + target, model=model, effort=effort)
        for cmd in (select("foreign"), select("missing"), select(model="dsh:unknown:x"), select(effort="bad")):
            assert (await machine._handle(cmd)).status == "error"
        children[0]["mode"] = "one-shot"
        assert (await machine._handle(select())).status == "error"
        children[0]["mode"] = "continuable"
        assert (await machine._handle(select())).status == "success"
        assert saved == [("agentTeams/setEnabled", {"agentId": "root", "enabled": True}),
            ("subagents/selectModelByUser", {"request": {"childSessionId": "child", "provider": "deepseek-official",
                                                         "model": "deepseek-flash", "reasoningEffort": "off"}})]
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_legacy_host_omits_new_controls_and_never_opens_new_streams():
    machine, _, runtime, client = setup_runtime()
    try:
        assert not (await machine._handle(read())).items
        assert not (await machine._handle(read("subagents", "team"))).items
        assert (await machine._handle(command("team_enabled", enabled=True))).status == "error"
        async def rpc(endpoint, args=None):
            assert endpoint == "pluginMarket/listIndexes"
            return []
        client.rpc = rpc
        assert (await machine._handle(command("market_source_add", git=True, url="https://example.test/team.git",
                                              revision=sources_revision([])))).status == "error"
    finally:
        await runtime.close()


def test_git_index_matches_native_keys():
    assert git_index("git@github.com:org/repo", "目录/plugins.json", "release/one") == (
        "git+ssh://git@github.com/org/repo.git?path=%E7%9B%AE%E5%BD%95%2Fplugins.json&ref=release%2Fone")
    assert git_index("https://github.com/Org/Repo/", "index.json", "AB" * 20) == (
        "git+https://github.com/Org/Repo.git?ref=" + "ab" * 20)
    source = "git+ssh://git@git.test:2222/group/sub/repo.git?path=m%2Fi.json&ref=v1"
    assert public_url(source) == source


@pytest.mark.parametrize("url", [
    "git+https://name:secret@host/x", "git+https://host/x?token=bad", "git+https://host/x#private",
    "git+ssh://git:secret@host/x", "git+ssh://host/x", "git+file:///tmp/repo", "git+https://host/x?ref=HEAD",
    "git+https://host/x?path=..%2Ffoo", "git+https://host/x?ref=a&ref=b", "git+https://host/x?ref=bad..ref",
    "git+https://host/x?ref=--upload-pack", "git+https://host/x?path=%2Fetc", "git+https://host/x?path=a%5Cb",
])
def test_unsupported_or_private_git_sources_never_reach_page(url):
    assert public_url(url) is None
    with pytest.raises(ValueError):
        git_index(url)
