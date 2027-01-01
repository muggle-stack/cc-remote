from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing

import pytest

from cc_remote.protocol import ConversationTurn
from cc_remote.wrapper.history_store import (
    HistoryIndexStore,
    HistorySourceFingerprint,
    MaterializedHistoryPage,
    MaterializedTurnDetail,
    _SCHEMA_VERSION,
    history_source_extends,
    history_turn_snapshot_hash,
    materialize_history_turns,
)


def _page(label: str, *, more: bool = False) -> MaterializedHistoryPage:
    events = ({"type": "user_msg", "msg_id": label, "prompt": label},)
    return MaterializedHistoryPage(
        events=events,
        has_more=more,
        oldest_id=label,
        newest_id=label,
        turns=materialize_history_turns(events),
    )


@pytest.mark.parametrize("version", [72, 73, 74])
def test_compaction_and_task_migration_only_rebuilds_affected_records(tmp_path, version):
    path = tmp_path / "native.jsonl"
    path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    cases = [("codex", "task_result", True), ("codex", "compaction", version < 74),
             ("dsh", "compaction", version < 74), ("claude", "compaction", False), ("codex", "tool", version < 73)]
    for engine, label, _ in cases:
        events = ({"type": "user_msg", "msg_id": label, "prompt": "compaction"},
                  {"type": "process", "item_id": "c", "kind": "task" if label == "task_result" else label,
                   "server": "cc_remote_tasks", "tool": label, "phase": "end", "status": "succeeded",
                   "title": "压缩上下文"})
        page = MaterializedHistoryPage(events, False, label, label, materialize_history_turns(events))
        assert store.put_page(label, engine, source, before=None, limit=4, page=page)
    store.put_codex_readout("goal", "history-head-v2", "stamp", b'{"tool":"task_result"}')
    store.put_codex_readout("other", "history-head-v2", "stamp", b'{"tool":"task_status"}')
    store.put_codex_readout("goal", "navigation-v5", "stamp", b"compressed")
    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={version}")
    migrated = HistoryIndexStore(tmp_path / "state")
    assert not migrated.has_codex_readout("goal", "history-head-v2")
    assert not migrated.has_codex_readout("goal", "navigation-v5")
    assert migrated.has_codex_readout("other", "history-head-v2")
    for engine, label, rebuild in cases:
        assert (migrated.get_page(label, engine, source, before=None, limit=4) is None) == rebuild
        assert (migrated.get_turn_detail(label, engine, source, label) is None) == rebuild


def test_codex_question_receipts_match_ids_and_exclude_private_calls():
    call = {"type": "tool_use", "category": "tool", "tool": "request_user_input",
            "tool_use_id": "ask", "message_id": "a", "input": {"questions": [
                {"id": "first", "question": "Format?"}, {"id": "other", "question": "Format?"},
            ]}}
    events = [
        {"type": "user_msg", "msg_id": "user", "prompt": "export"}, call,
        {"type": "tool_result", "tool_use_id": "ask", "content": json.dumps({
            "answers": {"other": {"answers": ["PDF"]}, "unknown": {"answers": ["hidden"]}}})},
    ]
    for index, patch in enumerate([
        {"parent_id": "child"}, {"tool": "ask_user", "server": "unknown", "category": "mcp"},
        {"input": {"questions": [{"id": "q", "question": "hidden", "isSecret": True}]}},
        {"input": {"questions": [{"id": "q", "question": "hidden", "is_secret": True}]}},
        {"input": {"questions": [{"id": "x", "question": "hidden"}, {"id": "x", "question": "?"}]}},
    ]):
        events += [{**call, **patch, "tool_use_id": f"skip-{index}"},
                   {"type": "tool_result", "tool_use_id": f"skip-{index}", "content": "hidden"}]
    assert not materialize_history_turns(events, include_claude_questions=True)[0].get("claudeQuestions")
    row, = materialize_history_turns(events, include_codex_questions=True)
    question, = ConversationTurn.model_validate(row).claudeQuestions
    assert question.answers == [[], ["PDF"]]
    assert question.reply is None and "hidden" not in str(row)
    assert "_ids" not in row["claudeQuestions"][0]


def test_claude_question_receipts_are_bounded_and_join_by_tool_id():
    events = [
        {"type": "user_msg", "msg_id": "parent", "prompt": "export"},
        {"type": "tool_use", "tool_use_id": "first", "message_id": "a",
         "tool": "mcp__cc-remote-ask__ask_user",
         "input": {"question": "Format?", "options": [{"label": "hidden-option"}]}},
        {"type": "tool_use", "tool_use_id": "second", "message_id": "b",
         "tool": "AskUserQuestion", "input": {"questions": [{"question": "Name?"}]}},
        {"type": "tool_result", "tool_use_id": "second", "content": "private-error", "is_error": True},
        {"type": "tool_result", "tool_use_id": "first", "content": "Markdown", "is_error": False},
    ]
    for n, patch in enumerate([
        {"tool": "mcp__some_server__ask_user"}, {"parent_id": "agent"},
        {"input": {"question": "password", "secret": True}}, {"input": {"questions": 1}},
    ]):
        events.extend([{**events[1], "tool_use_id": f"skip-{n}", **patch},
                       {**events[-1], "tool_use_id": f"skip-{n}", "content": "private-reply"}])
    events += [{**events[1], "tool_use_id": "large", "input": {"question": "?" * 5000}},
               {"type": "tool_result", "tool_use_id": "large", "content": "A" * 9000}]
    assert not materialize_history_turns(events)[0].get("claudeQuestions")
    row, = materialize_history_turns(events, include_claude_questions=True)
    turn = ConversationTurn.model_validate(row)
    assert not turn.blocks
    first, second, large = turn.claudeQuestions
    assert first.reply == "Markdown" and first.questions == ["Format?"]
    assert second.failed and second.reply is None and second.kind == "native"
    assert large.truncated and len(large.reply) == 8192 and len(large.questions[0]) == 1024
    assert "private-" not in turn.model_dump_json() and "hidden-option" not in turn.model_dump_json()


def test_claude_questions_keep_their_response_before_detail_even_with_identical_clocks():
    def ask(identity, *, background=False, **fields):
        return {"type": "tool_use", "tool_use_id": identity, "message_id": identity, "ts": 1,
                "tool": "mcp__cc-remote-ask__ask_user", "input": {"question": identity},
                "background": background, **fields}

    def answer(identity, background=False):
        return {"type": "delta", "message_id": identity, "ts": 1, "channel": "final",
                "text": "answer", "background": background}

    row, = materialize_history_turns([
        {"type": "user_msg", "msg_id": "parent", "prompt": "check", "ts": 1},
        ask("first", input={"questions": [{"question": "Q1"}, {"question": "Q2"}]}),
        answer("one"), ask("second", background=True),
        ask("hidden", background=True, input={"question": "secret", "secret": True}),
        ask("child", background=True, parent_id="agent"),
        ask("third", background=True), answer("two", True),
        {"type": "tool_result", "tool_use_id": "second", "content": "OK", "ts": 9},
        {"type": "turn_end", "ts": 10, "result": {"subtype": "success"}},
    ], include_claude_questions=True)
    turn = ConversationTurn.model_validate(row)
    assert [s.questionToolIds for s in turn.responseProcesses] == [["first"], ["second", "third"]]
    assert [len(q.questions) for q in turn.claudeQuestions] == [2, 1, 1]
    assert all(b["kind"] == "text" for b in turn.blocks)


def test_claude_index_joins_before_clipping_and_ignores_private_or_failed_answers():
    prefix = "文" * 1050
    one, two = prefix + "A", prefix + "B"
    batch = {"type": "tool_use", "tool_use_id": "batch", "tool": "mcp__cc_remote_ask__ask_user",
             "input": {"questions": [{"question": one}, {"question": two}]}}
    native = {"type": "tool_use", "tool_use_id": "native", "tool": "AskUserQuestion",
              "input": {"questions": [{"question": one}], "answers": {
                  one: '选择 "测试" 版本', "other": "private-extra"}}}
    events = [
        {"type": "user_msg", "msg_id": "request", "prompt": "test"},
        batch, native,
        {"type": "tool_result", "tool_use_id": "batch", "content": json.dumps({"answers": [
            {"question": two, "answer": ["2", "3"]}, {"question": one, "answer": "1"}]})},
        {"type": "tool_result", "tool_use_id": "native", "content": "unstructured"},
        {**native, "tool_use_id": "rejected"},
        {"type": "tool_result", "tool_use_id": "rejected", "is_error": True, "content": "private-error"},
        {**native, "tool_use_id": "private", "input": {
            "questions": [{"question": one}, {"question": "secret", "secret": True}],
            "answers": {one: "private-secret"}}},
    ]
    row, = materialize_history_turns(events, include_claude_questions=True)
    turn = ConversationTurn.model_validate(row)
    first, second, failed = turn.claudeQuestions
    assert first.questions == [prefix[:1023] + "…"] * 2
    assert first.answers == [["1"], ["2", "3"]]
    assert second.answers == [['选择 "测试" 版本']] and second.reply is None
    assert failed.failed and failed.answers is None
    assert "private-" not in turn.model_dump_json()


def test_native_text_only_receipt_matches_full_questions_before_shortening():
    first, second = "a" * 1040 + "A?", "a" * 1040 + "B?"
    events = [
        {"type": "user_msg", "msg_id": "request", "prompt": "name"},
        {"type": "tool_use", "tool_use_id": "legacy", "tool": "AskUserQuestion",
         "input": {"questions": [{"question": first}, {"question": second}]}},
        {"type": "tool_result", "tool_use_id": "legacy", "content":
            f'User has answered your questions: "{second}"="file "A", copy", "{first}"="OK". '
            "You can now continue."},
    ]
    row, = materialize_history_turns(events, include_claude_questions=True)
    native, = ConversationTurn.model_validate(row).claudeQuestions
    assert native.answers == [["OK"], ['file "A", copy']]
    assert native.reply is None


@pytest.mark.parametrize("bad", [-1, float("inf"), float("nan"), 1e305, 10**100])
def test_claude_summary_without_answer_carries_only_last_foreground_progress(bad):
    events = [
        {"type": "user_msg", "msg_id": "request", "prompt": "test", "ts": bad},
        {"type": "tool_use", "tool_use_id": "native", "tool": "AskUserQuestion", "ts": bad,
         "input": {"questions": [{"question": "Format?"}]}},
        {"type": "delta", "message_id": "old", "channel": "commentary", "text": "earlier"},
        {"type": "delta", "message_id": "note", "channel": "commentary", "text": "X" * 3000},
        {"type": "delta", "message_id": "other", "channel": "commentary", "text": "child", "background": True},
        {"type": "delta", "message_id": "thought", "channel": "thinking", "text": "thinking"},
        {"type": "delta", "message_id": "empty", "channel": "commentary", "text": "  "},
    ]
    end = {"type": "turn_end", "ts": bad, "result": {"is_error": False, "duration_ms": 500}}
    row, = materialize_history_turns([*events, end], include_claude_questions=True)
    turn = ConversationTurn.model_validate(row)
    assert turn.claudeLastCommentary == "X" * 2047 + "…"
    assert not turn.blocks and turn.claudeQuestions[0].startedTs is None
    steered = {**end, "result": {"subtype": "steered", "is_error": False}}
    guided, = materialize_history_turns([*events, steered], include_claude_questions=True)
    assert guided["claudeLastCommentary"] == turn.claudeLastCommentary
    assert "claudeLastCommentary" not in materialize_history_turns([*events, end])[0]
    assert "claudeLastCommentary" not in materialize_history_turns(events, include_claude_questions=True)[0]
    events.append({"type": "delta", "message_id": "answer", "channel": "final", "text": "done"})
    row, = materialize_history_turns([*events, end], include_claude_questions=True)
    assert "claudeLastCommentary" not in row


