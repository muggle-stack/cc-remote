"""Read-only settings projection for live and historical child cards."""
import json
import os
from types import SimpleNamespace

import pytest
from claude_agent_sdk.types import AssistantMessage, TextBlock, ToolResultBlock, ToolUseBlock, UserMessage

from cc_remote.protocol import GetAgentSettings, deserialize, serialize
from cc_remote.wrapper import codex_agent_activity
from cc_remote.wrapper.agent_settings import claude_settings
from cc_remote.wrapper.claude_agents import ClaudeAgentRegistry
from cc_remote.wrapper.codex_agent_activity import CodexAgentActivity
from cc_remote.wrapper.stream import public_agent_run_id
from tests.test_codex_agent_activity import append, boundary, catalog, compress_catalog
from tests.test_codex_agents import rollout, task
from tests.test_multisession import _mk_ctx, _mk_machine


def claude_child(tmp_path, child, tool, *rows):
    root = tmp_path / "session" / "subagents"
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"agent-{child}.jsonl"
    path.with_suffix(".meta.json").write_text(json.dumps({"toolUseId": tool, "model": "requested"}))
    path.write_text("".join(json.dumps({
        "agentId": child, "sessionId": "session", "type": "assistant",
        "isSidechain": True, "uuid": "last", **row,
    }) + "\n" for row in rows))
    return public_agent_run_id(tool)


def test_claude_batch_takes_effective_pair_from_same_child_row(tmp_path):
    key = claude_child(tmp_path, "one", "tool-1",
                       {"message": {"model": "old"}, "effort": "medium"},
                       {"message": {"model": "sonnet-5-5", "content": "SECRET"}, "effort": "low",
                        "perTurnEffort": "high"},
                       {"message": {"model": "<synthetic>"}, "effort": "low"},
                       {"sessionId": "other", "message": {"model": "foreign"}})
    second = claude_child(tmp_path, "two", "tool-2",
                          {"message": {"model": "old"}, "effort": "high"},
                          {"message": {"model": "haiku"}})
    third = claude_child(tmp_path, "three", "tool-3",
                         {"message": {"model": "inherit"}, "effort": "low"})
    result = claude_settings("session", str(tmp_path / "session.jsonl"), {key, second, third}, {})
    assert result[key].model_dump() == {"model": "sonnet-5-5", "effort": "high"}
    assert result[second].model_dump() == {"model": "haiku", "effort": None}
    assert result[third].model_dump() == {"model": None, "effort": "low"}
    assert "SECRET" not in str(result)
    result = claude_settings("session", str(tmp_path / "session.jsonl"), {key},
                             {key: ("new", "unflushed", "one")})
    assert result[key].model_dump() == {"model": "new", "effort": None}


def agent_result(child="one", tool="tool-1", **info):
    return {
        "type": "user", "sessionId": "session", "isSidechain": False,
        "message": {"content": [{"type": "tool_result", "tool_use_id": tool}]},
        "toolUseResult": {"status": "completed", "agentId": child, **info},
    }


def test_claude_missing_sidecar_uses_native_ids_not_dispatch_or_sibling(tmp_path):
    path = tmp_path / "session.jsonl"
    key = claude_child(tmp_path, "one", "tool-1",
                       {"message": {"model": "actual"}, "effort": "low"},
                       {"message": {"model": "noise"}, "isApiErrorMessage": True},
                       {"message": {"model": "noise"}, "isMeta": True})
    (tmp_path / "session/subagents/agent-one.meta.json").unlink()
    assert not claude_settings("session", str(path), {key}, {})
    live = {key: ("actual", "last", "one")}
    assert claude_settings("session", str(path), {key}, live)[key].effort == "low"
    second = public_agent_run_id("tool-2")
    third = public_agent_run_id("tool-3")
    rows = [
        agent_result(resolvedModel="initial", effort="high"),
        agent_result("two", "tool-2", resolvedModel="first", modelsUsed=["first", "last"]),
        agent_result("three", "tool-3", status="async_launched", resolvedModel="background"),
        dict(agent_result("other"), sessionId="other"),
        dict(agent_result("other"), isSidechain=True),
    ]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    result = claude_settings("session", str(path), {key, second, third}, {})
    assert result[key].model_dump() == {"model": "actual", "effort": "low"}
    assert result[second].model_dump() == {"model": "last", "effort": None}
    assert result[third].model == "background"
    # A tool's ambiguous agent binding must not pick either file.
    with path.open("a") as stream:
        stream.write(json.dumps(agent_result("conflict", resolvedModel="fake")) + "\n")
    assert not claude_settings("session", str(path), {key}, {})


