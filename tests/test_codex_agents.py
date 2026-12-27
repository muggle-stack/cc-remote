"""Agent details never start a model, cross accounts, or show forked context."""
import json
from types import SimpleNamespace

import pytest

from cc_remote.wrapper.codex_agents import load_detail
from cc_remote.wrapper.codex_stream import CodexStreamTranslator, codex_translate_history
from tests.test_multisession import _mk_ctx, _mk_machine


def rollout(home, sid, parent=None, rows=(), archived=False):
    root = home / ("archived_sessions" if archived else "sessions")
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"rollout-{sid}.jsonl"
    meta = {"id": sid, "agent_path": f"/root/{sid}"}
    if parent:
        meta["source"] = {"subagent": {"thread_spawn": {"parent_thread_id": parent}}}
    records = [("session_meta", meta), *rows]
    path.write_text("".join(json.dumps({"timestamp": "2026-09-18T00:00:00Z", "type": t, "payload": p}) + "\n"
                            for t, p in records))
    return path


def task(turn):
    return "event_msg", {"type": "task_started", "turn_id": turn}


def answer(text):
    return "event_msg", {"type": "agent_message", "message": text, "phase": "final_answer"}


def activity(child, call="activity"):
    return "event_msg", {"type": "item_completed", "turn_id": "parent-turn", "item": {
        "type": "SubAgentActivity", "id": call, "agent_thread_id": child,
        "agent_path": "/root/worker", "kind": "interacted"}}


def test_child_detail_excludes_inherited_context_and_prompt_and_supports_old_cards(tmp_path):
    rollout(tmp_path, "parent", rows=[task("parent-turn"), activity("child")])
    child = rollout(tmp_path, "child", "parent", rows=[
        task("parent-turn"), answer("INHERITED_PARENT"), task("child-turn"),
        ("event_msg", {"type": "user_message", "message": "PRIVATE_DELEGATION"}),
        ("response_item", {"type": "function_call", "name": "exec_command", "call_id": "tool",
                           "arguments": '{"cmd":"pwd"}'}),
        ("response_item", {"type": "function_call_output", "call_id": "tool", "output": "exit code 0"}),
        answer("child answer"), ("event_msg", {"type": "task_complete", "turn_id": "child-turn"}),
    ], archived=True)
    rows, status, title, revision = load_detail(tmp_path, "parent", "activity", 8000)
    direct = load_detail(tmp_path, "parent", "codex-agent:child", 8000)
    assert direct[1:] == (status, title, revision)
    assert [{k: v for k, v in r.items() if k != "ts"} for r in direct[0]] == [
        {k: v for k, v in r.items() if k != "ts"} for r in rows]
    text = json.dumps(rows)
    assert "child answer" in text and "tool_use" in text and "tool_result" in text
    assert "INHERITED_PARENT" not in text and "PRIVATE_DELEGATION" not in text
    assert status == "succeeded" and title == "/root/child"
    child.write_text(child.read_text() + json.dumps({"type": "event_msg", "payload": {
        "type": "task_started", "turn_id": "next"}}) + "\n")
    newer = load_detail(tmp_path, "parent", "codex-agent:child", 8000)
    assert newer[1] == "running" and newer[3] != revision


def test_only_proven_descendants_in_same_account_can_be_read(tmp_path):
    home = tmp_path / "account"
    rollout(home, "parent")
    rollout(home, "child", "parent")
    rollout(home, "nested", "child")
    rollout(home, "unrelated")
    rollout(tmp_path / "other", "foreign", "parent")
    assert load_detail(home, "parent", "codex-agent:nested", 8000)[0] == []
    for target in ("parent", "unrelated", "foreign", "../../other", "missing"):
        with pytest.raises(ValueError):
            load_detail(home, "parent", f"codex-agent:{target}", 8000)
    (home / "sessions/rollout-foreign.jsonl").symlink_to(tmp_path / "other/sessions/rollout-foreign.jsonl")
    with pytest.raises(ValueError):
        load_detail(home, "parent", "codex-agent:foreign", 8000)


