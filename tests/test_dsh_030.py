"""Both pinned DSH Hosts share one UI but have different native contracts."""
import json
from uuid import uuid4

import pytest

from cc_remote.protocol import ActDshSubagent, GetTurnNavigation, ListSessions, ReadDsh
from cc_remote.wrapper import dsh_management, dsh_plugins, dsh_schedules
from cc_remote.wrapper.dsh_card_blocks import card_answer
from cc_remote.wrapper.dsh_client import (
    LEGACY_DSH_VERSION, TESTED_DSH_VERSION, DshError, model_catalog,
)
from cc_remote.wrapper.dsh_stream import DshProjection
from tests.test_dsh_022 import command
from tests.test_dsh_client import Host
from tests.test_dsh_runtime import setup_runtime
from tests.test_dsh_stream import record, user


@pytest.mark.asyncio
async def test_model_route_tracks_validated_peer_and_rejects_mismatched_metadata():
    host = Host()
    client = host.client()
    version = LEGACY_DSH_VERSION
    calls = []

    async def metadata(route, params):
        calls.append(route)
        return {"contract": 3, "version": version, **params}

    client.read_route = metadata
    try:
        await model_catalog(client)
        await model_catalog(client)
        assert calls == ["/api/cc-remote.catalog"]
        assert host.calls == [("session/modelCatalog", {})] * 2
        version = TESTED_DSH_VERSION
        with pytest.raises(DshError, match="版本或连接"):
            await client.metadata("dsh@root")
        peer = await client._connection()
        await peer.socket.close()
        await peer.reader
        await client.metadata("dsh@root")
        await model_catalog(client)
        assert host.calls[-1] == ("models/catalog", {})
        version = "0.3.0-rc.99"
        for operation in (client.draft_catalog("/tmp"), client.metadata("dsh@root")):
            with pytest.raises(DshError) as error:
                await operation
            assert error.value.code == "metadata_required"
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["stop", "steer", "queue"])
async def test_child_controls_require_direct_ownership_and_send_no_parent_fields(action):
    machine, _, runtime, client = setup_runtime()
    client.host_version = modern
    writes = []
    child = {"id": "child", "mode": "continuable", "available": False}

    async def children(sid):
        return {"parentAvailable": False, "entries": [child]}

    async def rpc(endpoint, args=None):
        writes.append((endpoint, args))
        return {"accepted": True, "messageId": "receipt"}

    client.list_subagents, client.rpc = children, rpc

    async def controllable():
        result = await machine._handle(ReadDsh(sid="dsh@root", kind="subagents", cmd_id=uuid4().hex))
        return result.items[0].controllable

    def request():
        return ActDshSubagent(sid="dsh@root", target_sid="dsh@child", action=action, prompt="hi",
                               cmd_id=uuid4().hex, client_id="browser")

    assert not await controllable()
    assert (await machine._handle(request())).status == "error"
    assert not writes
    child["available"] = True
    assert await controllable()
    cmd = request()
    assert (await machine._handle(cmd)).status == "success"
    if action == "stop":
        assert writes == [("subagents/interruptByUser", {"childSessionId": "child"})]
    else:
        assert writes == [("subagents/prompt", {"request": {
            "requestId": cmd.cmd_id, "childSessionId": "child", "delivery": action,
            "content": [{"type": "text", "text": "hi"}]}})]
    await runtime.close()


async def modern():
    return TESTED_DSH_VERSION


@pytest.mark.parametrize("sender", ["root", "other"])
def test_parent_relay_only_establishes_the_initial_child_task(sender):
    p = DshProjection()
    p.delegated_by = "root"
    record(p, "turn/start", {"turn": 1})
    payload = {"source": {"kind": "agent-message", "form": "relay", "senderSessionId": sender},
               "content": [{"type": "text", "text": "Agent lead sent a message: "}, {"type": "text", "text": "task"}]}
    frames = record(p, "user/message", payload)
    assert [f.prompt for f in frames if f.type == "user_msg"] == (["task"] if sender == "root" else [])
    assert not any(f.type == "user_msg" for f in record(p, "user/message", payload))
    assert user(p, "human")[0].prompt == "human"


def proposal():
    return {"action": "enable_official_plugin", "title": "终端", "brief": "启用终端", "details": {"name": "term"}}


def answer(text):
    return {"turn": 1, "step": 2, "message": {"id": "card", "content": [{"type": "text", "text": text}]}}