def test_claude_parent_lookup_bounded_and_conflicting_identity_rejected(tmp_path):
    path = tmp_path / "session.jsonl"
    key = public_agent_run_id("tool-1")
    result = agent_result(resolvedModel="actual")
    path.write_text(json.dumps(result) + "\n" + "x" * (513 * 1024) + "\n")
    assert not claude_settings("session", str(path), {key}, {})
    path.write_text(json.dumps(result) + "\n")
    assert not claude_settings("session", str(path), {key}, {key: (None, None, "foreign")})
    claude_child(tmp_path, "one", "other-tool", {"message": {"model": "other"}})
    assert not claude_settings("session", str(path), {key}, {})
    result["message"]["content"].append({"type": "tool_result", "tool_use_id": "tool-2"})
    result["toolUseResult"]["agentId"] = "two"
    path.write_text(json.dumps(result) + "\n")
    assert not claude_settings("session", str(path), {key}, {})


@pytest.mark.asyncio
async def test_claude_card_gets_socket_scoped_model_changes_without_subscribing_to_text(monkeypatch):
    machine, transport = _mk_machine()
    ctx = _mk_ctx("session", "session")
    machine.sessions[ctx.key] = ctx
    registry = ctx.claude_agents = ClaudeAgentRegistry(64000)
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: None)
    key = public_agent_run_id("child")
    registry.route(AssistantMessage(content=[ToolUseBlock(
        id="child", name="Agent", input={"model": "requested", "effort": "high"})], model="parent"))
    cmd = GetAgentSettings(session_id=ctx.key, client_id="browser", request_id="one", run_ids=[key],
                           owner_id="account", route_id="socket")
    assert not (await machine._handle_get_agent_settings(cmd)).items
    cmd.request_id = "two"
    await machine._handle_get_agent_settings(cmd)
    transport.sent.clear()

    async def send(msg):
        await machine._publish_claude_agent_route(ctx, registry.route(msg))

    await send(UserMessage(content=[ToolResultBlock(tool_use_id="child", content="ok")],
                           tool_use_result={"agentId": "private-agent", "status": "async_launched",
                                            "resolvedModel": "launched"}))
    for model in ("launched", "<synthetic>", "launched", "switched"):
        await send(AssistantMessage(content=[TextBlock(text="PRIVATE")],
                                    model=model, parent_tool_use_id="child"))
    assert [m.items[key].model for m in transport.sent] == ["launched", "launched", "switched"]
    for m in transport.sent:
        assert (m.request_id, m.to, m.route_id, m.owner_id) == ("two", "browser", "socket", "account")
        assert m.items[key].effort is None
        assert "PRIVATE" not in serialize(m) and "private-agent" not in serialize(m)
        assert "unsupported" not in serialize(m)
    run = registry.snapshot(key)
    assert not run.subscribers
    run.settings_readers["socket"].expires = 0
    await send(AssistantMessage(content=[], model="later", parent_tool_use_id="child"))
    assert not run.settings_readers and len(transport.sent) == 3


@pytest.mark.asyncio
async def test_live_claude_settings_are_requester_scoped(monkeypatch):
    machine, _ = _mk_machine()
    ctx = _mk_ctx("session", "session")
    machine.sessions[ctx.key] = ctx
    ctx.claude_agents = ClaudeAgentRegistry(64000)
    ctx.claude_agents.route(AssistantMessage(content=[TextBlock(text="PRIVATE")],
                                            model="sonnet-5-5", parent_tool_use_id="child"))
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: None)
    key = public_agent_run_id("child")
    cmd = GetAgentSettings(session_id=ctx.key, client_id="browser", request_id="one", run_ids=[key],
                           owner_id="account", route_id="socket")
    result = await machine._handle_get_agent_settings(deserialize(serialize(cmd)))
    assert result.to == "browser" and result.request_id == "one"
    assert result.owner_id == "account" and result.route_id == "socket"
    assert result.items[key].model == "sonnet-5-5" and result.items[key].effort is None
    assert "PRIVATE" not in serialize(result)
    assert not ctx.claude_agents.snapshot(key).subscribers
    ctx.space = "work"
    assert not (await machine._handle_get_agent_settings(cmd)).items


def context(turn, model, effort):
    return "turn_context", {"turn_id": turn, "model": model, "effort": effort}


@pytest.mark.parametrize("compressed", [True, False])
def test_codex_settings_exclude_copied_and_old_context(tmp_path, compressed):
    catalog(tmp_path, "root", rows=[task("p")])
    path = catalog(tmp_path, "child", "root", rows=[
        task("p"), context("p", "parent", "high"), boundary("child"),
        task("own"), context("own", "actual", "medium"), context("p", "copied", "high")])
    reader = CodexAgentActivity()
    key = "codex-agent:child"
    assert reader.read(tmp_path, {"root"})["root"]
    assert reader.settings(tmp_path, "root", [key])[key].model_dump() == {"model": "actual", "effort": "medium"}
    append(path, task("new"))
    assert not reader.settings(tmp_path, "root", [key])
    append(path, context("new", "switched", None))
    if compressed:
        compress_catalog(tmp_path, "child", path)
    assert reader.settings(tmp_path, "root", [key])[key].model_dump() == {"model": "switched", "effort": None}
    assert not reader.settings(tmp_path, "wrong", [key])