def _compact_visible(row):
    return row.get("type") == "user"


@pytest.mark.parametrize("kind,run_id", [("agent", "child"), ("task", None)])
@pytest.mark.parametrize("receipt_count", [1, 17])
def test_compact_return_receipts_keep_source_order_and_exact_child_without_output(kind, run_id, receipt_count):
    from cc_remote.protocol import ProcessEvent
    from cc_remote.wrapper.agent_returns import return_receipt

    original = ProcessEvent(item_id="task-id", kind=kind, phase="end", status="succeeded",
                            title="Review", detail="private child output", parent_id="agent-tool")
    event = return_receipt(original, "native-notice", run_id).model_dump(exclude_none=True)
    assert event["item_id"] == return_receipt(original, "native-notice", run_id).item_id
    assert "detail" not in event
    def text(identifier):
        return [{"type": "assistant_msg_start", "message_id": identifier, "channel": "final"},
                {"type": "delta", "message_id": identifier, "channel": "final", "text": identifier},
                {"type": "assistant_msg_end", "message_id": identifier, "channel": "final"}]
    receipts = [event, *(
        return_receipt(original, f"native-notice-{index}", run_id).model_dump(exclude_none=True)
        for index in range(1, receipt_count)
    )]
    turn = materialize_history_turns([
        {"type": "user_msg", "msg_id": "human", "prompt": "review"},
        *text("before"), *receipts, *text("after"),
    ])[0]
    blocks = turn["blocks"]
    assert [block["text"] for block in blocks if block["kind"] == "text"] == ["before", "after"]
    assert [block["item_id"] for block in blocks[1:-1]] == [row["item_id"] for row in receipts[-16:]]
    assert blocks[1]["input"] == {"agent_run_id": run_id}
    assert blocks[1]["tool"] == f"{kind}_return"
    assert "private child output" not in json.dumps(blocks)
    assert turn["processDetailState"] == "none"
    assert turn["detailEventCount"] == int(receipt_count > 16)
    assert turn["detailReasons"] == (["answer_truncated"] if receipt_count > 16 else [])


def _compact_row(uid):
    return json.dumps({"type": "user", "uuid": uid, "isSidechain": False}) + "\n"


def _compact_index(store, path, **kwargs):
    return store.get_claude_compact_index(
        str(path), snapshot_size=kwargs.pop("snapshot_size", None),
        max_record_bytes=1024, max_entries=kwargs.pop("max_entries", 10),
        visible_user=_compact_visible, **kwargs,
    )


def test_compact_graph_reuse_does_not_share_mutable_rows(tmp_path, monkeypatch):
    path = tmp_path / "transcript.jsonl"
    path.write_text(_compact_row("first"))
    store = HistoryIndexStore(tmp_path / "state")
    first = _compact_index(store, path)
    expected = dict(first.rows)
    first.rows.clear()

    def no_sqlite_read(*args, **kwargs):
        raise AssertionError("unchanged metadata must not be reloaded from SQLite")

    monkeypatch.setattr(store, "_read_claude_compact_index", no_sqlite_read)
    second = _compact_index(store, path)
    assert second.rows == expected
    second.rows.clear()
    assert _compact_index(store, path).rows == expected


@pytest.mark.parametrize("change", ["append", "truncate", "rewrite", "replace"])
def test_compact_graph_reuse_validates_source(tmp_path, change):
    path = tmp_path / "transcript.jsonl"
    original = _compact_row("first") + _compact_row("later")
    path.write_text(original)
    store = HistoryIndexStore(tmp_path / "state")
    assert _compact_index(store, path).leaf == "later"
    if change == "append":
        with path.open("a") as stream:
            stream.write(_compact_row("newer"))
        expected = {"first", "later", "newer"}
    elif change == "truncate":
        path.write_text(_compact_row("first"))
        expected = {"first"}
    elif change == "rewrite":
        stat = path.stat()
        path.write_text(original.replace("later", "other"))
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        expected = {"first", "other"}
    else:
        replacement = tmp_path / "replacement"
        replacement.write_text(_compact_row("other"))
        os.replace(replacement, path)
        expected = {"other"}
    assert set(_compact_index(store, path).rows) == expected


def test_compact_graph_cache_respects_snapshots_limits_and_partial_rows(tmp_path):
    path = tmp_path / "transcript.jsonl"
    first = _compact_row("first")
    path.write_text(first + _compact_row("second"))
    store = HistoryIndexStore(tmp_path / "state")
    assert len(_compact_index(store, path).rows) == 2
    assert set(_compact_index(store, path, snapshot_size=len(first)).rows) == {"first"}
    assert _compact_index(store, path, max_entries=1) is None
    with path.open("a") as stream:
        stream.write('{"type":"user","uuid":')
    assert _compact_index(store, path) is None
    with path.open("a") as stream:
        stream.write('"third"}\n')
    assert _compact_index(store, path).leaf == "third"


def test_compact_graph_memory_is_bounded_and_rebuildable(tmp_path, monkeypatch):
    import cc_remote.wrapper.history_store as history_store

    monkeypatch.setattr(history_store, "_COMPACT_MEMORY_ENTRIES", 1)
    store = HistoryIndexStore(tmp_path / "state")
    for i in range(2):
        path = tmp_path / f"transcript-{i}.jsonl"
        path.write_text(_compact_row(f"user-{i}"))
        assert _compact_index(store, path).leaf == f"user-{i}"
        assert len(store._compact_memory) == 1
    store.invalidate_session("unrelated")
    assert not store._compact_memory
    assert store._compact_memory_bytes == 0
    monkeypatch.setattr(history_store, "_COMPACT_MEMORY_BYTES", 1)
    assert _compact_index(store, path).leaf == "user-1"
    assert not store._compact_memory


def test_v69_rebuilds_stale_claude_and_codex_projections_once(tmp_path):
    path = tmp_path / "source.jsonl"
    path.write_text("{}\n")
    src = HistorySourceFingerprint.capture(path)
    state = tmp_path / "state"
    store = HistoryIndexStore(state)
    for engine in ("claude", "codex", "dsh", "anti"):
        store.put_page("sid", engine, src, before=None, limit=4, page=_page("stale"))
        assert store.get_turn_detail("sid", engine, src, "stale")
    store.put_image_asset("sid", "claude", src, "stale", "img",
                          "thumbnail", "image/png", 1, 1, b"png")
    with sqlite3.connect(store.path) as db:
        db.execute("PRAGMA user_version=69")
    migrated = HistoryIndexStore(state)
    for engine in ("claude", "codex"):
        assert migrated.get_page("sid", engine, src, before=None, limit=4) is None
        assert migrated.get_turn_detail("sid", engine, src, "stale") is None
    for engine in ("dsh", "anti"):
        assert migrated.get_page("sid", engine, src, before=None, limit=4) == _page("stale")
        assert migrated.get_turn_detail("sid", engine, src, "stale")
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT data FROM history_image_assets").fetchall() == [(b"png",)]
    for engine in ("claude", "codex"):
        migrated.put_page("sid", engine, src, before=None, limit=4, page=_page("fixed"))
    reopened = HistoryIndexStore(state)
    for engine in ("claude", "codex"):
        assert reopened.get_page("sid", engine, src, before=None, limit=4) == _page("fixed")
        assert reopened.get_turn_detail("sid", engine, src, "fixed")


