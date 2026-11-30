"""Manual /compact owns its native command row; automatic summaries stay hidden."""
import json
import sqlite3

import pytest

from cc_remote.protocol import Delta, ProcessEvent, ToolResult, TurnEnd, UserMsg
from cc_remote.wrapper.history_store import HistoryIndexStore, HistorySourceFingerprint
from tests.test_history_store import _page
from cc_remote.wrapper.stream import (
    transcript_compact_history_page,
    transcript_compact_snapshot,
    translate_history,
)

SID = "11111111-1111-4111-8111-111111111111"


@pytest.mark.parametrize("blocks", [False, True])
def test_internal_recovery_stays_in_human_turn_across_compact_pages(tmp_path, blocks):
    recovery = (
        "Your response above was cut off mid-stream. Resume directly from where "
        "it stops — no apology, no recap. If none of it survived, answer the "
        "request from the start."
    )

    def row(uid, role, content, parent, second, **extra):
        return {"uuid": uid, "type": role, "parentUuid": parent,
                "timestamp": f"2026-09-16T11:20:{second:02d}Z",
                "message": {"role": role, "content": content}, **extra}

    records = [
        row("older", "user", "Earlier question", None, 0),
        row("old-answer", "assistant", [{"type": "text", "text": "Earlier answer"}],
            "older", 1),
        {"uuid": "boundary", "type": "system", "subtype": "compact_boundary",
         "parentUuid": None, "logicalParentUuid": "old-answer",
         "timestamp": "2026-09-16T11:20:02Z",
         "compactMetadata": {"trigger": "auto", "preTokens": 500_000}},
        row("summary", "user", "This session is being continued from a previous conversation.",
            "boundary", 2, isCompactSummary=True),
        row("human", "user", "Analyze the wake acknowledgement", "summary", 3),
        row("recovery", "user", [{"type": "text", "text": recovery}] if blocks else recovery,
            "human", 4, isMeta=True),
        row("answer", "assistant", [{"type": "text", "text": "The complete analysis"}],
            "recovery", 5),
        # Identical text really sent by a human must remain visible.
        row("literal-human", "user", recovery, "answer", 6),
        row("literal-answer", "assistant", [{"type": "text", "text": "Literal reply"}],
            "literal-human", 7),
    ]
    source = tmp_path / f"{SID}.jsonl"
    source.write_text("".join(json.dumps(r) + "\n" for r in records))
    store = HistoryIndexStore(tmp_path / "index")
    for iteration in range(3):  # Cold read, cached graph, then a v40 migration.
        messages, timestamps, internal = transcript_compact_snapshot(
            SID, path=str(source), index_store=store)
        events = translate_history(messages, 4096, timestamps, internal)
        assert [e.msg_id for e in events if isinstance(e, UserMsg)] == [
            "older", "human", "literal-human"]
        assert [e.checkpoint_id for e in events if isinstance(e, TurnEnd)] == [
            "older", "human", "literal-human"]
        assert [e.text for e in events if isinstance(e, Delta)].count(
            "The complete analysis") == 1
        page = transcript_compact_history_page(
            SID, path=str(source), index_store=store, before="literal-human", limit=1)
        assert page is not None
        assert page.oldest_cursor == "human"
        projected = translate_history(page.messages, 4096, page.timestamps, page.internal_events)
        assert [e.prompt for e in projected if isinstance(e, UserMsg)] == [
            "Analyze the wake acknowledgement"]
        assert any(isinstance(e, Delta) and e.text == "The complete analysis" for e in projected)
        if iteration == 1:
            fingerprint = HistorySourceFingerprint.capture(source)
            for engine in ("claude", "codex"):
                store.put_page(SID, engine, fingerprint, before=None, limit=4, page=_page(engine))
                store.put_image_asset(SID, engine, fingerprint, engine, "image",
                                      "thumbnail", "image/png", 1, 1, b"image")
            with sqlite3.connect(store.path) as db:
                db.execute("UPDATE claude_compact_records SET visible_user=1 WHERE uuid='recovery'")
                db.execute("PRAGMA user_version=40")
            store = HistoryIndexStore(tmp_path / "index")
            assert store.get_page(SID, "claude", fingerprint, before=None, limit=4) is None
            # v42 also rebuilds bounded Codex summaries while retaining assets.
            assert store.get_page(SID, "codex", fingerprint, before=None, limit=4) is None
            with sqlite3.connect(store.path) as db:
                assert db.execute("SELECT count(*) FROM claude_compact_records").fetchone()[0] == 0
                assert db.execute("SELECT count(*) FROM history_image_assets").fetchone()[0] == 2