@pytest.mark.parametrize("compressed", [False, True])
def test_cold_settings_resume_without_starving_later_cards(tmp_path, monkeypatch, compressed):
    monkeypatch.setattr(codex_agent_activity, "_READ_BUDGET", 2048)
    big, small = "codex-agent:big", "codex-agent:small"
    path = catalog(tmp_path, "big", "root", rows=[
        boundary("big"), task("early"), context("early", "stale", "low"),
        *[("response_item", {"output": "x" * 400})] * 5,
        task("last"), context("last", "actual", "high")])
    if compressed:
        compress_catalog(tmp_path, "big", path)
    catalog(tmp_path, "small", "root", rows=[
        boundary("small"), task("two"), context("two", "normal", "medium")])
    reader = CodexAgentActivity()
    first = reader.settings(tmp_path, "root", [big, small])
    assert list(first) == [small] and first[small].model == "normal"
    assert not reader._cursors
    # An unrelated resident refresh must neither expose nor evict a cold scan.
    assert reader.read(tmp_path, {"other"}) == {"other": []}
    assert not reader.settings(tmp_path, "wrong", [big])
    assert reader.settings(tmp_path, "root", [big])[big].model_dump() == {"model": "actual", "effort": "high"}
    assert not reader._cursors


@pytest.mark.parametrize("copied", [False, True])
def test_cold_legacy_settings_wait_for_the_whole_parent(tmp_path, monkeypatch, copied):
    monkeypatch.setattr(codex_agent_activity, "_READ_BUDGET", 1024)
    catalog(tmp_path, "root", rows=[*[task(f"p{i}") for i in range(22)], task("own" if copied else "other")])
    catalog(tmp_path, "child", "root", rows=[
        task("own"), context("own", "actual", "low"),
        *[("response_item", {"text": "x" * 300})] * 3])
    key = "codex-agent:child"
    reader = CodexAgentActivity()
    for _ in range(3):
        scanning = []
        assert not reader.settings(tmp_path, "root", [key], scanning=scanning)
        assert scanning == [key]
    scanning = []
    final = reader.settings(tmp_path, "root", [key], scanning=scanning)
    assert not scanning
    if copied:
        assert not final
    else:
        assert final[key].model == "actual"
    assert not reader._cursors


def test_cold_settings_bound_cursors_and_invalidate_rewrites(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_agent_activity, "_READ_BUDGET", 512)
    monkeypatch.setattr(codex_agent_activity, "_MAX_COLD_CURSORS", 2)
    reader = CodexAgentActivity()
    for sid in ("a", "b", "c"):
        catalog(tmp_path, sid, "root", rows=[
            boundary(sid), task("old"), context("old", "stale", "low"),
            *[("response_item", {"text": "x" * 500})] * 3])
    for sid in ("a", "b", "a", "c"):
        assert not reader.settings(tmp_path, "root", [f"codex-agent:{sid}"])
    assert list(reader._cold) == ["a", "c"] and not reader._cursors
    catalog(tmp_path, "a", "root", rows=[boundary("a"), task("new"), context("new", "fresh", "high")])
    assert reader.settings(tmp_path, "root", ["codex-agent:a"])["codex-agent:a"].model == "fresh"


@pytest.mark.asyncio
async def test_cold_settings_report_only_budget_limited_scans(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_agent_activity, "_READ_BUDGET", 2048)
    machine, _ = _mk_machine()
    machine._watch["root"] = {"engine": "codex"}
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path, id="primary"), sid))
    monkeypatch.setattr(machine, "_work", SimpleNamespace(
        for_engine=lambda _: SimpleNamespace(get_by_session=lambda *a, **kw: None)))
    catalog(tmp_path, "big", "root", rows=[
        boundary("big"), task("first"), context("first", "stale", "low"),
        *[("response_item", {"output": "x" * 500})] * 3, task("last"), context("last", "actual", "high")])
    path = catalog(tmp_path, "partial", "root", rows=[boundary("partial"), task("open")])
    with path.open("ab") as stream:
        stream.write(b'{"type":"turn_context"')
    big, partial = "codex-agent:big", "codex-agent:partial"
    cmd = GetAgentSettings(session_id="root", client_id="browser", request_id="batch",
                           run_ids=[big, big, partial, "codex-agent:absent"])
    reply = deserialize(serialize(await machine._handle_get_agent_settings(cmd)))
    assert reply.scanning == [big] and not reply.items
    assert reply.to == "browser" and reply.request_id == "batch"
    final = await machine._handle_get_agent_settings(cmd.model_copy(update={"run_ids": [big]}))
    assert not final.scanning and final.items[big].model == "actual"
    assert "scanning" not in json.loads(serialize(final))
    assert not machine.sessions