def test_live_and_replayed_cards_reference_same_child(tmp_path):
    native = {"method": "item/completed", "params": {"threadId": "parent", "turnId": "turn",
        "item": {"type": "subAgentActivity", "id": "activity", "kind": "interacted",
                 "agentThreadId": "child", "agentPath": "/root/worker"}}}
    live = CodexStreamTranslator(8000).feed(native)[0]
    path = rollout(tmp_path, "parent", rows=[task("turn"), activity("child")])
    replayed = next(e for e in codex_translate_history(str(path), 8000)[0]
                    if e.type == "process" and e.kind == "agent")
    assert live.input == replayed.input == {"agent_run_id": "codex-agent:child"}


@pytest.mark.parametrize(("sender", "recipient", "title"), [
    ("child", "parent", "向主代理汇报"),
    ("nested", "parent", "向主代理汇报"),
    ("nested", "child", "向上级代理汇报"),
])
def test_ancestor_reports_expand_the_exact_message_without_child_navigation(
        tmp_path, sender, recipient, title):
    rollout(tmp_path, "parent", rows=[task("parent-turn")])
    rollout(tmp_path, "child", "parent", rows=[task("child-turn")])
    rollout(tmp_path, "sibling", "parent", rows=[task("sibling-turn"), answer("sibling answer"),
        ("event_msg", {"type": "task_complete", "turn_id": "sibling-turn"})])
    rows = [
        task("parent-turn"),
        ("response_item", {"type": "function_call", "name": "send_message", "call_id": "missing",
                           "arguments": json.dumps({"message": "INHERITED_REPORT"})}),
        ("event_msg", {"type": "thread_settings_applied", "thread_id": sender}),
        task("own-turn"),
        ("response_item", {"type": "function_call", "name": "send_message", "call_id": "report",
                           "arguments": json.dumps({"target": "/root", "message": "已核对\n汇报正文"})}),
        activity(recipient, "report"),
        ("response_item", {"type": "function_call", "name": "send_message", "call_id": "other-report",
                           "arguments": json.dumps({"message": "另一条消息"})}),
        activity(recipient, "other-report"), activity(recipient, "missing"),
        activity("grandchild", "spawned"), activity("sibling", "sibling-call"),
    ]
    rollout(tmp_path, sender, "parent" if sender == "child" else "child", rows=rows)
    rollout(tmp_path, "grandchild", sender, rows=[task("grandchild-turn"), answer("nested answer"),
        ("event_msg", {"type": "task_complete", "turn_id": "grandchild-turn"})])
    events = load_detail(tmp_path, "parent", f"codex-agent:{sender}", 8000)[0]
    cards = {e["item_id"]: e for e in events if e["type"] == "process" and e["kind"] == "agent"}
    assert cards["report"]["title"] == title
    assert cards["report"]["detail"] == "已核对\n汇报正文"
    assert cards["report"]["input"] == {"agent_run_id": None}
    assert cards["report"]["status"] == "succeeded"
    assert cards["other-report"]["detail"] == "另一条消息"
    assert cards["missing"]["input"] == {"agent_run_id": None}
    assert cards["missing"]["title"] == ("主代理动态" if recipient == "parent" else "上级代理动态")
    assert "detail" not in cards["missing"]
    assert "INHERITED_REPORT" not in json.dumps(events)
    for call, target, text in [("spawned", "grandchild", "nested answer"),
                               ("sibling-call", "sibling", "sibling answer")]:
        run_id = cards[call]["input"]["agent_run_id"]
        assert run_id == f"codex-agent:{target}"
        assert text in json.dumps(load_detail(tmp_path, "parent", run_id, 8000)[0])


def test_native_send_input_to_ancestor_displays_its_prompt(tmp_path):
    rollout(tmp_path, "parent")
    rollout(tmp_path, "child", "parent", rows=[task("own"),
        ("event_msg", {"type": "item_completed", "item": {
            "type": "CollabAgentToolCall", "id": "native-report", "tool": "sendInput",
            "receiver_thread_ids": ["parent"], "sender_thread_id": "child",
            "prompt": "原生汇报正文", "status": "completed"}})])
    events = load_detail(tmp_path, "parent", "codex-agent:child", 8000)[0]
    card = next(e for e in events if e["type"] == "process" and e["kind"] == "agent")
    assert card["title"] == "向主代理汇报"
    assert card["detail"] == "原生汇报正文"
    assert card["input"] == {"agent_run_id": None}