@pytest.mark.parametrize("blocks", [False, True])
@pytest.mark.parametrize("split", [False, True])
def test_manual_compact_replay_preserves_answer_and_pagination(tmp_path, blocks, split):
    def row(uid, role, content, timestamp, parent=None, **extra):
        return {"uuid": uid, "type": role, "parentUuid": parent,
                "timestamp": timestamp, "message": {"role": role, "content": content},
                **extra}

    caveat = "<local-command-caveat>Internal command disclaimer</local-command-caveat>"
    if blocks:
        caveat = [{"type": "text", "text": caveat}]
    records = [
        row("human", "user", "inspect the code", "2026-09-15T02:38:00Z"),
        row("answer", "assistant", [{"type": "text", "text": "Inspection complete."}],
            "2026-09-15T02:38:05Z", "human"),
        {"uuid": "boundary", "type": "system", "subtype": "compact_boundary",
         "parentUuid": None, "logicalParentUuid": "answer",
         "timestamp": "2026-09-15T02:46:05Z",
         "compactMetadata": {"trigger": "manual", "preTokens": 600_000}},
        row("summary", "user", "This session is being continued from a previous conversation.",
            "2026-09-15T02:46:05Z", "boundary", isCompactSummary=True),
        row("caveat", "user", caveat, "2026-09-15T02:43:34Z", "answer" if split else "summary", isMeta=True),
        row("command", "user", "<command-name>/compact</command-name>",
            "2026-09-15T02:43:34Z", "caveat", promptId="compact-prompt"),
        row("stdout", "user", "<local-command-stdout>Compacted</local-command-stdout>",
            "2026-09-15T02:46:07Z", "command", promptId="compact-prompt"),
    ]
    source = tmp_path / f"{SID}.jsonl"
    source.write_text("".join(json.dumps(r) + "\n" for r in records))
    store = HistoryIndexStore(tmp_path / "index")
    for iteration in range(3):  # Initial graph, unchanged cache, and v38 upgrade.
        messages, timestamps, internal = transcript_compact_snapshot(
            SID, path=str(source), index_store=store)
        events = translate_history(messages, 4096, timestamps, internal)
        assert [e.prompt for e in events if isinstance(e, UserMsg)] == ["inspect the code", "/compact"]
        ends = [e for e in events if isinstance(e, TurnEnd)]
        assert len(ends) == 2
        assert ends[0].ts == timestamps["answer"]
        assert ends[0].result.duration_ms == 5_000
        assert ends[1].checkpoint_id == "command"
        assert ends[1].ts == timestamps["boundary"]
        assert ends[1].result.duration_ms == 151_000
        assert not ends[1].result.is_error
        compact = [e for e in events if isinstance(e, ProcessEvent) and e.kind == "compaction"]
        assert len(compact) == 1
        assert compact[0].ts == timestamps["boundary"]
        assert compact[0].turn_id == "command"
        assert any(isinstance(e, Delta) and e.text == "上下文已压缩，可以继续当前会话。" for e in events)
        page = transcript_compact_history_page(SID, path=str(source), index_store=store, limit=1)
        assert page is not None
        assert page.has_more
        assert page.oldest_cursor == "command"
        newest = translate_history(page.messages, 4096, page.timestamps, page.internal_events)
        assert [e.prompt for e in newest if isinstance(e, UserMsg)] == ["/compact"]
        assert any(isinstance(e, ProcessEvent) and e.item_id == "boundary" for e in newest)
        older = transcript_compact_history_page(
            SID, path=str(source), index_store=store, before="command", limit=1)
        assert older.oldest_cursor == "human"
        assert not older.has_more
        if iteration == 1:
            fingerprint = HistorySourceFingerprint.capture(source)
            for engine in ("claude", "codex"):
                store.put_page(SID, engine, fingerprint, before=None, limit=4, page=_page(engine))
                store.put_image_asset(SID, engine, fingerprint, engine, "image",
                                      "thumbnail", "image/png", 1, 1, b"image")
            with sqlite3.connect(store.path) as db:
                db.execute("UPDATE claude_compact_records SET visible_user=1 WHERE uuid='caveat'")
                db.execute("PRAGMA user_version=38")
            store = HistoryIndexStore(tmp_path / "index")
            assert store.get_page(SID, "claude", fingerprint, before=None, limit=4) is None
            # v42 also rebuilds bounded Codex summaries while retaining assets.
            assert store.get_page(SID, "codex", fingerprint, before=None, limit=4) is None
            with sqlite3.connect(store.path) as db:
                assert db.execute("SELECT count(*) FROM claude_compact_records").fetchone()[0] == 0
                assert db.execute("SELECT count(*) FROM history_image_assets").fetchone()[0] == 2