def test_v72_receipt_migration_reprojects_failed_sends_once(tmp_path):
    from cc_remote.protocol import History
    from cc_remote.wrapper.codex_history import (
        CODEX_HEAD_CACHE_KIND, CODEX_NAVIGATION_CACHE_KIND, CodexHistoryHead, codex_history_head,
    )
    from cc_remote.wrapper.rollout_io import rollout_disk_stamp

    path = tmp_path / "source.jsonl"
    path.write_text(_compact_row("user"))
    source = HistorySourceFingerprint.capture(path)
    state = tmp_path / "state"
    store = HistoryIndexStore(state)
    assert _compact_index(store, path).leaf == "user"
    events = (*_page("user").events, {
        "type": "tool_use", "tool_use_id": "call", "message_id": "reply",
        "tool": "mcp__cc_remote_messages__send_message",
        "input": {"session_ref": "ccr:claude:default@other", "message": "hi", "request_id": "r"},
    }, {"type": "tool_result", "tool_use_id": "call", "content": "unavailable", "is_error": True})
    turns = materialize_history_turns(events)
    receipt = turns[0]["sessionMessages"][0]
    assert receipt["status"] == "failed"
    stale = ({**turns[0], "sessionMessages": [{**receipt, "status": "sending"}]},)
    page = MaterializedHistoryPage(events, False, "user", "user", stale)
    engines = ("codex", "claude", "dsh", "anti")
    for engine in engines:
        assert store.put_page("sid", engine, source, before=None, limit=4, page=page)
        store.put_image_asset("sid", engine, source, "user", "img", "thumbnail", "image/png", 1, 1, b"png")
        if engine != "codex":
            assert store.put_page("other", engine, source, before=None, limit=4, page=_page("other"))
    store.put_agent_detail("sid", source, "child", _page("child").events)
    head = codex_history_head.dump_json(CodexHistoryHead(
        rollout_disk_stamp(path), path.stat().st_size, History(session_id="sid", revision="rev", turns=stale),
    ))
    store.put_codex_readout("sid", CODEX_HEAD_CACHE_KIND, "stamp", head)
    assert store.get_codex_readout("sid", CODEX_HEAD_CACHE_KIND) == ("stamp", head)
    store.put_codex_readout("other", CODEX_HEAD_CACHE_KIND, "stamp", b'{"page":{"turns":[]}}')
    store.put_codex_readout("sid", CODEX_NAVIGATION_CACHE_KIND, "stamp", b"nav")
    with sqlite3.connect(store.path) as db:
        db.execute("PRAGMA user_version=72")

    migrated = HistoryIndexStore(state)
    assert HistorySourceFingerprint.capture(path) == source
    assert migrated.get_codex_readout("sid", CODEX_HEAD_CACHE_KIND) is None
    assert migrated.has_codex_readout("other", CODEX_HEAD_CACHE_KIND)
    assert migrated.get_codex_readout("sid", CODEX_NAVIGATION_CACHE_KIND) == ("stamp", b"nav")
    assert migrated.get_agent_detail("sid", source, "child") == _page("child").events
    with sqlite3.connect(store.path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        assert db.execute("SELECT COUNT(*) FROM claude_compact_records").fetchone()[0] == 1
    for engine in engines:
        assert migrated.get_page("sid", engine, source, before=None, limit=4, summary_only=True) is None
        assert migrated.get_image_asset("sid", engine, source, "user", "img", "thumbnail")[-1] == b"png"
        if engine != "codex":
            assert migrated.get_page("other", engine, source, before=None, limit=4) == _page("other")
            assert migrated.get_turn_detail("sid", engine, source, "user") == events
        migrated.put_page("sid", engine, source, before=None, limit=4,
                          page=MaterializedHistoryPage(events, False, "user", "user", turns))
    reopened = HistoryIndexStore(state)
    for engine in engines:
        fresh = reopened.get_page("sid", engine, source, before=None, limit=4, summary_only=True)
        assert fresh.turns[0]["sessionMessages"] == [receipt]
        assert reopened.get_turn_detail("sid", engine, source, "user") == events


def test_v72_receipt_migration_discards_codex_rows_with_no_surviving_tool_marker(tmp_path):
    path = tmp_path / "rollout.jsonl"
    path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    # A nested item_completed could disappear entirely, leaving only the
    # user prompt. A detail row can also outlive its corresponding page.
    assert store.put_page("sid", "codex", source, before="earlier", limit=4, page=_page("lost"))
    store.put_turn_details("sid", "codex", source, _page("orphan").events)
    assert store.get_turn_detail("sid", "codex", source, "orphan") == _page("orphan").events
    with sqlite3.connect(store.path) as db:
        db.execute("PRAGMA user_version=72")
    migrated = HistoryIndexStore(tmp_path / "state")
    assert migrated.get_page("sid", "codex", source, before="earlier", limit=4) is None
    with path.open("a") as output:
        output.write("{}\n")
    appended = HistorySourceFingerprint.capture(path)
    assert migrated.get_append_page("sid", "codex", appended, before="earlier", limit=4) is None
    for turn_id in ("lost", "orphan"):
        assert migrated.get_turn_detail("sid", "codex", appended, turn_id) is None


def test_web_search_migration_rebuilds_codex_pages_and_details(tmp_path):
    path = tmp_path / "source.jsonl"
    path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    for engine in ("codex", "claude", "dsh"):
        for name, event in (
            ("native", {"type": "turn_end", "ok": True}),
            ("legacy", {"type": "tool_use", "tool_use_id": "s", "tool": "webSearch", "input": {}}),
            ("shell", {"type": "tool_use", "tool_use_id": "x", "tool": "shell",
                       "input": {"command": "await tools.web__run({})"}}),
        ):
            events = (*_page(name).events, event)
            store.put_page(name, engine, source, before=None, limit=4, page=MaterializedHistoryPage(
                events=events, turns=materialize_history_turns(events), has_more=False,
                oldest_id=name, newest_id=name,
            ))
    with sqlite3.connect(store.path) as connection:
        connection.execute("PRAGMA user_version=68")
    migrated = HistoryIndexStore(tmp_path / "state")
    with sqlite3.connect(migrated.path) as connection:
        for table in ("history_pages", "history_turn_details"):
            # v69 reprojects Codex search, v70 reprojects Claude tool batches.
            assert connection.execute(f"SELECT engine FROM {table}").fetchall() == [("dsh",)] * 3


@pytest.mark.parametrize("before", [None, "earlier"])
def test_public_summary_cache_skips_legacy_codex_pages_but_keeps_detail(tmp_path, before):
    path = tmp_path / "source.jsonl"
    path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    events = (*_page("user").events, {"type": "process", "kind": "reasoning", "item_id": "r",
              "phase": "end", "status": "succeeded", "title": "思考", "summary": "public"})
    old = MaterializedHistoryPage(events=events, turns=_page("user").turns,
                                  has_more=False, oldest_id="user", newest_id="user")
    for engine in ("codex", "claude"):
        store.put_page(engine, engine, source, before=before, limit=4, page=old)
    # Existing pages used the raw wire cursor. Exercise a warm cache with
    # the same schema and source, including the stale-while-appending path.
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE history_pages SET before_cursor=?", (before or "",))
    store = HistoryIndexStore(tmp_path / "state")
    assert store.get_page("codex", "codex", source, before=before, limit=4) is None
    assert store.get_page("claude", "claude", source, before=before, limit=4) == old
    assert store.get_turn_detail("codex", "codex", source, "user") == events
    with path.open("a") as output:
        output.write("{}\n")
    appended = HistorySourceFingerprint.capture(path)
    assert store.get_append_page("codex", "codex", appended, before=before, limit=4) is None
    fresh = MaterializedHistoryPage(events=events, turns=materialize_history_turns(events),
                                    has_more=False, oldest_id="user", newest_id="user")
    assert fresh.turns[0]["processDetailState"] == "present"
    store.put_page("codex", "codex", source, before=before, limit=4, page=fresh)
    assert store.get_page("codex", "codex", source, before=before, limit=4) == fresh
    assert store.get_append_page("codex", "codex", appended, before=before, limit=4) == fresh


@pytest.mark.parametrize("old_version", [64, 65, 66, 67])
def test_question_migration_preserves_dsh_and_rebuilds_legacy_codex_rollouts(tmp_path, old_version):
    path = tmp_path / "source.jsonl"
    path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    for engine in ("codex", "claude", "dsh"):
        store.put_page(engine, engine, source, before=None, limit=4, page=_page(engine))
    events = (*_page("codex").events, {"type": "tool_use", "tool_use_id": "q", "tool": "ask_user",
              "server": "cc_remote_ask", "category": "mcp", "input": {"question": "Format?"}})
    store.put_page("codex", "codex", source, before="older", limit=4, page=MaterializedHistoryPage(
        events=events, turns=materialize_history_turns(events), has_more=False, oldest_id="codex", newest_id="codex",
    ))
    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")
    migrated = HistoryIndexStore(tmp_path / "state")
    with sqlite3.connect(migrated.path) as connection:
        for table in ("history_pages", "history_turn_details"):
            assert connection.execute(f"SELECT engine FROM {table}").fetchall() == [("dsh",)]


@pytest.mark.parametrize("old_version", [44, 45, 46, 47, 48, 49])
def test_return_receipt_migration_rebuilds_chat_projections_preserving_images(tmp_path, old_version):
    path = tmp_path / "source.jsonl"
    path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    for engine in ("codex", "claude", "dsh"):
        store.put_page(engine, engine, source, before=None, limit=4, page=_page(engine))
        store.put_image_asset(engine, engine, source, engine, "image",
                              "thumbnail", "image/png", 1, 1, engine.encode())
    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")
    migrated = HistoryIndexStore(tmp_path / "state")
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in ("history_pages", "history_turn_details"):
            assert sorted(connection.execute(f"SELECT engine FROM {table}").fetchall()) == []
        assert connection.execute("SELECT COUNT(*) FROM history_image_assets").fetchone()[0] == 3
    migrated.put_page("codex", "codex", source, before=None, limit=4, page=_page("new"))
    reopened = HistoryIndexStore(tmp_path / "state")
    assert reopened.get_page("codex", "codex", source, before=None, limit=4) == _page("new")



@pytest.mark.parametrize("old_version", [50, 51, 52, 53, 54, 55, 56, 57])
def test_narrative_migration_preserves_dsh_and_assets(tmp_path, old_version):
    path = tmp_path / "source.jsonl"
    path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(_compact_row("goal"))
    assert _compact_index(store, transcript).leaf == "goal"
    for engine in ("codex", "claude", "dsh"):
        store.put_page(engine, engine, source, before=None, limit=4, page=_page(engine))
        store.put_image_asset(engine, engine, source, engine, "image",
                              "thumbnail", "image/png", 1, 1, engine.encode())
    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")
    migrated = HistoryIndexStore(tmp_path / "state")
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in ("history_pages", "history_turn_details"):
            assert sorted(connection.execute(f"SELECT engine FROM {table}").fetchall()) == [
                ("dsh",)]
        assert connection.execute("SELECT COUNT(*) FROM history_image_assets").fetchone()[0] == 3
        # Visible-user cursors (including native /goal) rebuild only before v56.
        assert connection.execute("SELECT COUNT(*) FROM claude_compact_records").fetchone()[0] == (
            0 if old_version < 56 else 1)
    migrated.put_page("claude", "claude", source, before=None, limit=4, page=_page("repaired"))
    reopened = HistoryIndexStore(tmp_path / "state")
    assert reopened.get_page("claude", "claude", source, before=None, limit=4) == _page("repaired")


def test_history_index_roundtrip_is_bound_to_exact_source_snapshot(tmp_path):
    source_path = tmp_path / "rollout.jsonl"
    source_path.write_text('{"type":"first"}\n')
    source = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(tmp_path / "state")

    assert store.get_page(
        "session-1", "codex", source, before=None, limit=4) is None
    assert store.put_page(
        "session-1", "codex", source, before=None, limit=4,
        page=_page("first", more=True),
    ) is True
    assert store.get_page(
        "session-1", "codex", source, before=None, limit=4,
    ) == _page("first", more=True)

    # An append changes the source identity; stale narrative is never returned.
    with source_path.open("a") as stream:
        stream.write('{"type":"second"}\n')
    changed = HistorySourceFingerprint.capture(source_path)
    assert changed.token != source.token
    assert store.get_page(
        "session-1", "codex", changed, before=None, limit=4) is None


@pytest.mark.parametrize(("kind", "table"), [
    ("page", "history_pages"),
    ("summary", "history_pages"),
    ("detail", "history_turn_details"),
    ("snapshot", "history_turn_details"),
    ("fallback", "history_pages"),
    ("agent", "history_agent_details"),
    ("image", "history_image_assets"),
])
def test_history_hit_does_not_wait_for_another_writer(tmp_path, kind, table):
    path = tmp_path / "source.jsonl"
    path.write_bytes(b"{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    page = _page("turn")
    args = ("sid", "codex", source)
    assert store.put_page(*args, before=None, limit=4, page=page)
    store.put_agent_detail("sid", source, "run", page.events)
    store.put_image_asset(*args, "turn", "img", "thumbnail", "image/png", 1, 1, b"png")

    def read():
        if kind in ("page", "summary"):
            return store.get_page(*args, before=None, limit=4, summary_only=kind == "summary")
        if kind == "snapshot":
            return store.get_turn_detail_by_snapshot(
                "sid", "codex", source.token, history_turn_snapshot_hash("turn"))
        if kind == "agent":
            return store.get_agent_detail("sid", source, "run")
        if kind == "image":
            return store.get_image_asset(*args, "turn", "img", "thumbnail")
        return store.get_turn_detail(*args, "turn")

    with closing(sqlite3.connect(store.path, isolation_level=None)) as writer:
        if kind == "fallback":
            writer.execute("DELETE FROM history_turn_details")
        expected = read()
        assert expected is not None
        writer.execute(f"UPDATE {table} SET accessed_at=0")
        # The writer cannot finish until the cache hit returns.
        writer.execute("BEGIN IMMEDIATE")
        assert read() == expected
        writer.rollback()
        stamp = f"SELECT accessed_at FROM {table}"
        assert writer.execute(stamp).fetchone()[0] == 0
        assert read() == expected
        assert writer.execute(stamp).fetchone()[0] > 0


def test_detail_repair_and_page_touch_share_the_write_transaction(tmp_path):
    path = tmp_path / "source.jsonl"
    path.write_bytes(b"{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    page = _page("turn")
    assert store.put_page("sid", "codex", source, before=None, limit=4, page=page)
    with closing(sqlite3.connect(store.path, isolation_level=None)) as db:
        db.execute("UPDATE history_turn_details SET payload_json=x'ff'")
        db.execute("UPDATE history_pages SET accessed_at=0")
        assert store.get_turn_detail("sid", "codex", source, "turn") == page.events
        assert db.execute("SELECT count(*) FROM history_turn_details").fetchone()[0] == 0
        assert db.execute("SELECT accessed_at FROM history_pages").fetchone()[0] > 0


def test_history_hit_propagates_unrelated_write_errors(tmp_path):
    path = tmp_path / "source.jsonl"
    path.write_bytes(b"{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    assert store.put_page("sid", "codex", source, before=None, limit=4, page=_page("turn"))
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("""
            CREATE TRIGGER fail_touch BEFORE UPDATE OF accessed_at ON history_pages
            BEGIN SELECT missing_function(); END
        """)
    with pytest.raises(sqlite3.OperationalError, match="missing_function"):
        store.get_page("sid", "codex", source, before=None, limit=4)


def test_history_source_append_validation_rejects_truncate_and_replace(tmp_path):
    source_path = tmp_path / "rollout.jsonl"
    source_path.write_bytes(b"first\n")
    original = HistorySourceFingerprint.capture(source_path)

    with source_path.open("ab") as source:
        source.write(b"second\n")
    appended = HistorySourceFingerprint.capture(source_path)
    assert history_source_extends(original, appended)

    source_path.write_bytes(b"first\n")
    truncated = HistorySourceFingerprint.capture(source_path)
    assert not history_source_extends(appended, truncated)

    replacement = tmp_path / "replacement.jsonl"
    replacement.write_bytes(b"first\nsecond\n")
    os.replace(replacement, source_path)
    replaced = HistorySourceFingerprint.capture(source_path)
    assert not history_source_extends(appended, replaced)


def test_history_index_invalidates_obsolete_cached_turn_schema_and_rebuilds(
    tmp_path,
):
    source_path = tmp_path / "rollout.jsonl"
    source_path.write_text('{"type":"first"}\n')
    source = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(tmp_path / "state")
    page = MaterializedHistoryPage(
        events=({"type": "user_msg", "msg_id": "message-1", "prompt": "hi"},),
        has_more=False,
        oldest_id="message-1",
        newest_id="message-1",
        turns=({"id": "message-1", "prompt": "hi"},),
    )
    assert store.put_page(
        "session-1", "codex", source, before=None, limit=4, page=page)

    # Simulate a retained pre-schema cache row.  ``origin`` is deliberately
    # forbidden by ConversationTurn and must invalidate, rather than leak to
    # the browser or make the current process crash while constructing History.
    with sqlite3.connect(store.path) as connection:
        row = connection.execute(
            "SELECT payload_json FROM history_pages WHERE session_id=?",
            ("session-1",),
        ).fetchone()
        payload = json.loads(bytes(row[0]).decode("utf-8"))
        payload["turns"][0]["origin"] = "legacy-cache"
        connection.execute(
            "UPDATE history_pages SET payload_json=? WHERE session_id=?",
            (json.dumps(payload).encode("utf-8"), "session-1"),
        )

    assert store.get_page(
        "session-1", "codex", source, before=None, limit=4) is None

    # The engine-backed caller can now replace the discarded projection.
    assert store.put_page(
        "session-1", "codex", source, before=None, limit=4, page=page)
    assert store.get_page(
        "session-1", "codex", source, before=None, limit=4) == page


def test_turn_detail_survives_append_but_not_destructive_invalidation(tmp_path):
    source_path = tmp_path / "rollout.jsonl"
    source_path.write_text('{"type":"first"}\n')
    source = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(tmp_path / "state")
    events = (
        {"type": "user_msg", "msg_id": "message-1", "prompt": "inspect"},
        {"type": "tool_use", "tool_use_id": "tool-1", "tool": "Read",
         "input": {"file_path": "/tmp/example"}},
        {"type": "tool_result", "tool_use_id": "tool-1", "content": "ok",
         "is_error": False},
        {"type": "turn_end", "turn_id": "turn-1",
         "result": {"subtype": "success", "duration_ms": 1,
                    "is_error": False}},
    )
    page = MaterializedHistoryPage(
        events=events, has_more=False,
        oldest_id="message-1", newest_id="message-1",
        turns=materialize_history_turns(events),
    )
    assert store.put_page(
        "session-1", "codex", source, before=None, limit=4, page=page)
    assert store.get_turn_detail(
        "session-1", "codex", source, "message-1") == events

    # A later append changes the page fingerprint but cannot change an already
    # completed turn, so detail painted from the previous snapshot remains valid.
    with source_path.open("a") as stream:
        stream.write('{"type":"second"}\n')
    changed = HistorySourceFingerprint.capture(source_path)
    assert store.get_turn_detail(
        "session-1", "codex", changed, "message-1") == events

    store.invalidate_session("session-1")
    assert store.get_turn_detail(
        "session-1", "codex", changed, "message-1") is None


def test_turn_detail_snapshot_lookup_is_immutable_and_scope_bound(tmp_path):
    source_path = tmp_path / "rollout.jsonl"
    source_path.write_text('{"type":"first"}\n')
    original = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(tmp_path / "state")
    original_events = (
        {"type": "user_msg", "msg_id": "message-1", "prompt": "inspect"},
        {"type": "process", "item_id": "old-step", "phase": "end"},
        {"type": "turn_end", "turn_id": "native-1", "result": {
            "subtype": "success", "duration_ms": 1, "is_error": False,
        }},
    )
    store.put_turn_details(
        "session-1", "codex", original, original_events)

    first = store.get_turn_detail_snapshot(
        "session-1", "codex", original, "message-1")
    assert first == MaterializedTurnDetail(
        events=original_events,
        turn_id="message-1",
        source_token=original.token,
    )

    with source_path.open("a") as stream:
        stream.write('{"type":"second"}\n')
    appended = HistorySourceFingerprint.capture(source_path)
    appended_events = (
        {"type": "user_msg", "msg_id": "message-1", "prompt": "inspect"},
        {"type": "process", "item_id": "new-step", "phase": "end"},
        {"type": "turn_end", "turn_id": "native-1", "result": {
            "subtype": "success", "duration_ms": 2, "is_error": False,
        }},
    )
    store.put_turn_details(
        "session-1", "codex", appended, appended_events)

    turn_hash = history_turn_snapshot_hash("message-1")
    assert store.get_turn_detail_by_snapshot(
        "session-1", "codex", original.token, turn_hash,
    ) == first
    assert store.get_turn_detail_by_snapshot(
        "session-1", "codex", appended.token, turn_hash,
    ) == MaterializedTurnDetail(
        events=appended_events,
        turn_id="message-1",
        source_token=appended.token,
    )
    assert store.get_turn_detail_by_snapshot(
        "session-2", "codex", original.token, turn_hash,
    ) is None
    assert store.get_turn_detail_by_snapshot(
        "session-1", "claude", original.token, turn_hash,
    ) is None
    assert store.get_turn_detail_by_snapshot(
        "session-1", "codex", original.token,
        history_turn_snapshot_hash("message-2"),
    ) is None

    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "DELETE FROM history_turn_details "
            "WHERE session_id=? AND engine=? AND source_token=?",
            ("session-1", "codex", original.token),
        )
    assert store.get_turn_detail_by_snapshot(
        "session-1", "codex", original.token, turn_hash,
    ) is None


def test_turn_detail_recovers_from_retained_page_after_detail_lru_eviction(
    tmp_path,
):
    source_path = tmp_path / "rollout.jsonl"
    source_path.write_text('{"type":"first"}\n')
    source = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(tmp_path / "state")
    events = (
        {"type": "user_msg", "msg_id": "message-1", "prompt": "inspect"},
        {"type": "tool_use", "tool_use_id": "tool-1", "tool": "Read",
         "input": {"file_path": "/tmp/example"}},
        {"type": "tool_result", "tool_use_id": "tool-1", "content": "ok",
         "is_error": False},
        {"type": "turn_end", "turn_id": "turn-1",
         "result": {"subtype": "success", "duration_ms": 1,
                    "is_error": False}},
    )
    page = MaterializedHistoryPage(
        events=events, has_more=False,
        oldest_id="message-1", newest_id="message-1",
        turns=materialize_history_turns(events),
    )
    assert store.put_page(
        "session-1", "codex", source, before=None, limit=4, page=page)

    # Detail rows have a tighter independent LRU than retained pages.  A summary
    # must not advertise an expandable turn that can no longer be recovered
    # while the containing canonical page is still present.
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "DELETE FROM history_turn_details WHERE session_id=?",
            ("session-1",),
        )

    assert store.get_page(
        "session-1", "codex", source, before=None, limit=4) == page
    assert store.get_turn_detail(
        "session-1", "codex", source, "message-1") == events


@pytest.mark.parametrize("controls", [
    (),
    ({"type": "model", "model": "claude-test"},),
    ({"type": "model", "model": "claude-test"}, {"type": "effort", "effort": "high"}),
], ids=["empty", "model", "model-and-effort"])
def test_summary_cache_read_skips_full_events_without_losing_detail(tmp_path, controls):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text('{"type":"first"}\n')
    source = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(tmp_path / "state")
    detail = (
        {"type": "user_msg", "msg_id": "message-1", "prompt": "inspect"},
        {"type": "tool_use", "tool_use_id": "tool-1", "tool": "Read",
         "input": {"file_path": "/tmp/example"}},
        {"type": "tool_result", "tool_use_id": "tool-1", "content": "ok",
         "is_error": False},
        {"type": "turn_end", "turn_id": "turn-1",
         "result": {"subtype": "success", "duration_ms": 1,
                    "is_error": False}},
    )
    events = controls + detail
    page = MaterializedHistoryPage(
        events=events,
        has_more=False,
        oldest_id="message-1",
        newest_id="message-1",
        turns=materialize_history_turns(events),
    )
    assert store.put_page(
        "session-1", "claude", source,
        before=None, limit=4, page=page,
    )

    summary = store.get_page(
        "session-1", "claude", source,
        before=None, limit=4, summary_only=True,
    )
    assert summary is not None
    assert summary.events == controls
    assert summary.turns == page.turns

    # The source-complete page remains available to compatibility full-history
    # callers and to TurnDetail's retained-page fallback.
    assert store.get_page(
        "session-1", "claude", source,
        before=None, limit=4,
    ) == page
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "DELETE FROM history_turn_details WHERE session_id=?",
            ("session-1",),
        )
    assert store.get_turn_detail(
        "session-1", "claude", source, "message-1",
    ) == detail


@pytest.mark.parametrize("summary_only", [False, True])
def test_page_read_does_not_retry_unrelated_sqlite_failures(summary_only):
    class BrokenConnection:
        def __init__(self):
            self.calls = 0

        def execute(self, _sql, _parameters):
            self.calls += 1
            raise sqlite3.OperationalError("database is locked")

    store = object.__new__(HistoryIndexStore)
    store._summary_json_sql_available = None
    connection = BrokenConnection()

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        store._select_page_row(
            connection,
            summary_only=summary_only,
            projected_sql="SELECT projected",
            raw_sql="SELECT raw",
            parameters=(),
        )

    assert connection.calls == 1


def test_missing_sqlite_json_projection_falls_back_only_once():
    class Cursor:
        def __init__(self, value):
            self.value = value

        def fetchone(self):
            return self.value

    class JsonlessConnection:
        def __init__(self):
            self.calls = []

        def execute(self, sql, _parameters):
            self.calls.append(sql)
            if sql == "SELECT projected":
                raise sqlite3.OperationalError(
                    "no such function: json_set")
            return Cursor("raw-row")

    store = object.__new__(HistoryIndexStore)
    store._summary_json_sql_available = None
    connection = JsonlessConnection()
    kwargs = {
        "summary_only": True,
        "projected_sql": "SELECT projected",
        "raw_sql": "SELECT raw",
        "parameters": (),
    }

    assert store._select_page_row(connection, **kwargs) == "raw-row"
    assert store._summary_json_sql_available is False
    assert store._select_page_row(connection, **kwargs) == "raw-row"
    assert connection.calls == [
        "SELECT projected", "SELECT raw", "SELECT raw",
    ]


def test_history_index_separates_cursor_limit_engine_and_session(tmp_path):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(tmp_path / "state")
    store.put_page(
        "session-1", "claude", source, before="turn-5", limit=12,
        page=_page("older"),
    )

    assert store.get_page(
        "session-1", "claude", source, before="turn-5", limit=12,
    ) == _page("older")
    assert store.get_page(
        "session-1", "claude", source, before=None, limit=12) is None
    assert store.get_page(
        "session-1", "claude", source, before="turn-5", limit=4) is None
    assert store.get_page(
        "session-1", "codex", source, before="turn-5", limit=12) is None
    assert store.get_page(
        "session-2", "claude", source, before="turn-5", limit=12) is None


def test_history_index_is_bounded_and_invalidatable(tmp_path):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(
        tmp_path / "state", max_entries=2, max_bytes=16 * 1024)

    for index in range(3):
        store.put_page(
            f"session-{index}", "claude", source,
            before=None, limit=4, page=_page(f"page-{index}"),
        )
    hits = [
        store.get_page(
            f"session-{index}", "claude", source, before=None, limit=4)
        for index in range(3)
    ]
    assert sum(page is not None for page in hits) == 2

    store.invalidate_session("session-2")
    assert store.get_page(
        "session-2", "claude", source, before=None, limit=4) is None
    assert oct(os.stat(store.path).st_mode & 0o777) == "0o600"


def test_agent_detail_cache_is_source_bound_and_invalidatable(tmp_path):
    source_path = tmp_path / "agent.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(tmp_path / "state")
    events = ({"type": "delta", "text": "agent output"},)

    store.put_agent_detail("session-1", source, "agent-run", events)
    assert store.get_agent_detail(
        "session-1", source, "agent-run") == events

    source_path.write_text("{}\n{}\n")
    changed = HistorySourceFingerprint.capture(source_path)
    assert store.get_agent_detail(
        "session-1", changed, "agent-run") is None

    store.invalidate_session("session-1")
    assert store.get_agent_detail(
        "session-1", source, "agent-run") is None


@pytest.mark.parametrize("old_version", [32, 33])
def test_paged_file_migration_rebuilds_summaries_once_without_removing_assets(tmp_path, old_version):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(tmp_path / "state")
    for engine in ("claude", "codex"):
        store.put_page(engine, engine, source, before=None, limit=4, page=_page(engine))
        store.put_image_asset(engine, engine, source, engine, "image",
                              "thumbnail", "image/png", 1, 1, engine.encode())
    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")
    migrated = HistoryIndexStore(tmp_path / "state")
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in ("history_pages", "history_turn_details"):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='codex'"
            ).fetchone()[0] == 0
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='claude'"
            ).fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM history_image_assets").fetchone()[0] == 2
    assert migrated.get_page("claude", "claude", source, before=None, limit=4) is None
    assert migrated.put_page("codex", "codex", source, before=None, limit=4, page=_page("codex"))
    reopened = HistoryIndexStore(tmp_path / "state")
    assert reopened.get_page("codex", "codex", source, before=None, limit=4) is not None