def test_native_child_boundary_survives_parent_rollback_and_multi_agent_cards(tmp_path):
    # The current parent need not retain the context originally forked into a
    # child. A native child thread-settings boundary excludes that old prefix.
    rollout(tmp_path, "parent", rows=[("event_msg", {"type": "item_completed", "item": {
        "type": "CollabAgentToolCall", "id": "wait-both", "tool": "wait",
        "receiver_thread_ids": ["child", "other"], "status": "completed"}})])
    rollout(tmp_path, "child", "parent", rows=[task("inherited"), answer("old parent"),
        ("event_msg", {"type": "thread_settings_applied", "thread_id": "child"}),
        task("own"), answer("own answer"), ("event_msg", {"type": "task_complete", "turn_id": "own"})])
    rollout(tmp_path, "other", "parent")
    events = load_detail(tmp_path, "parent", "codex-agent:child", 8000)[0]
    assert "own answer" in json.dumps(events) and "old parent" not in json.dumps(events)
    group = load_detail(tmp_path, "parent", "wait-both", 8000)[0]
    assert [e["item_id"] for e in group] == ["codex-agent:child", "codex-agent:other"]
    parent_path = tmp_path / "sessions/rollout-parent.jsonl"
    cards = [e for e in codex_translate_history(str(parent_path), 8000)[0]
             if e.type == "process" and e.kind == "agent"]
    assert cards[0].input["receivers"] == ["child", "other"]


@pytest.mark.asyncio
async def test_machine_pages_and_invalidates_details_without_engine_access(tmp_path, monkeypatch):
    machine, _ = _mk_machine()
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path, id="primary"), sid))
    ctx = _mk_ctx("parent", "parent")
    ctx.engine = "codex"
    machine.sessions[ctx.key] = ctx
    rollout(tmp_path, "parent")
    child = rollout(tmp_path, "child", "parent", rows=[task("t"), answer("answer"),
                    ("response_item", {"type": "function_call", "name": "send_message", "call_id": "report",
                                       "arguments": '{"target":"/root","message":"paged report"}'}),
                    activity("parent", "report"),
                    ("event_msg", {"type": "token_count"})])
    cmd = SimpleNamespace(session_id="parent", run_id="codex-agent:child", request_id="r",
                          client_id="browser", revision=None, detail_revision=None, before=None, limit=1)
    detail = await machine._handle_get_agent_detail(cmd)
    assert detail.authoritative and detail.has_more
    assert detail.to == "browser"
    assert len(detail.events) == 1 and detail.events[0]["type"] == "process"
    assert detail.events[0]["detail"] == "paged report"
    assert detail.events[0]["input"] == {"agent_run_id": None}
    cmd.before, cmd.detail_revision = detail.oldest_cursor, detail.detail_revision
    page = await machine._handle_get_agent_detail(cmd)
    assert page.authoritative and page.events != detail.events
    assert len(page.events) == 1 and page.events[0]["type"] == "tool_use"
    prefix = child.read_bytes()
    with child.open("a") as stream:
        for kind, body in [("event_msg", {"type": "task_complete", "turn_id": "t"}),
                           task("later"), answer("new answer")]:
            stream.write(json.dumps({"type": kind, "payload": body}) + "\n")
    again = await machine._handle_get_agent_detail(cmd)
    assert again.authoritative and again.detail_revision == detail.detail_revision
    assert again.events == page.events and again.oldest_cursor == page.oldest_cursor
    cmd.before = page.oldest_cursor
    first = await machine._handle_get_agent_detail(cmd)
    assert first.authoritative and not first.has_more and not first.oldest_cursor
    assert "new answer" not in json.dumps(first.events)
    # An edit inside the prefix must invalidate even if followed by an append.
    child.write_bytes(child.read_bytes().replace(b"answer", b"edited", 1))
    stale = await machine._handle_get_agent_detail(cmd)
    assert not stale.authoritative and "已更新" in stale.error
    child.write_bytes(prefix[:-1])
    truncated = await machine._handle_get_agent_detail(cmd)
    assert not truncated.authoritative and "已更新" in truncated.error