@pytest.mark.parametrize(("alternative", "first_output"), [
    ("sibling", "first result"),
    ("duplicate", "canonical first result"),
    ("ambiguous", None),
    ("late", None),
    ("different-batch", None),
    ("different-source", None),
])
def test_compact_history_recovers_parallel_results_only_in_their_batch(
        tmp_path, alternative, first_output):
    records = []

    def row(uid, role, parent, content, **extra):
        records.append({
            "uuid": uid, "type": role, "parentUuid": parent,
            "timestamp": f"2026-09-15T02:38:{len(records):02d}Z",
            "message": {"role": role, "content": content},
            **extra,
        })

    def tool_result(uid, parent, tool_id, content, **extra):
        row(uid, "user", parent, [{"type": "tool_result", "tool_use_id": tool_id, "content": content}],
            **extra)

    records.append({
        "uuid": "auto-boundary", "type": "system", "subtype": "compact_boundary",
        "parentUuid": None, "compactMetadata": {"trigger": "auto"},
        "timestamp": "2026-09-15T02:38:00Z",
    })
    row("prompt", "user", "auto-boundary", "Run two independent checks")
    for tool_id, parent in (("first", "prompt"), ("second", "first-call")):
        row(f"{tool_id}-call", "assistant", parent, [
            {"type": "tool_use", "id": tool_id, "name": "Bash", "input": {}},
        ])
        records[-1]["message"]["id"] = (
            "different" if alternative == "different-batch" and tool_id == "second" else "batch")
    if alternative != "late":
        tool_result("first-branch", "first-call", "first", "first result",
                    sourceToolAssistantUUID="second-call" if alternative == "different-source" else "first-call")
    if alternative == "ambiguous":
        tool_result("second-branch", "first-call", "first", "competing result")
    if alternative == "duplicate":
        tool_result("canonical", "second-call", "first", "canonical first result")
    tool_result("second-result", "canonical" if alternative == "duplicate" else "second-call",
                "second", "second result")
    row("reply", "assistant", "second-result", [{"type": "text", "text": "Checks completed."}])
    if alternative == "late":
        tool_result("first-branch", "first-call", "first", "result from abandoned branch")
    row("followup", "user", "reply", "Next question")

    path = tmp_path / f"{SID}.jsonl"
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    store = HistoryIndexStore(tmp_path / "index")
    page = transcript_compact_history_page(
        SID, path=str(path), before="followup", limit=1, index_store=store)
    assert page is not None
    events = translate_history(page.messages, 4096, page.timestamps, page.internal_events)
    assert [event.msg_id for event in events if isinstance(event, UserMsg)] == ["prompt"]
    results = [event for event in events if isinstance(event, ToolResult)]
    expected = {"second": "second result"}
    if first_output is not None:
        expected["first"] = first_output
    assert len(results) == len(expected)
    assert {event.tool_use_id: event.content for event in results} == expected
    assert [event.text for event in events if isinstance(event, Delta)] == ["Checks completed."]
    terminal, = [event for event in events if isinstance(event, TurnEnd) and event.checkpoint_id == "prompt"]
    assert terminal.ts == page.timestamps["reply"]
    assert not terminal.result.is_error


def test_compact_controls_survive_reload_in_the_same_account(tmp_path):
    import asyncio
    from copy import copy

    from cc_remote.wrapper.claude_controls import ClaudeControlStore
    from tests.test_claude_autocompact import _AutoCompactSdk, _machine_with_sdk

    async def run():
        sdk = _AutoCompactSdk()
        sdk.set_auto_compact("custom", 500_000)
        machine, _, ctx = _machine_with_sdk(sdk)
        machine._claude_controls = ClaudeControlStore(tmp_path)
        machine.sessions.clear()
        ctx.key = f"primary@{ctx.session_id}"
        machine.sessions[ctx.key] = ctx
        sibling = copy(ctx)
        sibling.key = f"stack@{ctx.session_id}"
        sibling.sdk = _AutoCompactSdk()
        sibling.sdk.set_auto_compact("custom", 700_000)
        machine.sessions[sibling.key] = sibling
        await machine._persist_claude_session_controls(ctx)
        await machine._persist_claude_session_controls(sibling)
        machine._claude_controls = ClaudeControlStore(tmp_path)
        saved = await machine._load_claude_session_controls(ctx.key)
        assert saved.auto_compact_threshold_tokens == 500_000
        assert saved.applied_auto_compact_mode == "inherit"
        assert (await machine._load_claude_session_controls(
            sibling.key)).auto_compact_threshold_tokens == 700_000
        assert machine._claude_controls.get(ctx.session_id).auto_compact_mode == "inherit"

    asyncio.run(run())


def test_manual_compact_resyncs_profile_scoped_watch(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from cc_remote.wrapper.sdk import SdkHandle
    from tests.test_claude_autocompact import _machine_with_sdk
    from tests.test_claude_compaction_flow import CompactClient, boundary, result, status

    async def run():
        path = tmp_path / "native.jsonl"
        path.write_text("before")
        handle = SdkHandle(SimpleNamespace(turn_reader_queue_cap=4))
        handle.client = CompactClient([status(), boundary(), result()])
        original = handle.client.query

        async def compact(prompt):
            path.write_text("before plus native compact records")
            await original(prompt)

        handle.client.query = compact
        handle._start_message_pump()
        machine, _, ctx = _machine_with_sdk(handle)
        machine.sessions.clear()
        ctx.key = f"primary@{ctx.session_id}"
        machine.sessions[ctx.key] = ctx
        watch = {"path": str(path), "size": len("before")}
        machine._watch[ctx.key] = watch
        try:
            await machine._compact_managed_claude_context(ctx, reason="test")
            assert watch["size"] == path.stat().st_size
            assert not ctx.claude_write_active
        finally:
            await handle._stop_message_pump()

    asyncio.run(run())