@pytest.mark.parametrize("old_version", [41, 42])
def test_compact_migration_rebuilds_claude_details_and_preserves_assets(tmp_path, old_version):
    path = tmp_path / "source.jsonl"
    path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    for engine in ("claude", "codex"):
        store.put_page(engine, engine, source, before=None, limit=4, page=_page(engine))
        store.put_image_asset(engine, engine, source, engine, "image",
                              "thumbnail", "image/png", 1, 1, engine.encode())
    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")
    migrated = HistoryIndexStore(tmp_path / "state")
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        assert connection.execute(
            "SELECT engine FROM history_pages").fetchall() == []
        assert connection.execute(
            "SELECT engine FROM history_turn_details").fetchall() == []
        assert connection.execute("SELECT COUNT(*) FROM history_image_assets").fetchone()[0] == 2
    assert migrated.put_page("codex", "codex", source, before=None, limit=4, page=_page("rebuilt"))
    reopened = HistoryIndexStore(tmp_path / "state")
    assert reopened.get_page("codex", "codex", source, before=None, limit=4) == _page("rebuilt")


@pytest.mark.parametrize("old_version", [34, 35, 36, 37])
def test_narrative_migration_preserves_assets(tmp_path, old_version):
    path = tmp_path / "rollout.jsonl"
    path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    for engine in ("claude", "codex"):
        store.put_page(engine, engine, source, before=None, limit=4, page=_page(engine))
        store.put_image_asset(engine, engine, source, engine, "image", "thumbnail", "image/png", 1, 1, b"image")
    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")
    migrated = HistoryIndexStore(tmp_path / "state")
    assert migrated.get_page("codex", "codex", source, before=None, limit=4) is None
    assert migrated.get_page("claude", "claude", source, before=None, limit=4) is None
    with sqlite3.connect(store.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM history_turn_details WHERE engine='codex'").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM history_turn_details WHERE engine='claude'").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM history_image_assets").fetchone()[0] == 2
    migrated.put_page("codex", "codex", source, before=None, limit=4, page=_page("rebuilt"))
    reopened = HistoryIndexStore(tmp_path / "state")
    assert reopened.get_page("codex", "codex", source, before=None, limit=4) == _page("rebuilt")