@pytest.mark.asyncio
async def test_codex_pages_count_only_real_blocks_and_keep_tool_ordinals(tmp_path, monkeypatch):
    machine, _ = _mk_machine()
    monkeypatch.setattr(machine, "_codex_target", lambda sid: (SimpleNamespace(home=tmp_path, id="primary"), sid))
    ctx = _mk_ctx("parent", "parent")
    ctx.engine = "codex"
    machine.sessions[ctx.key] = ctx
    rollout(tmp_path, "parent")

    def call(i):
        return "response_item", {"type": "function_call", "name": "exec_command",
                                 "call_id": f"cmd-{i}", "arguments": '{"cmd":"pwd"}'}

    path = rollout(tmp_path, "child", "parent", rows=[task("first"), call(1)])
    cmd = SimpleNamespace(session_id="parent", run_id="codex-agent:child", request_id="r",
                          client_id="browser", revision=None, detail_revision=None, before=None, limit=1)
    short = await machine._handle_get_agent_detail(cmd)
    assert short.authoritative and not short.has_more and short.oldest_cursor is None
    assert [e["agent_step"] for e in short.events if e["type"] == "tool_use"] == [1]
    with path.open("a") as stream:
        for kind, body in [activity("other"), call(2), call(3)]:
            stream.write(json.dumps({"type": kind, "payload": body}) + "\n")
    cmd.limit = 2
    tail = await machine._handle_get_agent_detail(cmd)
    assert tail.authoritative and tail.has_more
    assert [e["agent_step"] for e in tail.events if e["type"] == "tool_use"] == [2, 3]
    cmd.before, cmd.detail_revision = tail.oldest_cursor, tail.detail_revision
    start = await machine._handle_get_agent_detail(cmd)
    assert start.authoritative and not start.has_more and start.oldest_cursor is None
    assert [e["type"] for e in start.events] == ["tool_use", "process"]
    assert start.events[0]["agent_step"] == 1


@pytest.mark.parametrize("edit", [False, True])
def test_codex_agent_append_during_translation_rechecks_the_exact_prefix(tmp_path, monkeypatch, edit):
    from cc_remote.wrapper import codex_agents
    rollout(tmp_path, "parent")
    child = rollout(tmp_path, "child", "parent", rows=[
        task("first"), answer("original"),
        ("event_msg", {"type": "task_complete", "turn_id": "first"})])
    args = tmp_path, "parent", "codex-agent:child", 8000
    rows, _, _, revision = load_detail(*args)

    def translate(*args, **kwargs):
        if edit:
            child.write_bytes(child.read_bytes().replace(b"original", b"rewritten"))
        with child.open("a") as stream:
            stream.write(json.dumps({"type": "event_msg", "payload": task("new")[1]}) + "\n")
        return codex_translate_history(*args, **kwargs)

    monkeypatch.setattr(codex_agents, "codex_translate_history", translate)
    if edit:
        with pytest.raises(ValueError, match="已更新"):
            load_detail(*args, revision)
    else:
        result = load_detail(*args, revision)
        assert result[0] == rows and result[1] == "succeeded" and result[3] == revision


@pytest.mark.parametrize("key", ["receiverThreadIds", "receiver_thread_ids"])
def test_empty_wait_is_inline_in_live_and_history(tmp_path, key):
    item = {"type": "collabAgentToolCall", "id": "timeout", "tool": "wait",
            "status": "completed", "receiverThreadIds": []}
    native = {"method": "item/completed", "params": {"threadId": "parent", "turnId": "t", "item": item}}
    live = CodexStreamTranslator(8000).feed(native)[0]
    assert live.input["agent_run_id"] is None
    item[key] = item.pop("receiverThreadIds")
    parent = rollout(tmp_path, "parent", rows=[task("t"), ("event_msg", {
        "type": "item_completed", "turn_id": "t", "item": item})])
    event = next(e for e in codex_translate_history(parent, 8000)[0] if e.type == "process")
    assert event.input == live.input