def test_only_exact_admitted_card_is_hidden_and_provisional_json_does_not_flash():
    p = DshProjection()
    p.card_proposals = {"card": {**proposal(), "cardId": "card", "turn": 1}}
    record(p, "turn/start", {"turn": 1})
    user(p, "request")
    p.frame({"type": "start", "attemptId": "a", "turn": 1, "step": 2, "revision": 1})
    parts = ["正文\n\n`", "``act", "ion-card\n", json.dumps(proposal()), "\n```"]
    for i, text in enumerate(parts):
        frames = p.frame({"type": "chunk", "attemptId": "a", "revision": 2+i, "index": i,
                          "chunk": {"type": "text-delta", "index": 0, "text": text}})
        assert all(f.text.strip() == "正文" for f in frames if f.type == "delta")
    data = answer("".join(parts))
    result = record(p, "assistant/message", data)
    assert [f.text for f in result if f.type == "delta" and f.channel == "final"] == ["正文"]
    assert card_answer({**data, "turn": 2}, p.card_proposals) is None
    assert card_answer({**data, "interrupted": True}, p.card_proposals) is None
    assert card_answer(data, {}) is None
    invalid = {**proposal(), "details": {"name": []}}
    invalid_card = {"card": {**invalid, "turn": 1, "cardId": "card"}}
    assert card_answer(answer("~~~action-card\n" + json.dumps(invalid) + "\n~~~"), invalid_card) is None
    assert card_answer(answer("~~~~md\n" + "".join(parts) + "\n~~~~"), p.card_proposals) is None
    assert card_answer(answer("```action-card\ninvalid\n```"), p.card_proposals) is None
    assert card_answer(answer(("".join(parts) + "\n") * 2), p.card_proposals)[0]["text"].count("action-card") == 1


@pytest.mark.asyncio
async def test_native_card_stays_with_steered_turn_and_validates_write_identity():
    machine, _, runtime, client = setup_runtime()
    client.host_version = modern
    client.summaries["root"] = {"sessionId": "root", "agentAvailable": True}
    cards = {"proposals": {"card": {**proposal(), "cardId": "card", "turn": 1}}, "decisions": {}}
    writes = []
    events = [("turn/start", {"turn": 1}), ("user/message", {"source": {"kind": "user"}, "content": []}),
              ("user/message", {"source": {"kind": "user"}, "content": []}),
              ("assistant/message", answer("正文\n~~~action-card\n" + json.dumps(proposal()) + "\n~~~"))]

    async def snapshot(*args, **kwargs):
        return {"records": [{"event": {"seq": i, "type": kind, "data": data}} for i, (kind, data) in enumerate(events)]}

    async def rpc(endpoint, args=None):
        if endpoint == "session/projections":
            return {"kind": "sequenced", "values": {"actionCards": cards}}
        if endpoint == "pluginManager/listBundles":
            return [{"name": "term", "official": True, "optional": True}]
        assert endpoint == "actionCards/act"
        writes.append(args)
        return {"status": "settled", "decision": {"cardId": "other", "action": proposal()["action"], "phase": "enabled"}}

    client.rpc, client.history_snapshot = rpc, snapshot
    rows = (await machine._handle(ReadDsh(sid="dsh@root", kind="plugins", query="recommendations", cmd_id="read"))).items
    assert [(r.id, r.data["owner"]) for r in rows] == [("card", "dsh-seq-2")]
    cmd = command("recommendation", call="card", verb="enable")
    assert (await machine._handle(cmd)).status == "unknown"
    assert (await machine._handle(cmd)).status == "unknown"
    cards["decisions"]["card"] = {"phase": "dismissed"}
    assert (await machine._handle(command("recommendation", call="card", verb="enable"))).status == "error"
    assert writes == [{"agentId": "root", "cardId": "card", "verb": "enable"}]
    await runtime.close()