def test_cold_settings_invalidate_same_size_rewrite_and_resume_append(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_agent_activity, "_READ_BUDGET", 768)
    path = catalog(tmp_path, "child", "root", rows=[
        boundary("child"), task("t"), context("t", "stale", "low"),
        ("response_item", {"text": "x" * 600}), ("response_item", {"text": "end"})])
    reader, key = CodexAgentActivity(), "codex-agent:child"
    assert not reader.settings(tmp_path, "root", [key])
    # The unchanged tail at the cursor offset alone cannot detect this rewrite.
    before = path.stat()
    path.write_bytes(path.read_bytes().replace(b"stale", b"fresh"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    if path.stat().st_ctime_ns == before.st_ctime_ns:
        # A coarse filesystem clock may put both writes in the same tick.
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    assert not reader.settings(tmp_path, "root", [key])
    assert reader.settings(tmp_path, "root", [key])[key].model == "fresh"
    append(path, task("later"), context("later", "new", "high"))
    assert reader.settings(tmp_path, "root", [key])[key].model == "new"


def test_codex_item_identity_proves_child_turn_without_scanning_parent(tmp_path):
    def item(thread, turn):
        return "event_msg", {"type": "item_completed", "thread_id": thread, "turn_id": turn}

    key = "codex-agent:child"
    reader = CodexAgentActivity()
    # No parent rollout to fall back to. Copied events and another turn of
    # this child must not prove the current context.
    path = catalog(tmp_path, "child", "root", rows=[
        task("p"), context("p", "parent", "high"), item("root", "p"), item("child", "previous")])
    assert not reader.settings(tmp_path, "root", [key])
    append(path, task("own"))
    append(path, context("own", "small", "low"))
    append(path, item("child", "own"))
    assert reader.settings(tmp_path, "root", [key])[key].model == "small"
    append(path, item("foreign", "own"))
    assert not reader.settings(tmp_path, "root", [key])


@pytest.mark.asyncio
async def test_codex_legacy_and_nested_sources_stay_in_account(tmp_path, monkeypatch):
    machine, _ = _mk_machine()
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path, id="primary"), sid))
    ctx = _mk_ctx("root", "root")
    ctx.engine = "codex"
    machine.sessions[ctx.key] = ctx
    rollout(tmp_path, "root", rows=[task("copied")])
    rollout(tmp_path, "a", "root", rows=[task("copied"), context("copied", "parent", "high")])
    rollout(tmp_path, "nested", "a", rows=[task("own"), context("own", "small", "low")])
    rollout(tmp_path / "other", "foreign", "root", rows=[task("x"), context("x", "other", "high")])
    cmd = GetAgentSettings(session_id="root", client_id="browser", request_id="batch",
                           run_ids=["codex-agent:a", "codex-agent:nested", "codex-agent:foreign"])
    result = await machine._handle_get_agent_settings(cmd)
    assert list(result.items) == ["codex-agent:nested"]
    assert result.items["codex-agent:nested"].effort == "low"


@pytest.mark.asyncio
async def test_dsh_batch_uses_only_child_last_used_without_starting_sessions():
    from tests.test_dsh_runtime import setup_runtime

    machine, _, runtime, client = setup_runtime()

    def row(sid, parent, last):
        return {"sessionId": sid, "parentSessionId": parent, "origin": "subagent",
                "projections": {"values": {"modelSelection": {
                    "next": {"model": "future", "reasoningEffort": "high"}, "lastUsed": last}}}}

    client.summaries = {
        "root": row("root", None, {"model": "parent"}),
        "child": row("child", "root", {"model": "child-model", "reasoningEffort": "medium"}),
        "nested": row("nested", "child", {"model": "nested-model"}),
        "idle": row("idle", "root", None),
        "foreign": row("foreign", "other", {"model": "foreign"}),
    }
    cmd = GetAgentSettings(session_id="dsh@root", client_id="browser", request_id="batch",
                           run_ids=["dsh@" + key for key in client.summaries])
    result = await machine._handle(cmd)
    assert result.to == "browser" and result.request_id == "batch"
    assert result.model_dump()["items"] == {
        "dsh@child": {"model": "child-model", "effort": "medium"},
        "dsh@nested": {"model": "nested-model", "effort": None},
    }
    assert client.calls == [("list",)] and not machine.sessions
    await runtime.close()