def test_wait_keeps_targets_when_prompt_is_elided():
    item = {"type": "collabAgentToolCall", "id": "many", "tool": "wait",
            "status": "completed", "receiverThreadIds": None, "prompt": "a" * 10000}
    native = {"method": "item/completed", "params": {"threadId": "parent", "turnId": "t", "item": item}}
    assert CodexStreamTranslator(8000).feed(native)[0].input["agent_run_id"] is None
    item["receiver_thread_ids"] = ["one", "two"]
    result = CodexStreamTranslator(8000).feed(native)[0]
    assert result.input["_truncated"] and result.input["receivers"] == ["one", "two"]


def test_indexed_agent_pages_equal_full_projection_and_reuse_verified_prefix(tmp_path, monkeypatch):
    from contextlib import closing
    from cc_remote.wrapper import codex_agents
    from cc_remote.wrapper.codex_agent_index import AgentIndexCache
    from cc_remote.wrapper.machine import _turn_detail_page
    pad = ("response_item", {"type": "function_call_output", "output": "x" * 1000})
    parent = rollout(tmp_path, "parent", rows=[task("inherited"), pad, activity("child")])
    records = [task("inherited"), answer("private"), task("first"), answer("hello"),
               ("response_item", {"type": "function_call", "name": "send_message",
                                  "arguments": '{"message":"exact report"}', "call_id": "report"})]
    for i in range(10):
        records.extend([("response_item", {"type": "function_call", "call_id": str(i),
                                           "name": "exec_command", "arguments": '{"cmd":"pwd"}'}),
                        ("response_item", {"type": "function_call_output", "call_id": str(i),
                                           "output": "y" * (30 * i)})])
    records.extend([activity("parent", "report"), answer("world"),
                    ("event_msg", {"type": "task_complete", "turn_id": "first"})])
    child = rollout(tmp_path, "child", "parent", rows=records)
    args = tmp_path, "parent", "activity", 8000
    events, _, _, revision = load_detail(*args)
    assert "private" not in json.dumps(events)
    assert any(row.get("detail") == "exact report" for row in events)
    monkeypatch.setattr(codex_agents, "_MAX_BYTES", 512)
    assert min(parent.stat().st_size, child.stat().st_size) > 512
    translated = []
    def translate(*args, **kwargs):
        translated.append(1)
        return codex_translate_history(*args, **kwargs)
    monkeypatch.setattr(codex_agents, "codex_translate_history", translate)
    with closing(AgentIndexCache()) as cache:
        def read(before, rev=revision):
            window, _, _, actual = load_detail(*args, rev, cache=cache, before=before,
                                                limit=4, max_bytes=1180)
            assert actual == revision
            assert window == _turn_detail_page(events, before=before, limit=4, max_bytes=1180)
            return window
        tail = read(None, None)
        assert tail[1]
        with child.open("a") as stream:
            stream.write(json.dumps({"type": "event_msg", "payload": task("new")[1]}) + "\n")
        page, count = tail, 0
        while page[1]:
            page = read(page[2])
            count += 1
            assert count < 15
        while page[3]:
            page = read(page[4])
            count -= 1
        assert page == tail and count == 0 and len(translated) == 1
        parent.write_bytes(parent.read_bytes().replace(b"inherited", b"other-one"))
        with pytest.raises(ValueError, match="已更新"):
            read(tail[2])