@pytest.mark.parametrize("old_version", [38, 39])
def test_background_and_summary_migrations_preserve_source_assets(tmp_path, old_version):
    path = tmp_path / "source.jsonl"
    path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(path)
    store = HistoryIndexStore(tmp_path / "state")
    for engine in ("claude", "codex", "dsh"):
        store.put_page(engine, engine, source, before=None, limit=4, page=_page(engine))
        store.put_image_asset(engine, engine, source, engine, "image", "thumbnail", "image/png", 1, 1, b"image")
    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")
    migrated = HistoryIndexStore(tmp_path / "state")
    assert migrated.get_page("claude", "claude", source, before=None, limit=4) is None
    assert migrated.get_page("codex", "codex", source, before=None, limit=4) is None
    assert migrated.get_page("dsh", "dsh", source, before=None, limit=4) is None
    with sqlite3.connect(store.path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM history_image_assets").fetchone()[0] == 3
    migrated.put_page("claude", "claude", source, before=None, limit=4, page=_page("rebuilt"))
    assert HistoryIndexStore(tmp_path / "state").get_page(
        "claude", "claude", source, before=None, limit=4) == _page("rebuilt")


def test_v19_migration_rebuilds_history_and_adds_agent_details(tmp_path):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)
    assert store.put_page(
        "session-1", "claude", source, before=None, limit=4,
        page=_page("session-1"),
    )

    with sqlite3.connect(store.path) as connection:
        connection.execute("DROP TABLE history_agent_details")
        connection.execute("PRAGMA user_version=19")

    migrated = HistoryIndexStore(state_dir)
    assert migrated.get_page(
        "session-1", "claude", source, before=None, limit=4) is None
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        assert connection.execute(
            "SELECT COUNT(*) FROM history_agent_details").fetchone()[0] == 0


def test_v20_migration_rebuilds_codex_and_claude_identity_projections(tmp_path):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert store.put_page(
            session_id, engine, source, before=None, limit=4,
            page=_page(session_id),
        )
        store.put_image_asset(
            session_id, engine, source, session_id, f"{engine}-image",
            "thumbnail", "image/png", 1, 1, engine.encode(),
        )

    with sqlite3.connect(store.path) as connection:
        connection.execute("PRAGMA user_version=20")

    migrated = HistoryIndexStore(state_dir)
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in ("history_pages", "history_turn_details"):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='claude'"
            ).fetchone()[0] == 0
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='codex'"
            ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM history_image_assets"
        ).fetchone()[0] == 2

    assert migrated.get_page(
        "claude-session", "claude", source, before=None, limit=4,
    ) is None
    assert migrated.get_page(
        "codex-session", "codex", source, before=None, limit=4,
    ) is None
    assert migrated.get_image_asset(
        "codex-session", "codex", source,
        "codex-session", "codex-image", "thumbnail",
    ) == ("image/png", 1, 1, b"codex")


def test_v21_migration_rebuilds_claude_alias_and_codex_process_projections(
    tmp_path,
):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert store.put_page(
            session_id,
            engine,
            source,
            before=None,
            limit=4,
            page=_page(session_id),
        )
        store.put_image_asset(
            session_id,
            engine,
            source,
            session_id,
            f"{engine}-image",
            "thumbnail",
            "image/png",
            1,
            1,
            engine.encode(),
        )

    with sqlite3.connect(store.path) as connection:
        connection.execute("PRAGMA user_version=21")

    migrated = HistoryIndexStore(state_dir)
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in ("history_pages", "history_turn_details"):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='claude'"
            ).fetchone()[0] == 0
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='codex'"
            ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM history_image_assets"
        ).fetchone()[0] == 2

    assert migrated.get_page(
        "claude-session", "claude", source, before=None, limit=4,
    ) is None
    assert migrated.get_page(
        "codex-session", "codex", source, before=None, limit=4,
    ) is None


