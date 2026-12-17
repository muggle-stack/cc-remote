"""Read-only settings projection for live and historical child cards."""
import json
from types import SimpleNamespace

import pytest
from claude_agent_sdk.types import AssistantMessage, TextBlock

from cc_remote.protocol import GetAgentSettings, deserialize, serialize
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