def test_agent_index_preserves_late_authoritative_results(tmp_path):
    from contextlib import closing
    from cc_remote.wrapper.codex_agent_index import AgentIndexCache
    from cc_remote.wrapper.machine import _turn_detail_page

    rollout(tmp_path, "parent")
    rollout(tmp_path, "child", "parent", rows=[task("t"),
        ("response_item", {"type": "function_call", "name": "exec_command",
                           "arguments": '{"cmd":"pwd"}', "call_id": "exec"}),
        ("response_item", {"type": "function_call_output", "call_id": "exec", "output": "old"}),
        ("event_msg", {"type": "exec_command_end", "call_id": "exec", "command": ["echo", "ok"],
                       "exit_code": 0, "aggregated_output": "authoritative"})])
    args = tmp_path, "parent", "codex-agent:child", 8000
    rows = load_detail(*args)[0]
    assert "authoritative" in json.dumps(rows)
    with closing(AgentIndexCache()) as cache:
        page = load_detail(*args, cache=cache)[0]
        assert page == _turn_detail_page(rows, before=None, limit=192, max_bytes=8 << 20)


def test_agent_index_skips_unkeyed_rows_and_missing_send_input():
    import sqlite3
    from contextlib import closing
    from cc_remote.protocol import ToolUse
    from cc_remote.wrapper.codex_agent_index import _Staging

    with closing(sqlite3.connect(":memory:")) as db:
        staging = _Staging(db)
        send = ToolUse(message_id="m", tool_use_id="send", tool="send_input", input={"message": "ok"})
        staging.append(send)
        assert staging.message("send") == "ok"
        staging.update_tool("send", "send_message", "tool", None, None, None)
        assert staging.message("send") is None
        staging.append(send.model_copy(update={"tool_use_id": None}))
        assert staging.count == 1
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1


@pytest.mark.parametrize("full", [True, False])
def test_agent_index_identifies_sqlite_capacity_errors_only(full):
    import sqlite3
    from cc_remote.protocol import ToolUse
    from cc_remote.wrapper.codex_agent_index import AgentIndex

    def translate(staging):
        if not full:
            staging.db.execute("SELECT * FROM missing_table")
        staging.db.execute("PRAGMA max_page_count=8")
        staging.append(ToolUse(message_id="m", tool_use_id="tool", tool="exec_command",
                               input={"cmd": "x" * 65536}))

    index = AgentIndex(None, None, "token", "running")
    with index.file:
        with pytest.raises(ValueError if full else sqlite3.OperationalError,
                           match="索引预算" if full else "missing_table") as error:
            index.build(translate, "parent", set(), 65536)
        if full:
            assert error.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_FULL


@pytest.mark.parametrize("change", ["append", "rewrite-append", "finish-inherited", "rotate"])
def test_legacy_parent_writes_during_agent_read(tmp_path, monkeypatch, change):
    from contextlib import closing
    from cc_remote.wrapper import codex_agents
    from cc_remote.wrapper.codex_agent_index import AgentIndexCache

    parent = rollout(tmp_path, "parent", rows=[task("old"), answer("parent text")])
    rollout(tmp_path, "child", "parent", rows=[
        task("old"), answer("private"), task("own"), answer("child text"),
        ("event_msg", {"type": "task_complete", "turn_id": "own"}),
    ])
    extra = json.dumps({"type": "event_msg", "payload": task("own")[1]}).encode() + b"\n"
    if change == "finish-inherited":
        with parent.open("ab") as stream:
            stream.write(extra[:15])

    def translate(*args, **kwargs):
        result = codex_translate_history(*args, **kwargs)
        if change == "rewrite-append":
            parent.write_bytes(parent.read_bytes().replace(b"parent text", b"edited text"))
        if change == "rotate":
            parent.rename(parent.with_suffix(".old"))
            rollout(tmp_path, "parent", rows=[task("old"), answer("replacement" * 20)])
        with parent.open("ab") as stream:
            stream.write(extra[15:] if change == "finish-inherited" else
                         b'{"type":"event_msg","payload":{"type":"task_started","turn_id":"later"}}\n')
        return result

    monkeypatch.setattr(codex_agents, "codex_translate_history", translate)
    with closing(AgentIndexCache()) as cache:
        args = tmp_path, "parent", "codex-agent:child", 8000
        if change == "append":
            page, _, _, revision = load_detail(*args, cache=cache)
            assert "private" not in json.dumps(page) and "child text" in json.dumps(page)
            assert load_detail(*args, revision, cache=cache)[0] == page
        else:
            with pytest.raises(ValueError, match="已更新"):
                load_detail(*args, cache=cache)