def test_v22_migration_applies_codex_and_claude_projection_repairs(
    tmp_path,
):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert store.put_page(
            session_id,
            engine,
            source,
            before=None,
            limit=4,
            page=_page(session_id),
        )
        store.put_image_asset(
            session_id,
            engine,
            source,
            session_id,
            f"{engine}-image",
            "thumbnail",
            "image/png",
            1,
            1,
            engine.encode(),
        )

    with sqlite3.connect(store.path) as connection:
        connection.execute("PRAGMA user_version=22")

    migrated = HistoryIndexStore(state_dir)
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in ("history_pages", "history_turn_details"):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='claude'"
            ).fetchone()[0] == 0
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='codex'"
            ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM history_image_assets"
        ).fetchone()[0] == 2

    assert migrated.get_page(
        "claude-session", "claude", source, before=None, limit=4,
    ) is None
    assert migrated.get_page(
        "codex-session", "codex", source, before=None, limit=4,
    ) is None


@pytest.mark.parametrize("old_version", [23, 24])
def test_recent_migration_applies_codex_and_claude_projection_repairs(
    tmp_path,
    old_version,
):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert store.put_page(
            session_id,
            engine,
            source,
            before=None,
            limit=4,
            page=_page(session_id),
        )
        store.put_image_asset(
            session_id,
            engine,
            source,
            session_id,
            f"{engine}-image",
            "thumbnail",
            "image/png",
            1,
            1,
            engine.encode(),
        )
    agent_events = ({"type": "delta", "text": "agent output"},)
    store.put_agent_detail(
        "claude-session", source, "agent-run", agent_events)

    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")

    migrated = HistoryIndexStore(state_dir)
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in ("history_pages", "history_turn_details"):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='claude'"
            ).fetchone()[0] == 0
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='codex'"
            ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM history_image_assets"
        ).fetchone()[0] == 2
        assert connection.execute(
            "SELECT COUNT(*) FROM history_agent_details"
        ).fetchone()[0] == 1

    assert migrated.get_page(
        "claude-session", "claude", source, before=None, limit=4,
    ) is None
    assert migrated.get_page(
        "codex-session", "codex", source, before=None, limit=4,
    ) is None
    assert migrated.get_image_asset(
        "codex-session", "codex", source,
        "codex-session", "codex-image", "thumbnail",
    ) == ("image/png", 1, 1, b"codex")
    assert migrated.get_agent_detail(
        "claude-session", source, "agent-run",
    ) == agent_events


@pytest.mark.parametrize("old_version", [25, 26, 27, 28, 29, 30, 31])
def test_async_question_migration_preserves_assets(
    tmp_path, old_version,
):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert store.put_page(
            session_id,
            engine,
            source,
            before=None,
            limit=4,
            page=_page(session_id),
        )
        store.put_image_asset(
            session_id,
            engine,
            source,
            session_id,
            f"{engine}-image",
            "thumbnail",
            "image/png",
            1,
            1,
            engine.encode(),
        )
    agent_events = ({"type": "delta", "text": "agent output"},)
    store.put_agent_detail(
        "claude-session", source, "agent-run", agent_events)

    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")

    migrated = HistoryIndexStore(state_dir)
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in ("history_pages", "history_turn_details"):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='claude'"
            ).fetchone()[0] == 0
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='codex'"
            ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM history_image_assets"
        ).fetchone()[0] == 2
        assert connection.execute(
            "SELECT COUNT(*) FROM history_agent_details"
        ).fetchone()[0] == 1

    assert migrated.get_page(
        "claude-session", "claude", source, before=None, limit=4,
    ) is None
    assert migrated.get_page(
        "codex-session", "codex", source, before=None, limit=4,
    ) is None
    assert migrated.get_image_asset(
        "claude-session", "claude", source,
        "claude-session", "claude-image", "thumbnail",
    ) == ("image/png", 1, 1, b"claude")
    assert migrated.get_agent_detail(
        "claude-session", source, "agent-run",
    ) == agent_events


def test_async_summary_migration_rebuilds_once_without_source_changes(tmp_path):
    source_path = tmp_path / "rollout.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)
    events = (
        {"type": "user_msg", "msg_id": "user", "prompt": "test"},
        {"type": "delta", "message_id": "question", "channel": "commentary",
         "text": "Question?"},
        {"type": "assistant_msg_end", "message_id": "question",
         "delivery": "async", "questions": [{"title": "Question?"}]},
        {"type": "delta", "message_id": "answer", "channel": "unknown",
         "text": "Finished."},
        {"type": "turn_end", "reason": "success"},
    )
    repaired = materialize_history_turns(events)
    stale = dict(repaired[0], blocks=[repaired[0]["blocks"][0]])
    page = MaterializedHistoryPage(
        events=events, turns=(stale,), has_more=False,
        oldest_id="user", newest_id="user",
    )
    assert store.put_page("session", "codex", source, before=None, limit=4, page=page)
    with sqlite3.connect(store.path) as connection:
        connection.execute("PRAGMA user_version=28")

    migrated = HistoryIndexStore(state_dir)
    assert HistorySourceFingerprint.capture(source_path).token == source.token
    assert migrated.get_page("session", "codex", source, before=None, limit=4) is None
    detail = migrated.get_turn_detail("session", "codex", source, "user")
    assert detail is None  # v30 also rebuilds generated-image references.
    rebuilt = MaterializedHistoryPage(
        events=events, turns=repaired, has_more=False,
        oldest_id="user", newest_id="user",
    )
    assert migrated.put_page(
        "session", "codex", source, before=None, limit=4, page=rebuilt)
    reopened = HistoryIndexStore(state_dir)
    restored = reopened.get_page("session", "codex", source, before=None, limit=4)
    assert restored == rebuilt
    assert [b["text"] for b in restored.turns[0]["blocks"]] == ["Question?", "Finished."]


@pytest.mark.parametrize("old_version", [6, 7, 8, 9])
def test_legacy_migration_rebuilds_all_derived_history_rows(
        tmp_path, old_version):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert store.put_page(
            session_id, engine, source, before=None, limit=4,
            page=_page(session_id),
        )
        store.put_image_asset(
            session_id, engine, source, session_id, f"{engine}-image",
            "thumbnail", "image/png", 1, 1, engine.encode(),
        )

    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")
        for table in (
            "history_pages",
            "history_turn_details",
            "history_image_assets",
        ):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='claude'"
            ).fetchone()[0] == 1
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='codex'"
            ).fetchone()[0] == 1

    migrated = HistoryIndexStore(state_dir)
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in (
            "history_pages",
            "history_turn_details",
            "history_image_assets",
        ):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0] == 0

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert migrated.get_page(
            session_id, engine, source, before=None, limit=4,
        ) is None
        assert migrated.get_turn_detail(
            session_id, engine, source, session_id,
        ) is None
        assert migrated.get_image_asset(
            session_id, engine, source, session_id, f"{engine}-image",
            "thumbnail",
        ) is None


def test_v10_migration_invalidates_changed_projection_rows(tmp_path):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert store.put_page(
            session_id, engine, source, before=None, limit=4,
            page=_page(session_id),
        )
        store.put_image_asset(
            session_id, engine, source, session_id, f"{engine}-image",
            "thumbnail", "image/png", 1, 1, engine.encode(),
        )

    with sqlite3.connect(store.path) as connection:
        connection.execute("PRAGMA user_version=10")

    migrated = HistoryIndexStore(state_dir)
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in (
            "history_pages", "history_turn_details", "history_image_assets",
        ):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='claude'"
            ).fetchone()[0] == 0
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='codex'"
            ).fetchone()[0] == (
                1 if table == "history_image_assets" else 0)

    assert migrated.get_page(
        "claude-session", "claude", source, before=None, limit=4,
    ) is None
    assert migrated.get_page(
        "codex-session", "codex", source, before=None, limit=4,
    ) is None
    assert migrated.get_image_asset(
        "codex-session", "codex", source,
        "codex-session", "codex-image", "thumbnail",
    ) == ("image/png", 1, 1, b"codex")


def test_v11_migration_invalidates_claude_pages_and_adds_compact_index(
    tmp_path,
):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)
    assert store.put_page(
        "claude-session", "claude", source, before=None, limit=4,
        page=_page("claude-session"),
    )

    with sqlite3.connect(store.path) as connection:
        for table in (
            "claude_compact_sources",
            "claude_compact_records",
            "claude_compact_queue",
        ):
            connection.execute(f"DROP TABLE {table}")
        connection.execute("PRAGMA user_version=11")

    migrated = HistoryIndexStore(state_dir)
    assert migrated.get_page(
        "claude-session", "claude", source, before=None, limit=4,
    ) is None
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    assert {
        "claude_compact_sources",
        "claude_compact_records",
        "claude_compact_queue",
    } <= tables


@pytest.mark.parametrize("old_version", [12, 13, 14])
def test_recent_migration_invalidates_changed_projection_rows(
    tmp_path, old_version,
):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert store.put_page(
            session_id, engine, source, before=None, limit=4,
            page=_page(session_id),
        )
        store.put_image_asset(
            session_id, engine, source, session_id, f"{engine}-image",
            "thumbnail", "image/png", 1, 1, engine.encode(),
        )

    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "INSERT INTO claude_compact_sources ("
            "source_path, source_device, source_inode, indexed_size, "
            "source_head_sha256, source_tail_sha256, record_count, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (str(source_path), 1, 2, 3, "head", "tail", 1, 1.0),
        )
        connection.execute(f"PRAGMA user_version={old_version}")

    migrated = HistoryIndexStore(state_dir)
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in (
            "history_pages", "history_turn_details", "history_image_assets",
        ):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='claude'"
            ).fetchone()[0] == 0
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='codex'"
            ).fetchone()[0] == (
                1 if table == "history_image_assets" else 0)
        assert connection.execute(
            "SELECT COUNT(*) FROM claude_compact_sources"
        ).fetchone()[0] == 0


@pytest.mark.parametrize("old_version", [15, 16])
def test_owner_and_interrupt_alias_migration_invalidates_both_projections(
    tmp_path, old_version,
):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert store.put_page(
            session_id, engine, source, before=None, limit=4,
            page=_page(session_id),
        )
        store.put_image_asset(
            session_id, engine, source, session_id, f"{engine}-image",
            "thumbnail", "image/png", 1, 1, engine.encode(),
        )

    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")

    migrated = HistoryIndexStore(state_dir)
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        for table in ("history_pages", "history_turn_details"):
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='claude'"
            ).fetchone()[0] == 0
            assert connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE engine='codex'"
            ).fetchone()[0] == 0
        for engine in ("claude", "codex"):
            assert connection.execute(
                "SELECT COUNT(*) FROM history_image_assets WHERE engine=?",
                (engine,),
            ).fetchone()[0] == 1

    assert migrated.get_page(
        "claude-session", "claude", source, before=None, limit=4,
    ) is None
    assert migrated.get_page(
        "codex-session", "codex", source, before=None, limit=4,
    ) is None
    assert migrated.get_image_asset(
        "codex-session", "codex", source,
        "codex-session", "codex-image", "thumbnail",
    ) == ("image/png", 1, 1, b"codex")