@pytest.mark.asyncio
async def test_native_side_omitted_from_targets_mentions_search_and_schedule_cleanup():
    machine, _, runtime, client = setup_runtime()
    rows = [{"sessionId": key, "origin": origin, "running": False, "updatedAt": 1, "agentAvailable": True,
             "label": key, "mention": "@" + key} for key, origin in
            [("root", None), ("other", "branch"), ("private", "side")]]
    rows.extend({"sessionId": child, "parentSessionId": parent, "origin": "subagent", "cwd": "/tmp"}
                for child, parent in (("nested", "child"), ("child", "private")))
    client.summaries.update({r["sessionId"]: r for r in rows})

    async def rpc(endpoint, args=None):
        if endpoint == "session/search":
            return {"items": rows}
        if endpoint == "sessionReferenceResolver/candidates":
            return rows
        if endpoint == "fileReferences/list":
            return []
        assert endpoint == "schedule/catalog"
        return [{"id": row["sessionId"], "target": {"kind": "session", "sessionId": row["sessionId"]}} for row in rows]

    client.rpc = rpc
    sidebar = await machine._handle(ListSessions(engine="dsh", client_id="c", cmd_id="list"))
    assert [s.session_id for s in sidebar.sessions] == ["dsh@root", "dsh@other"]
    for kind, query in [("search", "x"), ("references", "x"), ("schedules", "sessions")]:
        read = await machine._handle(ReadDsh(sid="dsh@root", kind=kind, query=query, cmd_id=uuid4().hex))
        assert [r.sid or r.id for r in read.items] == ["dsh@root", "dsh@other"]
    assert [s["id"] for s in await dsh_schedules.catalog(runtime)] == ["root", "other"]
    navigation = await machine._handle(GetTurnNavigation(session_id="dsh@private", client_id="viewer", request_id="nav",
        revision=machine.instance_id, before="dsh-seq-1"))
    assert navigation.status == "error"
    with pytest.raises(DshError):
        await runtime.session_cwd("dsh@nested")
    await runtime._question({"eventId": "q", "agentId": "nested"}, "client")
    assert "q" not in runtime.question_progress and "q" not in runtime.question_clients
    assert not machine.sessions and not any(call[0] == "snapshot" for call in client.calls)
    with pytest.raises(DshError):
        await dsh_schedules.target(runtime, {"kind": "session", "sid": "dsh@private"})
    host = Host()
    host.answers["session/list"] = {"items": rows}
    native_client = host.client()
    try:
        for invisible in ("private", "child", "nested"):
            with pytest.raises(DshError, match="原生侧聊"):
                await native_client.check_session("dsh@" + invisible)
        await native_client.check_session("dsh@other")
        assert len(host.calls) == 1
    finally:
        await native_client.close()
        await runtime.close()


@pytest.mark.parametrize(("fields", "method"), [
    ({"updatable": True}, "registry"), ({"update": "registry"}, "registry"), ({"update": "git"}, "git"),
    ({"update": "unknown", "updatable": True}, None), ({"update": "git", "readOnlyReason": "locked"}, None),
    ({}, None),
])
def test_bundle_sources_are_projected_without_native_urls(fields, method):
    item = dsh_management.bundle_item({"name": "pkg", "source": "private", **fields})
    assert item.data["update"] == method and item.data["updatable"] is bool(method)
    assert "private" not in json.dumps(item.data)


@pytest.mark.asyncio
async def test_git_market_revalidates_pin_compatibility_and_installation_before_mutation():
    machine, _, runtime, client = setup_runtime()
    source = {"url": "https://example.invalid/market"}
    bundle = {"name": "pkg", "update": "git", "version": "1.0.0", "source": "installed"}
    version = {"version": "1.1.0", "install": {"spec": "git+https://example.invalid/a/b.git#" + "a"*40},
               "update": True, "compatibility": {"compatible": True}}
    writes = []

    async def rpc(endpoint, args=None):
        if endpoint == "pluginMarket/listIndexes":
            return [source]
        if endpoint == "pluginMarket/search":
            assert args["url"] == source["url"]
            return {"entries": [{"name": "pkg", "versions": [version, {**version, "version": "2.0.0", "update": False}]}]}
        if endpoint == "pluginManager/listBundles":
            return [bundle]
        assert endpoint == "pluginManager/updateBundle"
        writes.append(args)
        return {"step": "install", "result": {"application": "applied"}}

    client.rpc = rpc
    query = {"name": "pkg", "git": True, "source": dsh_plugins.source_id(source)}
    result = await machine._handle(ReadDsh(sid="dsh@root", kind="bundles", cmd_id=uuid4().hex,
        query=json.dumps({"versions": True, **query})))
    assert [r.id for r in result.items] == ["1.1.0"] and "example.invalid" not in result.model_dump_json()
    body = {**query, "version": "1.1.0", "revision": result.items[0].data["revision"], "spec": "browser-injection"}
    for obj, field, changed in [(version, "update", False), (version["compatibility"], "compatible", False),
                                (version["install"], "spec", "changed"), (bundle, "source", "different"),
                                (bundle, "update", "registry")]:
        old = obj[field]
        obj[field] = changed
        assert (await machine._handle(command("bundle_update", **body))).status == "error"
        obj[field] = old
    assert not writes
    assert (await machine._handle(command("bundle_update", **body))).status == "success"
    assert len(writes) == 1 and writes[0]["options"]["spec"] == version["install"]["spec"]
    assert "registry" not in writes[0]["options"]
    await runtime.close()
