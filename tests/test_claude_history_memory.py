"""Claude history must never charge replay for a smaller object than it retains."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import gc
import hashlib
import io
import json
import os
import sqlite3
from types import SimpleNamespace
import weakref

import pytest

from cc_remote.protocol import ToolResult, ToolUse, serialize
from cc_remote.wrapper import claude_index, history_store, stream
from cc_remote.wrapper.history_scheduler import HistoryScheduler
from cc_remote.wrapper.history_store import HistoryIndexStore
from cc_remote.wrapper.ringbuffer import RingBuffer
from tests.test_claude_meta_tail import transcript
from tests.test_claude_queued_prompt_history import SID, record, response, write
from tests.test_multisession import _mk_machine


def test_replay_does_not_pin_private_tool_payloads_or_mutate_the_live_event():
    class Evidence(dict):
        pass

    raw = Evidence(content="x" * 1024**2)
    ref = weakref.ref(raw)
    start = ToolUse(message_id="m", tool_use_id="use", tool="Write",
                    input={"preview": "x"}, seq=1)
    end = ToolResult(tool_use_id="use", content="ok", is_error=False, seq=2)
    start._claude_plan_input = raw
    end._claude_task_id = "task"
    start._turn_change_source = end._turn_change_source = raw
    ring = RingBuffer(8, 2048)
    ring.append(start)
    ring.append(end)
    assert start._claude_plan_input is start._turn_change_source is raw
    assert end._turn_change_source is raw and end._claude_task_id == "task"
    replay = ring.replay_from(0, cc_session_id="s", state="idle", rebuild=True)
    assert [serialize(item) for item in replay[1:-1]] == [serialize(start), serialize(end)]
    del start, end, raw
    gc.collect()
    assert ref() is None


def _plan(parent, uid="plan", document="private plan"):
    return record(uid, parent, "assistant", [
        {"type": "tool_use", "id": uid, "name": "ExitPlanMode", "input": {"plan": document}},
    ], 1)


def _receipt(parent, uid="result", call="plan"):
    return record(uid, parent, "user", [{"type": "tool_result", "tool_use_id": call,
                                         "content": "ok"}], 2)


@pytest.mark.parametrize("tail", ["team", "notes", "detached", "through-team"])
def test_order_is_shared_by_navigation_page_and_plan(tmp_path, monkeypatch, tail):
    path = tmp_path / "session.jsonl"
    rows = [record("u1", None, "user", "old", 0), response("a1", "u1", "first", 1),
            response("branch", "a1", "abandoned", 1),
            record("u2", "a1", "user", "new", 2), _plan("u2"), _receipt("plan"),
            response("a2", "result", "answer", 3, "end_turn")]
    if tail == "team":
        rows += [dict(_plan("branch", "other"), teamName="hidden")]
    elif tail == "notes":
        rows += [record("n1", "a2", "user", "note", 4, isMeta=True),
                 record("n2", "n1", "user", "more", 5, isMeta=True)]
    elif tail == "through-team":
        rows += [dict(type="system", subtype="compact_boundary", uuid="edge",
                      logicalParentUuid="a2", teamName="hidden", parentUuid=None),
                 response("follow", "edge", "done", 6, "end_turn")]
    else:
        rows += [dict(type="progress", uuid="detached", parentUuid="branch")]
    write(path, rows)
    store = HistoryIndexStore(tmp_path / "index")
    monkeypatch.setattr(store, "get_claude_compact_index", lambda *_a, **_k: pytest.fail("full graph"))
    args = dict(path=str(path), index_store=store, snapshot_size=path.stat().st_size, max_record_bytes=1 << 20)
    head = stream.transcript_compact_history_page(SID, limit=1, include_uncompacted=True, **args)
    assert head.has_more and head.oldest_cursor == "u2"
    assert {"a2", "plan", "result"} <= {m.uuid for m in head.messages}
    older = stream.transcript_compact_history_page(SID, limit=1, before=head.oldest_cursor,
                                                   include_uncompacted=True, **args)
    assert [m.uuid for m in older.messages] == ["u1", "a1"]
    assert not older.has_more
    assert stream.transcript_next_turn_cursor(turn_id="u1", **args) == "u2"
    assert [m.uuid for m in stream.transcript_plan_messages(SID, **args)] == ["plan", "result"]


@pytest.mark.parametrize("case", ["complete", "partial", "duplicate", "foreign", "team"])
def test_split_tool_blocks_and_multiple_receipts_are_atomic(tmp_path, case):
    rows = transcript()
    call = rows[2]
    call["message"]["content"].append({"type": "tool_use", "id": "c", "name": "ExitPlanMode",
                                       "input": {"plan": "proven"}})
    note = response("note", "call-b", "after the calls", 3)
    note["message"]["id"] = call["message"]["id"]
    result = _receipt("call-b", "result-c", "c")
    if case == "partial":
        rows.pop(3)
    elif case == "duplicate":
        rows.insert(3, dict(result, uuid="duplicate"))
    elif case == "foreign":
        result["sourceToolAssistantUUID"] = "call-a"
    elif case == "team":
        call["teamName"] = "worker"
    rows[3:3] = [note, result]
    path = tmp_path / "session.jsonl"
    write(path, rows)
    args = dict(index_store=HistoryIndexStore(tmp_path / "state"), path=str(path))
    page = stream.transcript_compact_history_page(SID, include_uncompacted=True, **args)
    batch = {"call-b", "result-b", "result-c", "note", "duplicate"}
    assert [m.uuid for m in page.messages] == [
        r["uuid"] for r in rows if case == "complete" or r["uuid"] not in batch]
    assert [m.uuid for m in stream.transcript_plan_messages(SID, **args)] == (
        ["call-b", "result-c"] if case == "complete" else [])


def test_head_then_restart_and_unanswered_plan_never_replays_large_bodies(tmp_path, monkeypatch):
    path = tmp_path / "session.jsonl"
    rows = [record("u1", None, "user", "start", 0), _plan("u1")]
    for i in range(8):
        rows.append(record(f"large-{i}", rows[-1]["uuid"], "user", [{
            "type": "image", "source": {"type": "base64", "data": "X" * 300_000},
        }], i+2))
    rows.append(record("latest", "large-7", "user", "new", 11))
    write(path, rows)
    state = tmp_path / "state"
    head = stream.transcript_compact_history_page(
        SID, path=str(path), index_store=HistoryIndexStore(state), limit=1, include_uncompacted=True)
    assert head.oldest_cursor == "latest"
    store = HistoryIndexStore(state)
    assert b"private plan" not in store.path.read_bytes()
    scanned, restored = [], []
    scan, restore = history_store.index_line, stream._read_plan_record

    def scan_spy(source, size, *args):
        scanned.append(source.tell())
        return scan(source, size, *args)

    def restore_spy(source, metadata):
        restored.append(metadata["record_bytes"])
        return restore(source, metadata)

    monkeypatch.setattr(history_store, "index_line", scan_spy)
    monkeypatch.setattr(stream, "_read_plan_record", restore_spy)
    for _ in range(2):
        selected = stream.transcript_plan_messages(SID, path=str(path), index_store=store)
        assert [m.uuid for m in selected] == ["plan"]
    assert not scanned
    old = path.stat().st_size
    with path.open("a") as out:
        out.write(json.dumps(_receipt("latest")) + "\n")
    selected = stream.transcript_plan_messages(SID, path=str(path), index_store=store)
    assert [m.uuid for m in selected] == ["plan", "result"]
    assert scanned == [old] and len(restored) == 4 and max(restored) < 1024


@pytest.mark.parametrize("append", [True, False])
def test_rewrite_outside_both_samples_invalidates_the_plan(tmp_path, append):
    path = tmp_path / "session.jsonl"
    store = HistoryIndexStore(tmp_path / "index")
    rows = [record("p", None, "user", "p" * 80000, 0), _plan("p"), _receipt("plan"),
            record("end", "result", "user", "q" * 80000, 5)]
    write(path, rows)
    before = path.stat()
    args = dict(path=str(path), index_store=store)
    assert "private plan" in repr(stream.transcript_plan_messages(SID, **args))
    rows[1] = _plan("p", document="another plan")
    if append:
        rows.append(response("last", "end", "done", 6, "end_turn"))
    write(path, rows)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert "another plan" in repr(stream.transcript_plan_messages(SID, **args))


def test_reused_uuid_reselects_the_current_branch(tmp_path):
    path = tmp_path / "session.jsonl"
    rows = [record("u", None, "user", "start", 0), _plan("u"), _receipt("plan"),
            response("end", "u", "on a different branch", 5)]
    write(path, rows)
    args = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "index"))
    size = path.stat().st_size
    assert stream.transcript_plan_messages(SID, **args) == []
    with path.open("a") as out:
        out.write(json.dumps(dict(rows[-1], parentUuid="result")) + "\n")
    assert [m.uuid for m in stream.transcript_plan_messages(SID, **args)] == ["plan", "result"]
    assert stream.transcript_plan_messages(SID, snapshot_size=size, **args) == []


def test_bounded_line_reader_preserves_routing_across_chunk_edges(monkeypatch):
    monkeypatch.setattr(claude_index, "_CHUNK", 128)
    for width in range(128):
        raw = (json.dumps({"data": "a" * (512 + width) + '标签"\\' * 96,
                           "uuid": "row", "parentUuid": "parent"}, ensure_ascii=False)
               + "\n").encode()
        source = io.BytesIO(raw + b"another record\n")
        digest = hashlib.sha256()
        projected = claude_index.index_line(source, len(raw) + 100, digest)
        assert source.tell() == len(raw) and digest.digest() == hashlib.sha256(raw).digest()
        assert len(projected) < len(raw)
        assert json.loads(projected)["parentUuid"] == "parent"


def test_concurrent_head_and_plan_share_a_single_scan(tmp_path, monkeypatch):
    path = tmp_path / "session.jsonl"
    rows = [record("u", None, "user", "start", 0), _plan("u"), _receipt("plan")]
    write(path, rows)
    args = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "index"))
    calls = []
    original = history_store.row_facts

    def facts(row):
        calls.append(row["uuid"])
        return original(row)

    monkeypatch.setattr(history_store, "row_facts", facts)
    with ThreadPoolExecutor(2) as pool:
        head = pool.submit(stream.transcript_compact_history_page, SID, include_uncompacted=True, **args)
        plan = pool.submit(stream.transcript_plan_messages, SID, **args)
        assert head.result().oldest_cursor == "u"
        assert [m.uuid for m in plan.result()] == ["plan", "result"]
    assert calls == ["u", "plan", "result"]


@pytest.mark.asyncio
async def test_failed_window_is_not_an_authoritative_empty_page(tmp_path, monkeypatch):
    machine, _ = _mk_machine()
    path = tmp_path / "session.jsonl"
    write(path, [record("a", "b", "user", "hello", 0), response("b", "a", "cycle", 1)])
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_k: str(path))
    monkeypatch.setattr(machine, "HISTORY_DIRECT_READ_BYTES", 1)
    monkeypatch.setattr(machine, "_claude_catalog_messages", lambda *_a, **_k: pytest.fail("full read"))
    history = await machine._build_history(SID, limit=4, detail="summary")
    assert not history.authoritative and history.error and not history.turns
    assert history.error == history.events[0]["message"]
    stale = await machine._build_history(SID, limit=4, detail="summary", before="missing")
    assert not stale.authoritative and "游标" in stale.error
    assert stale.error == stale.events[0]["message"]
    monkeypatch.setattr(machine.cfg, "history_source_max_bytes", 1)
    capped = await machine._build_history(SID, limit=4, detail="summary")
    assert not capped.authoritative and "HISTORY_SOURCE_MAX_BYTES" in capped.error
    assert capped.error == capped.events[0]["message"]
    with pytest.raises(ValueError):
        await machine._recover_claude_plan(SID, refresh=True)
    assert not machine._claude_plans.known(SID)


def test_delayed_retry_remains_in_its_turn_when_next_prompt_is_on_another_page(tmp_path):
    from tests.test_history import _delayed_retry_transcript_rows

    rows = _delayed_retry_transcript_rows()
    path = tmp_path / "session.jsonl"
    write(path, rows)
    args = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "state"),
                limit=1, include_uncompacted=True)
    head = stream.transcript_compact_history_page(SID, **args)
    earlier = stream.transcript_compact_history_page(SID, before=head.oldest_cursor, **args)
    assert [m.uuid for m in earlier.messages] == [r["uuid"] for r in rows[:4]]
    assert not {m.uuid for m in head.messages} & {m.uuid for m in earlier.messages}


@pytest.mark.asyncio
async def test_single_turn_with_many_images_keeps_verified_refs_and_fetchable_bodies(tmp_path, monkeypatch):
    import base64
    from PIL import Image

    out = io.BytesIO()
    Image.frombytes("RGB", (64, 64), os.urandom(3 * 64 * 64)).save(out, "PNG")
    encoded = base64.b64encode(out.getvalue()).decode()
    path = tmp_path / "session.jsonl"
    rows = [record("u", None, "user", "inspect images", 0)]
    for i in range(6):
        rows.append(record(f"read-{i}", rows[-1]["uuid"], "assistant", [{
            "type": "tool_use", "name": "Read", "id": f"call-{i}",
            "input": {"file_path": f"/tmp/photo-{i}.png"},
        }], 2*i + 1))
        rows.append(record(f"result-{i}", rows[-1]["uuid"], "user", [{
            "type": "tool_result", "tool_use_id": f"call-{i}",
            "content": [{"type": "image", "source": {
                "media_type": "image/png", "type": "base64", "data": encoded,
            }}],
        }], 2*i + 2))
    rows.append(response("final", rows[-1]["uuid"], "done", 14, "end_turn"))
    write(path, rows)
    args = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "state"),
                limit=1, include_uncompacted=True, max_payload_bytes=48 * 1024)
    assert stream.transcript_compact_history_page(SID, **args) is None
    page = stream.transcript_compact_history_page(SID, **args, lazy_images=True)
    assert [m.uuid for m in page.messages] == [row["uuid"] for row in rows]
    assert encoded not in repr(page.messages)
    events = stream.translate_history(page.messages, 65536, timestamps=page.timestamps)
    refs = [e.input["history_image"] for e in events
            if getattr(e, "tool", None) == "view_image" and e.phase == "end"]
    assert [r["image_id"] for r in refs] == [stream.claude_history_image_id(f"call-{i}") for i in range(6)]
    assert all(r["byte_size"] == len(out.getvalue()) for r in refs)
    assert stream.read_claude_history_image_asset(str(path), refs[-1]["image_id"]).data == encoded
    machine, _ = _mk_machine()
    machine.cfg.history_source_max_bytes = args["max_payload_bytes"]
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_k: str(path))
    machine._watch[SID] = dict(path=str(path), engine="claude", external=False, size=path.stat().st_size)
    head = await machine._build_history(SID, limit=1, detail="summary")
    assert head.authoritative and len(head.turns) == 1 and not head.error
    assert encoded not in head.model_dump_json()
    image = await machine._handle_get_history_image(SimpleNamespace(
        session_id=SID, turn_id=head.turns[0].id, revision=head.revision,
        image_id=refs[-1]["image_id"], variant="full", request_id="verify", client_id="client"))
    assert image.error is None and base64.b64decode(image.data) == out.getvalue()

    rows[1]["message"]["content"][0]["name"] = "Bash"
    write(path, rows)
    assert stream.transcript_compact_history_page(SID, **args, lazy_images=True) is None



@pytest.mark.asyncio
async def test_refresh_reuses_its_permit_on_a_revision_race(monkeypatch):
    machine, _ = _mk_machine()
    machine._history_scheduler = HistoryScheduler(capacity=1)
    first = machine._history_revision(SID)
    original = machine._history_revision
    calls = 0

    def revision(sid):
        nonlocal calls
        calls += 1
        return first if calls == 1 else original(sid)

    machine._bump_history_revision(SID)
    monkeypatch.setattr(machine, "_history_revision", revision)
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_k: None)
    monkeypatch.setattr(machine, "_claude_catalog_messages", lambda *_a, **_k: [])
    history = await asyncio.wait_for(
        machine._build_history(SID, limit=4, detail="summary", allow_stale=True), 2)
    assert history.revision == original(SID) != first
    counts = machine._history_scheduler.snapshot()
    assert counts["active"] == 0 and counts["claude_reads"] == 1


def test_unrelated_team_boundary_cannot_promote_an_internal_note_to_a_snapshot(tmp_path):
    path = tmp_path / "session.jsonl"
    write(path, [
        dict(record("info", None, "user", "note", 0), isMeta=True),
        dict(type="system", subtype="compact_boundary", teamName="worker",
             uuid="boundary", logicalParentUuid="info"),
        dict(response("other", "boundary", "private response", 2), teamName="worker"),
        dict(type="system", subtype="local_command", uuid="setting", parentUuid="info"),
    ])
    args = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "state"))
    assert stream.transcript_compact_snapshot(SID, **args) is None
    assert stream.transcript_compact_history_page(
        SID, include_uncompacted=True, limit=1, **args) is None

@pytest.mark.asyncio
async def test_short_rows_use_the_page_budget_even_below_the_byte_threshold(tmp_path, monkeypatch):
    path = tmp_path / "session.jsonl"
    rows = []
    for i in range(2500):
        rows.append(record(f"u{i}", f"a{i-1}" if i else None, "user", f"ask {i}", 1))
        rows.append(response(f"a{i}", f"u{i}", "done", 2, "end_turn"))
    write(path, rows)
    machine, _ = _mk_machine()
    assert path.stat().st_size < machine.HISTORY_DIRECT_READ_BYTES
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_k: str(path))
    monkeypatch.setattr(machine, "_claude_catalog_messages", lambda *_a, **_k: pytest.fail("full read"))
    monkeypatch.setattr(machine._history_index, "get_claude_compact_index",
                        lambda *_a, **_k: pytest.fail("full graph"))
    page = await machine._build_history(SID, limit=4, detail="summary")
    assert page.authoritative and page.has_more
    assert [t.prompt for t in page.turns] == [f"ask {i}" for i in range(2496, 2500)]

@pytest.mark.parametrize("wrong_source", [False, True])
def test_one_api_message_can_continue_with_more_calls_after_receipts(tmp_path, wrong_source):
    path = tmp_path / "session.jsonl"
    rows = [record("human", None, "user", "start", 0)]
    # A repeated message ID covers more than one parallel call group.
    # Each next group hangs off the last *receipt*, not the last call.
    for first, second in [("a", "b"), ("c", "d"), ("e", "f")]:
        for uid in (first, second):
            block = _plan(rows[-1]["uuid"], uid)
            block["message"]["id"] = "same-api-response"
            rows.append(block)
        for uid in (first, second):
            source = "a" if wrong_source and uid == "c" else uid
            rows.append(dict(_receipt(uid, "reply-" + uid, uid), sourceToolAssistantUUID=source))
    rows.append(response("done", "reply-f", "done", 8, "end_turn"))
    write(path, rows)
    args = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "state"))
    page = stream.transcript_compact_history_page(SID, include_uncompacted=True, limit=1, **args)
    ids = [r["uuid"] for r in rows if not (wrong_source and r["uuid"] == "reply-c")]
    assert [m.uuid for m in page.messages] == ids
    assert [m.uuid for m in stream.transcript_plan_messages(SID, **args)] == ids[1:-1]


@pytest.mark.parametrize("field", ["html", "patch", "command", "other", None])
def test_large_unknown_string_in_old_tool_does_not_block_history_or_plan(tmp_path, field):
    body = "x" * 2_300_000
    args = {field: body} if field else {"nested": [body]}
    call = record("big", "u", "assistant", [
        dict(type="tool_use", id="mcp", name="SomePlugin", input=args),
    ], 1)
    rows = [record("u", None, "user", "first", 0), call, _receipt("big", "r", "mcp"),
            record("v", "r", "user", "second", 3), _plan("v"), _receipt("plan")]
    path = tmp_path / "chat.jsonl"
    write(path, rows)
    opts = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "state"))
    page = stream.transcript_compact_history_page(SID, **opts, include_uncompacted=True, limit=1)
    assert page is not None and page.oldest_cursor == "v" and page.has_more
    plan = stream.transcript_plan_messages(SID, **opts)
    assert [m.uuid for m in plan] == ["plan", "result"]
    previous = stream.transcript_compact_history_page(
        SID, **opts, include_uncompacted=True, limit=1, before="v")
    assert previous.messages[1].message["content"][0]["input"] == args
    assert body[:8192].encode() not in opts["index_store"].path.read_bytes()


def test_plan_payload_is_read_exactly_within_its_own_limit(tmp_path):
    path = tmp_path / "chat.jsonl"
    text = "p" * 2_300_000 + "end"
    opts = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "state"))
    initial = record("u", None, "user", "first", 0)
    write(path, [initial, _plan("u", document=text), _receipt("plan")])
    plan = stream.transcript_plan_messages(SID, **opts)
    assert plan is not None and plan[0].message["content"][0]["input"]["plan"] == text
    write(path, [initial, _plan("u", document=text * 2), _receipt("plan"),
                 record("v", "result", "user", "latest", 3)])
    assert stream.transcript_plan_messages(SID, **opts) is None
    assert stream.transcript_compact_history_page(
        SID, **opts, include_uncompacted=True, limit=1).oldest_cursor == "v"


@pytest.mark.parametrize("other", [None, "tool_result", "custom_tool_result"])
def test_projected_task_does_not_claim_ambiguous_native_result(tmp_path, other):
    path = tmp_path / "chat.jsonl"
    create = record("call", "u", "assistant", [
        dict(type="tool_use", id="c", name="TaskCreate", input={"subject":"check"}),
        dict(type="tool_use", id="other", name="Read", input={}),
    ], 1)
    receipt = _receipt("call", call="c")
    receipt["toolUseResult"] = {"task": {"id": "17"}}
    if other:
        receipt["message"]["content"].append(dict(type=other, tool_use_id="other", content="ok"))
    write(path, [record("u", None, "user", "start", 0), create, receipt])
    plan = stream.transcript_plan_messages(SID, path=str(path), index_store=HistoryIndexStore(tmp_path))
    events = stream.translate_history(plan, 65536)
    assert [e._claude_task_id for e in events if isinstance(e, ToolResult)] == [
        None if other else "17"]


def _task_notice(result):
    return ("<task-notification>\n<task-id>job-1</task-id>\n<status>completed</status>\n"
            f"<summary>finished</summary>\n<result>{result}</result>\n</task-notification>")


@pytest.mark.parametrize("ascii_only", [False, True])
def test_notification_fingerprint_matches_json_across_chunk_boundaries(monkeypatch, ascii_only):
    monkeypatch.setattr(claude_index, "_CHUNK", 128)
    for padding in range(128):
        text = " " * 320 + _task_notice("x" * (300 + padding) + '中文🌊\n"\\\t' * 8)
        row = {"before": [{"content": _task_notice("y" * 800)}], "content": text,
               "after": {"content": "z" * 800}, "type": "queue-operation", "operation": "enqueue"}
        raw = json.dumps(row, ensure_ascii=ascii_only).replace('"content"', r'"cont\u0065nt"')
        line = (raw + "\n").encode()
        source = io.BytesIO(line + b"{}\n")
        digest = hashlib.sha256()
        queue = claude_index.QueueContent()
        view = claude_index.index_line(source, len(line) + 3, digest, queue)
        assert source.tell() == len(line)
        assert digest.digest() == hashlib.sha256(line).digest()
        projected = json.loads(view)["content"]
        assert projected != text
        assert queue.fingerprint(projected) == (len(text), hashlib.sha256(text.encode()).hexdigest())


@pytest.mark.parametrize("case", ["match", "other_tail", "no_origin", "no_enqueue"])
def test_long_task_notification_needs_exact_queue_evidence(tmp_path, case):
    path = tmp_path / "session.jsonl"
    prefix = "x" * (300 * 1024)
    content = _task_notice(prefix + "A")
    queued = _task_notice(prefix + "B") if case == "other_tail" else content
    rows = [record("human", None, "user", "run task", 0),
            response("ack", "human", "working", 1),
            {"content": queued, "nested": {"content": content}, "type": "queue-operation",
             "operation": "dequeue" if case == "no_enqueue" else "enqueue"},
            record("note", "ack", "user", content, 2),
            response("final", "note", "done", 3, "end_turn")]
    if case != "no_origin":
        rows[3]["origin"] = {"kind": "task-notification"}
    write(path, rows)
    for _ in range(2):
        store = HistoryIndexStore(tmp_path / "index")
        page = stream.transcript_compact_history_page(
            SID, path=str(path), index_store=store, limit=4, include_uncompacted=True)
        events = stream.translate_history(
            page.messages, 65536, internal_user_events=page.internal_events)
        prompts = [e.msg_id for e in events if e.type == "user_msg"]
        if case == "match":
            event = page.internal_events.get("note")
            assert event and event.item_id == "job-1" and event.status == "succeeded"
            assert prompts == ["human"]
        else:
            assert "note" not in page.internal_events
            assert prompts == ["human", "note"]
        if case != "no_enqueue":
            with store._connect() as db:
                evidence = db.execute(
                    "SELECT content_length,content_sha256 FROM claude_compact_queue").fetchone()
                assert tuple(evidence) == (len(queued), hashlib.sha256(queued.encode()).hexdigest())


def test_notification_fingerprint_upgrade_rebuilds_stale_pages_once(tmp_path):
    from tests.test_history_store import _page

    path = tmp_path / "session.jsonl"
    notice = _task_notice("x" * (300 * 1024))
    write(path, [
        record("human", None, "user", "run task", 0),
        dict(type="queue-operation", operation="enqueue", content=notice),
        record("note", "human", "user", notice, 1, origin={"kind": "task-notification"}),
        response("answer", "note", "done", 2, "end_turn"),
    ])
    source = history_store.HistorySourceFingerprint.capture(path)
    args = dict(path=str(path), limit=1, include_uncompacted=True)
    store = HistoryIndexStore(tmp_path)
    assert stream.transcript_compact_history_page(SID, index_store=store, **args)
    for engine in ("claude", "codex", "dsh"):
        assert store.put_page(SID, engine, source, before=None, limit=1, page=_page("note"))
    with store._connect() as db:
        db.execute("PRAGMA user_version=70")
        db.execute("UPDATE claude_compact_queue SET content_length=1,content_sha256='bad'")
    restored = HistoryIndexStore(tmp_path)
    assert restored.get_page(SID, "claude", source, before=None, limit=1) is None
    # v73 also invalidates Codex rollout projections that can lack whole MCP calls.
    assert restored.get_page(SID, "codex", source, before=None, limit=1) is None
    assert restored.get_page(SID, "dsh", source, before=None, limit=1) == _page("note")
    with restored._connect() as db:
        assert not db.execute("SELECT 1 FROM history_turn_details WHERE engine='claude'").fetchone()
    page = stream.transcript_compact_history_page(SID, index_store=restored, **args)
    assert page.internal_events["note"].item_id == "job-1"
    restored.put_page(SID, "claude", source, before=None, limit=1, page=_page("human"))
    reopened = HistoryIndexStore(tmp_path)
    assert reopened.get_page(SID, "claude", source, before=None, limit=1).oldest_id == "human"


@pytest.mark.asyncio
async def test_large_task_result_is_not_a_new_history_turn(tmp_path, monkeypatch):
    from cc_remote.wrapper import machine as machine_module

    machine, _ = _mk_machine()
    path = tmp_path / f"{SID}.jsonl"
    notice = _task_notice('检查 "ok" 😀\n' * 32000)
    write(path, [
        record("old", None, "user", "older", 0),
        response("pad", "old", "x" * machine.HISTORY_DIRECT_READ_BYTES, 1, "end_turn"),
        record("human", "pad", "user", "run task", 2),
        response("ack", "human", "working", 3),
        dict(type="queue-operation", operation="enqueue", content=notice),
        record("note", "ack", "user", notice, 4, origin={"kind": "task-notification"}),
        response("answer", "note", "done", 5, "end_turn"),
    ])
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: str(path))
    monkeypatch.setattr(machine_module, "transcript_path", lambda *_a, **_kw: str(path))
    machine._watch[SID] = dict(path=str(path), engine="claude", external=False, size=path.stat().st_size)
    for _ in range(2):
        page = await machine._build_requested_history(
            SID, before=None, limit=1, cwd=None, detail="summary")
        assert page.authoritative and page.has_more and not page.error
        assert [(turn.id, len(turn.prompt)) for turn in page.turns] == [("human", 8)]
        assert page.oldest_id == "human"


def test_stale_branched_snapshot_reuses_existing_index_and_excludes_future_facts(tmp_path, monkeypatch):
    path = tmp_path / "chat.jsonl"
    rows = [record("u", None, "user", "first", 0), _plan("u"), _receipt("plan"),
            dict(response("team", "u", "elsewhere", 4), teamName="other")]
    write(path, rows)
    old_end = path.stat().st_size
    opts = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "state"))

    def read(end):
        return stream.transcript_compact_history_page(
            SID, **opts, snapshot_size=end, include_uncompacted=True, limit=1)

    assert read(old_end).oldest_cursor == "u"
    text = "<task-notification>future</task-notification>"
    with path.open("a") as out:
        out.write(json.dumps(dict(type="queue-operation", operation="enqueue", content=text)) + "\n")
        out.write(json.dumps(record("v", "result", "user", "second", 6)) + "\n")
    assert read(None).oldest_cursor == "v"
    monkeypatch.setattr(history_store, "index_line", lambda *_: pytest.fail("cold rebuild"))
    page = read(old_end)
    assert page.oldest_cursor == "u"
    key = (len(text), hashlib.sha256(text.encode()).hexdigest())

    def contains(end):
        return stream._read_window(str(path), opts["index_store"], end, 1 << 20, lambda w: key in w)

    assert contains(old_end) is False and contains(None) is True


def test_reused_uuid_does_not_shadow_older_snapshot(tmp_path):
    path = tmp_path / "chat.jsonl"
    write(path, [record("u", None, "user", "first", 0), _plan("u")])
    old_end = path.stat().st_size
    opts = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "state"))
    with path.open("a") as out:
        out.write(json.dumps(_plan("u", document="changed")) + "\n")
    assert "changed" in repr(stream.transcript_plan_messages(SID, **opts))
    old = stream.transcript_plan_messages(SID, **opts, snapshot_size=old_end)
    assert "private plan" in repr(old) and "changed" not in repr(old)


def test_simultaneous_old_and_new_snapshots_verify_each_prefix_once(tmp_path, monkeypatch):
    path = tmp_path / "chat.jsonl"
    opts = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "state"))
    write(path, [record("u", None, "user", "first", 0), _plan("u")])
    old_end = path.stat().st_size
    assert stream.transcript_plan_messages(SID, **opts)
    checks = []
    original = history_store.prefix_digest

    def trace(file, size):
        checks.append(size)
        return original(file, size)

    monkeypatch.setattr(history_store, "prefix_digest", trace)
    with path.open("a") as out:
        out.write(json.dumps(_receipt("plan")) + "\n")
    assert len(stream.transcript_plan_messages(SID, **opts, snapshot_size=old_end)) == 1
    with ThreadPoolExecutor(2) as pool:
        old = pool.submit(stream.transcript_plan_messages, SID, **opts, snapshot_size=old_end)
        new = pool.submit(stream.transcript_plan_messages, SID, **opts)
        assert len(old.result()) == 1 and len(new.result()) == 2
    assert checks == [old_end]


def test_verified_prefix_cannot_hide_an_interior_edit_on_the_next_read(tmp_path):
    path = tmp_path / "chat.jsonl"
    opts = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "state"))
    rows = [record("u", None, "user", "a" * 90000, 0), _plan("u"), _receipt("plan"),
            record("v", "result", "user", "b" * 90000, 3)]
    write(path, rows)
    old_end = path.stat().st_size
    assert len(stream.transcript_plan_messages(SID, **opts)) == 2
    with path.open("a") as out:
        out.write(json.dumps(response("last", "v", "end", 4)) + "\n")
    # Leave the cached continuation live between the old and new readers.
    assert len(stream.transcript_plan_messages(SID, **opts, snapshot_size=old_end)) == 2
    stamp = path.stat()
    content = path.read_bytes()
    assert content.count(b"ExitPlanMode") == 1
    path.write_bytes(content.replace(b"ExitPlanMode", b"NoopPlanMode"))
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert path.stat().st_size == stamp.st_size
    assert stream.transcript_plan_messages(SID, **opts) == []


def test_old_cache_gets_covering_indexes_without_losing_image_data(tmp_path):
    path = tmp_path / "chat.jsonl"
    write(path, [record("u", None, "user", "first", 0)])
    store = HistoryIndexStore(tmp_path)
    source = history_store.HistorySourceFingerprint.capture(path)
    store.put_image_asset(SID, "claude", source, "t", "id", "full", "image/png", 1, 1, b"test")
    tables = ("history_pages", "history_turn_details", "history_agent_details",
              "history_image_assets")
    with store._connect() as db:
        for table in tables:
            db.execute(f"DROP INDEX IF EXISTS {table}_usage")
            db.execute(f"CREATE INDEX IF NOT EXISTS {table}_lru ON {table}(accessed_at)")
        db.execute("PRAGMA user_version=69")

    with HistoryIndexStore(tmp_path)._connect() as db:
        assert db.execute("SELECT data FROM history_image_assets").fetchone()[0] == b"test"
        for table in tables:
            indexes = {r[1] for r in db.execute(f"PRAGMA index_list({table})")}
            assert f"{table}_lru" not in indexes
            for query in (f"SELECT COUNT(*), COALESCE(SUM(payload_bytes), 0) FROM {table}",
                          f"SELECT payload_bytes FROM {table} ORDER BY accessed_at LIMIT 1"):
                plan = db.execute("EXPLAIN QUERY PLAN " + query).fetchall()
                assert any(f"COVERING INDEX {table}_usage" in r[3] for r in plan)


def test_image_batch_is_atomic_and_prunes_once(tmp_path, monkeypatch):
    path = tmp_path / "chat.jsonl"
    write(path, [record("u", None, "user", "first", 0)])
    store = HistoryIndexStore(tmp_path)
    source = history_store.HistorySourceFingerprint.capture(path)
    pruned = []
    prune = store._prune_image_assets

    def spy(connection):
        pruned.append(connection.in_transaction)
        prune(connection)

    monkeypatch.setattr(store, "_prune_image_assets", spy)
    images = [("t", str(i), "full", "image/png", 1, 1, bytes([i])) for i in range(4)]
    store.put_image_assets(SID, "claude", source, [])
    store.put_image_assets(SID, "claude", source, images)
    assert pruned == [True]
    with pytest.raises(sqlite3.IntegrityError):
        store.put_image_assets(SID, "claude", source, [
            (*images[0][:-1], b"partial"),
            ("t", None, "full", "image/png", 1, 1, b"invalid"),
        ])
    with store._connect() as db:
        assert [r[0] for r in db.execute(
            "SELECT data FROM history_image_assets ORDER BY image_id"
        )] == [image[-1] for image in images]
    assert pruned == [True]


def test_inline_image_batch_does_not_hide_later_history_or_plan(tmp_path):
    from cc_remote.wrapper.history_metrics import HistoryReadProfile, history_profile

    images = [{"type": "image", "source": {
        "type": "base64", "media_type": "image/png", "data": "X" * 200_000,
    }} for _ in range(20)]
    rows = [record("photos", None, "user", images, 0), _plan("photos"), _receipt("plan"),
            record("latest", "result", "user", "new", 4)]
    path = tmp_path / "multi-image.jsonl"
    write(path, rows)
    args = dict(path=str(path), index_store=HistoryIndexStore(tmp_path / "index"))
    original = path.read_bytes()
    line = original.splitlines(keepends=True)[0]
    digest = hashlib.sha256()
    source = io.BytesIO(original)
    projected = json.loads(claude_index.index_line(source, len(original), digest))
    assert digest.digest() == hashlib.sha256(line).digest()
    assert source.tell() == len(line) and projected["uuid"] == "photos"
    assert len(projected["message"]["content"]) == 20
    profile = HistoryReadProfile()
    token = history_profile.set(profile)
    try:
        head = stream.transcript_compact_history_page(SID, **args, limit=1, include_uncompacted=True)
        assert head.oldest_cursor == "latest"
        assert [m.uuid for m in stream.transcript_plan_messages(SID, **args)] == ["plan", "result"]
        assert profile.claude_index_bytes == len(original)
        assert profile.claude_verified_bytes == 0
        extra = (json.dumps(record("more", "latest", "user", "more", 5)) + "\n").encode()
        with path.open("ab") as file:
            file.write(extra)
        assert stream.transcript_compact_history_page(
            SID, **args, limit=1, include_uncompacted=True).oldest_cursor == "more"
        assert profile.claude_index_bytes == len(original) + len(extra)
        assert profile.claude_verified_bytes == len(original)
        assert path.read_bytes() == original + extra
    finally:
        history_profile.reset(token)