@pytest.mark.parametrize("old_version", [17, 18])
def test_recent_summary_migration_rebuilds_pages_but_preserves_source_assets(
    tmp_path, old_version,
):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    state_dir = tmp_path / "state"
    store = HistoryIndexStore(state_dir)

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert store.put_page(
            session_id,
            engine,
            source,
            before=None,
            limit=4,
            page=_page(session_id),
        )
        store.put_image_asset(
            session_id,
            engine,
            source,
            session_id,
            f"{engine}-image",
            "thumbnail",
            "image/png",
            1,
            1,
            engine.encode(),
        )

    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={old_version}")

    migrated = HistoryIndexStore(state_dir)
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
        assert connection.execute(
            "SELECT COUNT(*) FROM history_pages"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM history_turn_details WHERE engine='claude'"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM history_turn_details WHERE engine='codex'"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM history_image_assets"
        ).fetchone()[0] == 2

    for engine in ("claude", "codex"):
        session_id = f"{engine}-session"
        assert migrated.get_page(
            session_id, engine, source, before=None, limit=4,
        ) is None
        assert migrated.get_turn_detail(
            session_id, engine, source, session_id,
        ) is None
        assert migrated.get_image_asset(
            session_id,
            engine,
            source,
            session_id,
            f"{engine}-image",
            "thumbnail",
        ) == ("image/png", 1, 1, engine.encode())


def test_history_index_rejects_one_page_larger_than_total_budget(tmp_path):
    source_path = tmp_path / "transcript.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(tmp_path / "state", max_bytes=1024)
    page = MaterializedHistoryPage(
        events=({"type": "delta", "text": "x" * 2048},),
        has_more=False,
        oldest_id="turn-1",
        newest_id="turn-1",
    )

    assert store.put_page(
        "session-1", "claude", source, before=None, limit=4, page=page,
    ) is False
    assert store.get_page(
        "session-1", "claude", source, before=None, limit=4) is None


def test_materialized_turn_keeps_final_answer_and_defers_process_detail():
    events = [
        {"type": "model", "model": "gpt-test"},
        {"type": "user_msg", "msg_id": "message-1", "prompt": "inspect",
         "ts": 10.0},
        {"type": "assistant_msg_start", "message_id": "commentary-1",
         "channel": "commentary", "ts": 11.0},
        {"type": "delta", "message_id": "commentary-1",
         "channel": "commentary", "text": "working"},
        {"type": "tool_use", "message_id": "tool-message",
         "tool_use_id": "tool-1", "tool": "exec_command", "input": {}},
        {"type": "tool_result", "tool_use_id": "tool-1", "content": "x" * 1000,
         "is_error": False},
        {"type": "assistant_msg_start", "message_id": "final-1",
         "channel": "final"},
        {"type": "delta", "message_id": "final-1", "channel": "final",
         "text": "done"},
        {"type": "assistant_msg_end", "message_id": "final-1",
         "channel": "final"},
        {"type": "turn_end", "turn_id": "turn-1", "ts": 12.0,
         "result": {"subtype": "success", "duration_ms": 2000,
                    "is_error": False}},
    ]

    turns = materialize_history_turns(events)

    assert turns == ({
        "id": "message-1",
        "prompt": "inspect",
        "blocks": [{
            "kind": "text", "message_id": "final-1", "text": "done",
            "done": True, "channel": "final",
        }],
        "done": True,
        "processDetailState": "present",
        "detailReasons": ["process"],
        "detailEventCount": 2,
        "detailLoaded": False,
        "forkPointId": "turn-1",
        "ts": 10_000,
        "doneTs": 12_000,
        "durationMs": 2000,
    },)


def test_public_reasoning_only_turn_has_lazy_process_without_private_fields():
    events = [
        {"type": "user_msg", "msg_id": "user", "prompt": "inspect", "ts": 10.0},
        {"type": "process", "item_id": "thought", "kind": "reasoning", "phase": "start",
         "summary": "  ", "detail": "PRIVATE", "status": "running", "ts": 11.0},
        {"type": "process", "item_id": "thought", "kind": "reasoning", "phase": "update",
         "append_to": "summary", "delta": "Public text", "status": "running", "ts": 12.0},
        {"type": "process", "item_id": "thought", "kind": "reasoning", "phase": "end",
         "summary": "Public text", "output": "PRIVATE", "status": "succeeded", "ts": 14.0},
    ]
    assert materialize_history_turns(events[:2])[0]["processDetailState"] == "none"
    live, = materialize_history_turns(events[:3], include_live_detail=True)
    assert live["processDetailState"] == "present"
    assert live["blocks"][0]["summary"] == "Public text"
    assert "PRIVATE" not in str(live)
    row, = materialize_history_turns(events)
    assert row["processDetailState"] == "present"
    assert row["detailReasons"] == ["process"] and row["detailEventCount"] == 1
    assert row["processStartedTs"] == 12000 and row["processDoneTs"] == 14000
    assert "Public text" not in str(row) and "PRIVATE" not in str(row)


def test_materialized_turn_separates_visible_process_from_private_detail():
    direct = materialize_history_turns([
        {"type": "user_msg", "msg_id": "direct-user", "prompt": "hello",
         "ts": 10.0},
        {"type": "process", "item_id": "reasoning-private",
         "kind": "reasoning", "phase": "end", "status": "succeeded",
         "ts": 11.0},
        {"type": "process", "item_id": "hook-success",
         "kind": "hook", "phase": "end", "status": "succeeded",
         "ts": 12.0},
        {"type": "assistant_msg_start", "message_id": "legacy-unknown",
         "channel": "unknown", "ts": 12.5},
        {"type": "delta", "message_id": "legacy-unknown",
         "channel": "unknown", "text": "compatibility envelope",
         "ts": 12.5},
        {"type": "assistant_msg_start", "message_id": "direct-final",
         "channel": "final", "ts": 13.0},
        {"type": "delta", "message_id": "direct-final",
         "channel": "final", "text": "hi", "ts": 13.0},
        {"type": "turn_end", "turn_id": "direct-turn", "ts": 14.0,
         "result": {"subtype": "success", "duration_ms": 4000,
                    "is_error": False}},
    ])[0]

    assert direct["detailEventCount"] == 3
    assert direct["processDetailState"] == "none"
    assert direct["detailReasons"] == []
    assert "processStartedTs" not in direct
    assert "processDoneTs" not in direct

    processed = materialize_history_turns([
        {"type": "user_msg", "msg_id": "process-user", "prompt": "work",
         "ts": 10.0},
        {"type": "assistant_msg_start", "message_id": "commentary",
         "channel": "commentary", "ts": 20.0},
        {"type": "delta", "message_id": "commentary",
         "channel": "commentary", "text": "checking", "ts": 21.0},
        {"type": "assistant_msg_end", "message_id": "commentary",
         "channel": "commentary", "ts": 22.0},
        {"type": "tool_use", "message_id": "tool-message",
         "tool_use_id": "tool-visible", "tool": "exec_command", "ts": 23.0},
        {"type": "tool_result", "tool_use_id": "tool-visible",
         "content": "ok", "is_error": False, "ts": 24.0},
        {"type": "assistant_msg_start", "message_id": "process-final",
         "channel": "final", "ts": 29.0},
        {"type": "delta", "message_id": "process-final",
         "channel": "final", "text": "done", "ts": 29.0},
        {"type": "turn_end", "turn_id": "process-turn", "ts": 30.0,
         "result": {"subtype": "success", "duration_ms": 20_000,
                    "is_error": False}},
    ])[0]

    assert processed["processDetailState"] == "present"
    assert processed["detailReasons"] == ["process"]
    assert processed["processStartedTs"] == 20_000
    assert processed["processDoneTs"] == 24_000

    commentary_only = materialize_history_turns([
        {"type": "user_msg", "msg_id": "commentary-user",
         "prompt": "explain", "ts": 10.0},
        {"type": "assistant_msg_start", "message_id": "commentary-only",
         "channel": "commentary", "ts": 20.0},
        {"type": "delta", "message_id": "commentary-only",
         "channel": "commentary", "text": "checking", "ts": 21.0},
        {"type": "assistant_msg_end", "message_id": "commentary-only",
         "channel": "commentary", "ts": 22.0},
        {"type": "assistant_msg_start", "message_id": "commentary-final",
         "channel": "final", "ts": 29.0},
        {"type": "delta", "message_id": "commentary-final",
         "channel": "final", "text": "done", "ts": 29.0},
        {"type": "turn_end", "turn_id": "commentary-turn", "ts": 30.0,
         "result": {"subtype": "success", "duration_ms": 20_000,
                    "is_error": False}},
    ])[0]

    assert commentary_only["processStartedTs"] == 20_000
    assert commentary_only["processDoneTs"] == 22_000

    failed_hook = materialize_history_turns([
        {"type": "user_msg", "msg_id": "hook-user", "prompt": "work",
         "ts": 10.0},
        {"type": "process", "item_id": "hook-actionable",
         "kind": "hook", "phase": "start", "status": "running",
         "ts": 11.0},
        {"type": "process", "item_id": "hook-actionable",
         "kind": "hook", "phase": "end", "status": "failed",
         "ts": 15.0},
        {"type": "turn_end", "turn_id": "hook-turn", "ts": 16.0,
         "result": {"subtype": "error", "duration_ms": 6000,
                    "is_error": True}},
    ])[0]

    assert failed_hook["processDetailState"] == "present"
    assert failed_hook["processStartedTs"] == 15_000
    assert failed_hook["processDoneTs"] == 15_000

    missing_tool_terminal_stamp = materialize_history_turns([
        {"type": "user_msg", "msg_id": "tool-user", "prompt": "work",
         "ts": 10.0},
        {"type": "tool_use", "message_id": "tool-envelope",
         "tool_use_id": "tool-no-terminal-ts", "tool": "exec_command",
         "input": {}, "ts": 20.0},
        {"type": "tool_result", "tool_use_id": "tool-no-terminal-ts",
         "content": "ok", "is_error": False},
        {"type": "turn_end", "turn_id": "tool-turn", "ts": 30.0,
         "result": {"subtype": "success", "duration_ms": 20_000,
                    "is_error": False}},
    ])[0]

    assert missing_tool_terminal_stamp["processStartedTs"] == 20_000
    assert missing_tool_terminal_stamp["processDoneTs"] == 30_000


def test_materialized_live_projection_keeps_commentary_tools_and_compaction():
    events = [
        {"type": "user_msg", "msg_id": "first-prompt", "prompt": "first"},
        {"type": "assistant_msg_start", "message_id": "commentary-1",
         "channel": "commentary"},
        {"type": "delta", "message_id": "commentary-1",
         "channel": "commentary", "text": "first progress"},
        {"type": "assistant_msg_end", "message_id": "commentary-1",
         "channel": "commentary"},
        {"type": "tool_use", "message_id": "tool-message-1",
         "tool_use_id": "tool-1", "tool": "exec_command",
         "category": "command", "title": "运行命令",
         "input": {"command": "secret large input"}},
        {"type": "tool_result", "tool_use_id": "tool-1",
         "content": "large output must stay deferred", "is_error": False,
         "status": "succeeded", "summary": "命令完成"},
        {"type": "turn_end",
         "result": {"subtype": "steered", "duration_ms": 0,
                    "is_error": False}},
        {"type": "user_msg", "msg_id": "second-prompt", "prompt": "second"},
        {"type": "assistant_msg_start", "message_id": "commentary-2",
         "channel": "commentary"},
        {"type": "delta", "message_id": "commentary-2",
         "channel": "commentary", "text": "second progress"},
        {"type": "assistant_msg_end", "message_id": "commentary-2",
         "channel": "commentary"},
        {"type": "process", "item_id": "compact-1", "kind": "compaction",
         "phase": "end", "status": "succeeded", "title": "压缩上下文"},
    ]

    turns = materialize_history_turns(events, include_live_detail=True)

    assert [(turn["prompt"], turn["done"]) for turn in turns] == [
        ("first", True), ("second", False),
    ]
    assert turns[0]["blocks"] == [
        {
            "kind": "text", "message_id": "commentary-1",
            "text": "first progress", "done": True,
            "channel": "commentary",
        },
        {
            "kind": "tool", "message_id": "tool-message-1",
            "tool_use_id": "tool-1", "tool": "exec_command",
            "input": {}, "category": "command", "title": "运行命令",
            "parent_id": None, "server": None, "done": True,
            "result": {
                "content": "", "is_error": False,
                "status": "succeeded", "summary": "命令完成",
            },
        },
    ]
    assert turns[1]["blocks"] == [
        {
            "kind": "text", "message_id": "commentary-2",
            "text": "second progress", "done": True,
            "channel": "commentary",
        },
        {
            "kind": "process", "item_id": "compact-1",
            "processKind": "compaction", "phase": "end",
            "status": "succeeded", "turn_id": None,
            "parent_id": None, "title": "压缩上下文",
            "done": True,
        },
    ]
    encoded = str(turns)
    assert "secret large input" not in encoded
    assert "large output must stay deferred" not in encoded


def test_materialized_live_projection_bounds_long_tool_tail_but_keeps_status():
    events = [
        {"type": "user_msg", "msg_id": "prompt", "prompt": "work"},
        {"type": "assistant_msg_start", "message_id": "commentary-first",
         "channel": "commentary"},
        {"type": "delta", "message_id": "commentary-first",
         "channel": "commentary", "text": "starting"},
        {"type": "assistant_msg_end", "message_id": "commentary-first",
         "channel": "commentary"},
    ]
    for index in range(40):
        events.extend([
            {"type": "tool_use", "message_id": f"tool-message-{index}",
             "tool_use_id": f"tool-{index}", "tool": "exec_command",
             "input": {"command": "x" * 1000}},
            {"type": "tool_result", "tool_use_id": f"tool-{index}",
             "content": "y" * 1000, "is_error": False,
             "status": "succeeded"},
        ])
    events.extend([
        {"type": "process", "item_id": "compact-late",
         "kind": "compaction", "phase": "end", "status": "succeeded",
         "title": "压缩上下文"},
        {"type": "assistant_msg_start", "message_id": "commentary-latest",
         "channel": "commentary"},
        {"type": "delta", "message_id": "commentary-latest",
         "channel": "commentary", "text": "continuing after compact"},
        {"type": "assistant_msg_end", "message_id": "commentary-latest",
         "channel": "commentary"},
    ])

    turn = materialize_history_turns(
        events, include_live_detail=True)[0]

    assert len(turn["blocks"]) <= 24
    assert any(block.get("text") == "starting" for block in turn["blocks"])
    assert any(
        block.get("text") == "continuing after compact"
        for block in turn["blocks"]
    )
    assert any(
        block.get("processKind") == "compaction"
        for block in turn["blocks"]
    )


def test_materialized_assistant_only_turn_rejects_replay_time_after_terminal():
    turns = materialize_history_turns([
        # Codex history reconstructs process/text envelopes while parsing. Those
        # synthetic events can carry the parse time rather than the rollout
        # time, but they must never move an already-completed continuation past
        # later user turns.
        {"type": "process", "item_id": "turn-1", "ts": 100.0},
        {"type": "assistant_msg_start", "message_id": "final-1",
         "channel": "final", "ts": 100.0},
        {"type": "delta", "message_id": "final-1", "channel": "final",
         "text": "done", "ts": 100.0},
        {"type": "turn_end", "turn_id": "turn-1", "ts": 50.0,
         "result": {"subtype": "success", "duration_ms": 2000,
                    "is_error": False}},
    ])

    assert turns[0]["prompt"] == ""
    assert turns[0]["ts"] == 48_000
    assert turns[0]["doneTs"] == 50_000


def test_materialized_turn_bounds_initial_final_text_and_advertises_detail():
    huge = "x" * (300 * 1024)
    turns = materialize_history_turns([
        {"type": "user_msg", "msg_id": "message-1", "prompt": "long"},
        {"type": "assistant_msg_start", "message_id": "final-1",
         "channel": "final"},
        {"type": "delta", "message_id": "final-1", "channel": "final",
         "text": huge},
        {"type": "turn_end", "turn_id": "turn-1",
         "result": {"subtype": "success", "duration_ms": 1,
                    "is_error": False}},
    ])

    assert len(turns[0]["blocks"][0]["text"]) <= 256 * 1024
    assert "完整内容请展开" in turns[0]["blocks"][0]["text"]
    assert turns[0]["detailEventCount"] == 1
    assert turns[0]["processDetailState"] == "none"
    assert turns[0]["detailReasons"] == ["answer_truncated"]


@pytest.mark.parametrize("channel,include_live_detail", [
    ("final", False), ("final", True), ("commentary", True),
])
def test_recovered_text_replaces_partial_prefix_before_live_tail(
    channel, include_live_detail,
):
    from cc_remote.protocol import Delta, deserialize, serialize

    recovered = deserialize(serialize(Delta(
        sid="session", message_id="reply", channel=channel,
        text="first recovered", replace=True,
    ))).model_dump(mode="json")
    events = [
        {"type": "user_msg", "msg_id": "prompt", "prompt": "continue"},
        {"type": "assistant_msg_start", "message_id": "reply", "channel": channel},
        {"type": "delta", "message_id": "reply", "channel": channel, "text": "first "},
        recovered,
        recovered,  # A second reconnect must remain idempotent.
        {"type": "delta", "message_id": "reply", "channel": channel, "text": " tail"},
        {"type": "assistant_msg_end", "message_id": "reply", "channel": channel},
        {"type": "turn_end", "result": {
            "subtype": "success", "duration_ms": 1, "is_error": False,
        }},
    ]
    turn = materialize_history_turns(events, include_live_detail=include_live_detail)[0]
    assert [(block["text"], block["done"]) for block in turn["blocks"]] == [
        ("first recovered tail", True),
    ]


@pytest.mark.parametrize("channel", ["unknown", "final"])
@pytest.mark.parametrize("include_live_detail", [False, True])
def test_many_short_answers_cannot_exceed_summary_wire_block_budget(channel, include_live_detail):
    from cc_remote.protocol import History, deserialize, serialize

    events = [{"type": "user_msg", "msg_id": "prompt", "prompt": "many replies"}]
    for index in range(70):
        events.extend([
            {"type": "assistant_msg_start", "message_id": f"reply-{index}", "channel": channel},
            {"type": "delta", "message_id": f"reply-{index}", "channel": channel, "text": f"answer {index}"},
            {"type": "assistant_msg_end", "message_id": f"reply-{index}", "channel": channel},
        ])
    turns = materialize_history_turns(events, include_live_detail=include_live_detail)
    assert len(turns[0]["blocks"]) == 32
    assert turns[0]["blocks"][-1]["text"] == "answer 69"
    assert "answer_truncated" in turns[0]["detailReasons"]
    assert turns[0]["detailEventCount"] >= 1
    summary = History(session_id="session", revision="revision", detail="summary", turns=turns)
    assert deserialize(serialize(summary)) == summary
    # Materialization is a projection: the full source detail remains intact.
    assert sum(event["type"] == "delta" for event in events) == 70


def test_materialized_turn_defers_images_and_bounds_large_prompt():
    turns = materialize_history_turns([
        {"type": "user_msg", "msg_id": "message-1",
         "prompt": "p" * (160 * 1024),
         "images": [{"media_type": "image/png", "data": "x" * 500_000}]},
        {"type": "turn_end", "turn_id": "turn-1",
         "result": {"subtype": "success", "duration_ms": 1,
                    "is_error": False}},
    ])

    assert len(turns[0]["prompt"]) <= 128 * 1024
    assert "完整问题请展开" in turns[0]["prompt"]
    assert "images" not in turns[0]
    assert turns[0]["detailEventCount"] == 2
    assert turns[0]["processDetailState"] == "none"
    assert turns[0]["detailReasons"] == [
        "prompt_truncated", "image_deferred"]


@pytest.mark.parametrize("version", [58, 59, 60, 61])
def test_compact_branch_migration_rebuilds_claude_and_codex_projections(tmp_path, version):
    source_path = tmp_path / "native.jsonl"
    source_path.write_text("{}\n")
    source = HistorySourceFingerprint.capture(source_path)
    store = HistoryIndexStore(tmp_path / "state")
    for engine in ("claude", "codex", "dsh"):
        assert store.put_page(engine, engine, source, before=None, limit=4, page=_page(engine))
        store.put_image_asset(
            engine, engine, source, engine, "image", "thumbnail", "image/png", 1, 1, b"image")
    with sqlite3.connect(store.path) as connection:
        connection.execute(f"PRAGMA user_version={version}")

    migrated = HistoryIndexStore(tmp_path / "state")

    assert migrated.get_page("claude", "claude", source, before=None, limit=4) is None
    assert migrated.get_turn_detail("claude", "claude", source, "claude") is None
    assert migrated.get_page("dsh", "dsh", source, before=None, limit=4) == _page("dsh")
    assert migrated.get_turn_detail("dsh", "dsh", source, "dsh") is not None
    assert migrated.get_page("codex", "codex", source, before=None, limit=4) is None
    assert migrated.get_turn_detail("codex", "codex", source, "codex") is None
    for engine in ("claude", "codex", "dsh"):
        assert migrated.get_image_asset(
            engine, engine, source, engine, "image", "thumbnail") == ("image/png", 1, 1, b"image")
    with sqlite3.connect(migrated.path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION
