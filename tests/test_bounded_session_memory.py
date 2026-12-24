"""A working session stays within its memory budget without losing history."""
from __future__ import annotations

from collections import OrderedDict
import os
import json
import sqlite3
import uuid

import pytest

from cc_remote.protocol import Delta, GetTurnNavigation, StateEvent, ToolResult, ToolUse, UserMsg
from cc_remote.wrapper import stream
from cc_remote.wrapper.claude_plans import ClaudePlanStore
from cc_remote.wrapper.history_store import HistoryIndexStore
from cc_remote.wrapper.ringbuffer import RingBuffer

SID = "11111111-2222-4333-8444-555555555555"
RECORD_MAX = 64 * 1024 * 1024


def _delta(seq: int, text: str) -> Delta:
    event = Delta(message_id=f"m{seq // 7}", text=text, channel="final")
    event.seq = seq
    return event


def _wire(frames) -> list[dict]:
    return [json.loads(f.model_dump_json(exclude={"ts"})) for f in frames]


def _rings(tmp_path, **limits):
    limits = {"max_events": 10_000, "max_bytes": 10 ** 7, **limits}
    plain = RingBuffer(**limits)
    spilling = RingBuffer(**limits, max_memory=40_000, spill_dir=str(tmp_path))
    return plain, spilling


def test_spilled_events_replay_like_resident_ones(tmp_path):
    plain, spilling = _rings(tmp_path)
    for seq in range(1, 400):
        if seq in {5, 200, 390}:
            event = UserMsg(msg_id=f"u{seq}", prompt="问题")
        elif seq in {6, 201}:
            event = StateEvent(state="running")
        else:
            event = _delta(seq, "字" * (seq % 90))
        event.seq = seq
        plain.append(event)
        spilling.append(event)
        assert spilling._buf._memory_bytes <= 40_000
    assert spilling._buf._disk_count > 200
    assert len(spilling._buf) == len(plain._buf) == 399
    assert spilling.latest_state() == plain.latest_state() == "running"
    assert spilling.latest_tail_text() == plain.latest_tail_text()
    for cursor in (None, 0, 150, 398, 399, 1000):
        for rebuild in (False, True):
            kwargs = {"cc_session_id": SID, "state": "idle", "rebuild": rebuild}
            assert _wire(spilling.replay_from(cursor, **kwargs)) == _wire(
                plain.replay_from(cursor, **kwargs))
        bounds = {"max_bytes": 4000, "max_events": 50}
        assert _wire(spilling.replay_from_bounded(cursor, **bounds)) == _wire(
            plain.replay_from_bounded(cursor, **bounds))
    for message_id in (None, "u5", "u200", "missing"):
        for boundary in (None, 100):
            kwargs = {"message_id": message_id, "boundary_seq": boundary}
            assert _wire(spilling.current_turn_replay(**kwargs)) == _wire(
                plain.current_turn_replay(**kwargs))


@pytest.mark.parametrize("spill", [False, True])
def test_replay_does_not_retain_native_tool_payloads(tmp_path, spill):
    ring = RingBuffer(10, 10_000, max_memory=2000 if spill else 0, spill_dir=str(tmp_path))
    call = ToolUse(message_id="m", tool_use_id="t", tool="TodoWrite", input={})
    result = ToolResult(tool_use_id="t", content="ok", is_error=False)
    native = {"text": "private-marker" * 10_000}
    call._claude_plan_input = native
    call._turn_change_source = native
    result._turn_change_source = native
    result._claude_task_id = "local"
    events = [call, result, _delta(3, "done")]
    for seq, event in enumerate(events, 1):
        event.seq = seq
        ring.append(event)
    assert ring._buf._disk_count == (2 if spill else 0)
    for segment in ring._buf._segments:
        assert b"private-marker" not in os.pread(segment.file.fileno(), segment.end, 0)
    replay = ring.replay_from(0, cc_session_id=SID, state="idle")[1:-1]
    assert _wire(replay) == _wire(events)
    assert replay[0]._claude_plan_input is None
    assert replay[0]._turn_change_source is replay[1]._turn_change_source is None
    assert replay[1]._claude_task_id is None
    assert call._claude_plan_input is call._turn_change_source is native
    assert result._turn_change_source is native and result._claude_task_id == "local"


def test_ring_limits_also_drop_spilled_events_and_their_files(tmp_path):
    plain, spilling = _rings(tmp_path, max_events=120)
    for seq in range(1, 1000):
        event = _delta(seq, "x" * 300)
        plain.append(event)
        spilling.append(event)
        assert spilling.head_seq == plain.head_seq
        assert spilling._bytes == plain._bytes
    assert [seq for seq, _ in spilling._buf] == [seq for seq, _ in plain._buf]
    assert [seq for seq, _ in reversed(spilling._buf)] == [
        seq for seq, _ in reversed(plain._buf)]
    # Every retained segment still owns a live event; nothing is left on disk.
    assert all(segment.rows for segment in spilling._buf._segments)
    assert list(tmp_path.iterdir()) == []


def test_unwritable_disk_keeps_every_event_in_memory(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("")
    ring = RingBuffer(10_000, 10 ** 7, max_memory=20_000,
                      spill_dir=str(blocker / "spill"))
    for seq in range(1, 60):
        ring.append(_delta(seq, "a" * 100))
    assert [seq for seq, _ in ring._buf] == list(range(1, 60))


def test_skipping_an_oversize_event_does_not_evict_state(tmp_path):
    ring = RingBuffer(2, 2048, max_memory=1800, spill_dir=str(tmp_path))
    state = StateEvent(state="running")
    state.seq = 1
    ring.append(state)
    ring.append(_delta(2, "ok"))
    ring.append(_delta(3, "x" * 4096))
    assert ring.latest_state() == "running"
    assert ring.replay_from(2, cc_session_id=SID, state="idle")[-1].truncated
    ring.append(_delta(4, "next"))
    assert ring.latest_state() is None


def test_zero_write_stops_and_spilling_recovers_with_original_budget(tmp_path, monkeypatch):
    from cc_remote.wrapper import spill_deque

    ring = RingBuffer(1000, 1_000_000, max_memory=4200, spill_dir=str(tmp_path))
    real = os.pwrite
    writes = []

    def temporary_failure(fd, data, offset):
        writes.append(offset)
        if len(writes) == 1:
            return 0
        return real(fd, data, offset)

    monkeypatch.setattr(os, "pwrite", temporary_failure)
    for seq in range(1, 5):
        ring.append(_delta(seq, "small"))
    assert writes == [0] and not ring._buf._disk_count
    assert ring._buf.max_memory == 4200
    monkeypatch.setattr(spill_deque, "monotonic", lambda: float("inf"))
    for seq in range(5, 21):
        ring.append(_delta(seq, "small"))
    assert ring._buf._disk_count > 0 and ring._buf._memory_bytes <= 4200
    assert [seq for seq, _ in ring._buf] == list(range(1, 21))


def test_disk_full_backs_off_on_append_and_resets_after_recovery(tmp_path, monkeypatch):
    from cc_remote.wrapper import spill_deque

    ring = RingBuffer(1000, 1_000_000, max_memory=4200, spill_dir=str(tmp_path))
    real, attempts = os.pwrite, []

    def fail(fd, data, offset):
        attempts.append(now)
        raise OSError("disk full")

    monkeypatch.setattr(spill_deque, "monotonic", lambda: now)
    monkeypatch.setattr(os, "pwrite", fail)
    for now in range(125):
        ring.append(_delta(now + 1, "x" * 1500))
    start = attempts[0]
    assert [t - start for t in attempts] == [0, 1, 3, 7, 15, 31, 63, 123]
    monkeypatch.setattr(os, "pwrite", real)
    now += 60
    ring.append(_delta(126, "recovered"))
    assert ring._buf._retry_delay == 1.0 and ring._buf.max_memory == 4200
    assert [seq for seq, _ in ring._buf] == list(range(1, 127))


class _Transcript:
    def __init__(self, path):
        self.path, self.rows, self.parent = path, [], None

    def add(self, kind, message=None, **fields):
        number = len(self.rows)
        uid = str(uuid.uuid5(uuid.NAMESPACE_URL, str(number)))
        row = {"parentUuid": self.parent, "isSidechain": False, "type": kind,
               "uuid": uid, "sessionId": SID, "cwd": "/tmp",
               "timestamp": f"2026-01-01T00:{number // 60:02d}:{number % 60:02d}.000Z",
               **fields}
        if message is not None:
            row["message"] = message
        self.rows.append(row)
        self.parent = uid
        return uid

    def user(self, text):
        return self.add("user", {"role": "user", "content": text})

    def tool(self, name, values, result="ok", *, error=False, **fields):
        call = f"toolu_{len(self.rows):05d}"
        self.add("assistant", {
            "id": f"msg_{call}", "role": "assistant", "model": "claude-test",
            "content": [{"type": "tool_use", "id": call, "name": name, "input": values}]})
        self.add("user", {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": call, "content": result,
            **({"is_error": True} if error else {})}]}, **fields)

    def say(self, text):
        self.add("assistant", {
            "id": f"msg_{len(self.rows)}", "role": "assistant", "model": "claude-test",
            "stop_reason": "end_turn", "content": [{"type": "text", "text": text}]})

    def compact(self):
        self.add("system", subtype="compact_boundary", logicalParentUuid=self.parent,
                 compactMetadata={"trigger": "auto", "preTokens": 9})
        self.rows[-1]["parentUuid"] = None
        self.add("user", {"role": "user", "content": (
            "This session is being continued from a previous conversation "
            "that ran out of context.")}, isCompactSummary=True)

    def save(self):
        self.path.write_text("".join(
            json.dumps(row, ensure_ascii=False) + "\n" for row in self.rows))
        return str(self.path)


def _image(size=8):
    return [{"type": "image", "source": {
        "type": "base64", "media_type": "image/png", "data": "A" * size}}]


def _planned_session(tmp_path, *, compact):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("plan it")
    chat.tool("EnterPlanMode", {})
    chat.tool("Read", {"file_path": "/a.png"}, _image())
    chat.tool("ExitPlanMode", {"plan": "# first"}, "no", error=True)
    chat.tool("ExitPlanMode", {"plan": "# second"})
    chat.user("go")
    for number in ("1", "2"):
        chat.tool("TaskCreate", {"subject": f"step {number}"},
                  toolUseResult={"task": {"id": number}})
    chat.tool("Bash", {"command": "ls"}, "TodoWrite " * 50)
    chat.tool("TaskUpdate", {"taskId": "1", "status": "completed"})
    chat.say("done")
    if compact:
        chat.compact()
    for number in range(6):
        chat.user(f"next {number}")
        chat.tool("Bash", {"command": "x"}, "out" * 100)
        chat.tool("TaskUpdate", {"taskId": "2", "status": "in_progress"})
        chat.say(f"answer {number}")
    return chat


def _read(path, store):
    return {"path": path, "index_store": store, "max_record_bytes": RECORD_MAX}


def _chain_events(path, store):
    page = stream.transcript_compact_history_page(
        SID, limit=200, include_uncompacted=True, **_read(path, store))
    return page, stream.translate_history(
        page.messages, 65536, timestamps=page.timestamps,
        internal_user_events=page.internal_events)


@pytest.mark.parametrize("compact", [False, True])
def test_plan_reader_recovers_the_same_plan_from_plan_rows_only(tmp_path, compact):
    chat = _planned_session(tmp_path, compact=compact)
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    _, everything = _chain_events(path, store)

    messages = stream.transcript_plan_messages(SID, **_read(path, store))
    names = {block.get("name") for message in messages
             for block in message.message["content"] if block["type"] == "tool_use"}
    assert names == {"EnterPlanMode", "ExitPlanMode", "TaskCreate", "TaskUpdate"}

    full, bounded = (ClaudePlanStore(tmp_path / name) for name in ("full", "bounded"))
    expected = full.recover(SID, everything)
    actual = bounded.recover(SID, stream.translate_history(messages, 65536))
    assert expected is not None and expected.document == "# second"
    assert [step["status"] for step in expected.steps] == ["completed", "inProgress"]
    assert actual == expected
    with full._db() as left, bounded._db() as right:
        assert full._load(left, SID) == bounded._load(right, SID)


def test_plan_refresh_only_reclassifies_appended_calls(tmp_path, monkeypatch):
    chat = _planned_session(tmp_path, compact=True)
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    first = stream.transcript_plan_messages(SID, **_read(path, store))

    chat.tool("Read", {"file_path": "/b.png"}, _image())
    chat.tool("TaskUpdate", {"taskId": "2", "status": "completed"})
    chat.save()
    searched = []
    pattern = stream._PLAN_TOOL_USE

    class Spy:
        def search(self, raw):
            searched.append(raw)
            return pattern.search(raw)

    monkeypatch.setattr(stream, "_PLAN_TOOL_USE", Spy())
    second = stream.transcript_plan_messages(SID, **_read(path, store))
    assert len(searched) == 2  # earlier assistant bytes are verified, not reclassified
    assert len(second) == len(first) + 2


@pytest.mark.asyncio
@pytest.mark.parametrize("replay", ["call", "receipt", "both"])
async def test_plan_refresh_reclassifies_reappended_uuids(tmp_path, monkeypatch, replay):
    from tests.test_multisession import _mk_machine

    machine, _ = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("track progress")
    chat.tool("ExitPlanMode", {"plan": "# checklist"})
    chat.tool("TaskCreate", {"subject": "check"}, toolUseResult={"task": {"id": "1"}})
    path = chat.save()
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)

    async def refresh():
        async with machine._claude_plan_lock:
            await machine._recover_claude_plan(SID, refresh=True)
        return [step["status"] for step in machine._claude_plans.get(SID).steps]

    assert await refresh() == ["pending"]
    # The graph keeps the same UUID order but points to the last copy on disk.
    call, receipt = chat.rows[-2:]
    copies = {"call": [call], "receipt": [receipt], "both": [call, receipt]}
    chat.tool("TaskUpdate", {"taskId": "1", "status": "completed"})
    with chat.path.open("a") as out:
        for row in copies[replay] + chat.rows[-2:]:
            out.write(json.dumps(row) + "\n")

    assert await refresh() == ["completed"]
    assert await refresh() == ["completed"]  # unchanged source stamp
    messages = stream.transcript_plan_messages(SID, **_read(path, machine._history_index))
    assert [m.uuid for m in messages] == [row["uuid"] for row in chat.rows[1:]]


def test_reappended_plan_call_rechecks_existing_receipt(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("start")
    chat.tool("Read", {"file_path": "a"})
    args = _read(chat.save(), HistoryIndexStore(tmp_path / "index"))
    assert stream.transcript_plan_messages(SID, **args) == []

    # The replacement keeps the original call ID. Its receipt is now a plan
    # result even though the receipt itself was never appended again.
    call = chat.rows[-2]
    call["message"]["content"][0].update(name="ExitPlanMode", input={"plan": "# new"})
    chat.say("done")
    with chat.path.open("a") as out:
        for row in (call, chat.rows[-1]):
            out.write(json.dumps(row) + "\n")
    messages = stream.transcript_plan_messages(SID, **args)
    assert [m.type for m in messages] == ["assistant", "user"]
    plan = ClaudePlanStore(tmp_path / "plan").recover(SID, stream.translate_history(messages, 65536))
    assert plan.phase == "approved"


@pytest.mark.parametrize("unrelated", ["image", "tool"])
def test_unanswered_plan_skips_large_unrelated_rows_on_cold_warm_and_append(
        tmp_path, monkeypatch, unrelated):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("start")
    call = 'pending"call'
    chat.add("assistant", {"role": "assistant", "content": [{
        "type": "tool_use", "name": "EnterPlanMode", "id": call, "input": {}}]})
    for _ in range(20):
        if unrelated == "image":
            chat.add("user", {"role": "user", "content": _image(50_000)})
        else:
            chat.tool("Read", {"file_path": "other"}, _image(50_000))
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    # Build the ancestry graph independently. Measure the plan reader, not
    # the one-time JSON decode needed to index the graph.
    assert stream._compact_chain_index(path, index_store=store, include_uncompacted=True)
    loads = json.loads
    decoded = []

    def traced(raw, *args, **kwargs):
        if len(raw) > 50_000:
            decoded.append(len(raw))
        return loads(raw, *args, **kwargs)

    monkeypatch.setattr(json, "loads", traced)
    first = stream.transcript_plan_messages(SID, **_read(path, store))
    assert [m.type for m in first] == ["assistant"]
    assert stream.transcript_plan_messages(SID, **_read(path, store)) == first
    chat.add("user", {"role": "user", "content": [{
        "type": "custom_tool_result", "tool_use_id": call, "content": "ok"}]})
    with chat.path.open("a") as out:
        out.write(json.dumps(chat.rows[-1]) + "\n")
    final = stream.transcript_plan_messages(SID, **_read(path, store))
    assert [m.type for m in final] == ["assistant", "user"]
    assert final[-1].message["content"][0]["tool_use_id"] == call
    assert not decoded


def test_plan_append_skips_old_assistant_payloads(tmp_path, monkeypatch):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    for i in range(84):
        chat.user(f"turn {i}")
        chat.say("a" * 32_768)
    chat.tool("Write", {"file_path": "out", "content": "b" * 250_000})
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    assert stream.transcript_plan_messages(SID, **_read(path, store)) == []
    frontier = chat.path.stat().st_size
    chat.tool("ExitPlanMode", {"plan": "# new"})
    with chat.path.open("a") as out:
        for row in chat.rows[-2:]:
            out.write(json.dumps(row) + "\n")
    old_bytes = []

    class Reader:
        def __init__(self, source):
            self.source = source

        def __getattr__(self, name):
            return getattr(self.source, name)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.source.close()

        def read(self, size=-1):
            pos = self.source.tell()
            data = self.source.read(size)
            if pos < frontier:
                old_bytes.append(len(data))
            return data

    monkeypatch.setattr(stream, "open", lambda *a, **kw: Reader(open(*a, **kw)), raising=False)
    messages = stream.transcript_plan_messages(SID, **_read(path, store))
    assert [m.type for m in messages] == ["assistant", "user"]
    assert sum(old_bytes) < 4096


def test_plan_append_reindexes_a_previously_inactive_branch(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    root = chat.user("start")
    chat.tool("ExitPlanMode", {"plan": "# alternate"})
    alternate = chat.parent
    chat.parent = root
    chat.tool("ExitPlanMode", {"plan": "# original"})
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")

    def check(expected):
        messages = stream.transcript_plan_messages(SID, **_read(path, store))
        assert [m.type for m in messages] == ["assistant", "user"]
        assert messages[0].message["content"][0]["input"]["plan"] == expected

    check("# original")
    chat.parent = alternate
    chat.say("continue here")
    with chat.path.open("a") as out:
        out.write(json.dumps(chat.rows[-1]) + "\n")
    check("# alternate")
    check("# alternate")


@pytest.mark.asyncio
@pytest.mark.parametrize("indexed", [False, True])
async def test_plan_refresh_rechecks_ancestry_when_same_tip_changes_branch(
        tmp_path, monkeypatch, indexed):
    from tests.test_multisession import _mk_machine

    machine, _ = _mk_machine()
    if not indexed:
        machine._history_index = None
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    root = chat.user("start")
    chat.tool("ExitPlanMode", {"plan": "# alternate"})
    alternate = chat.parent
    chat.parent = root
    chat.tool("Read", {"file_path": "a"})
    chat.say("done")
    path = chat.save()
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)

    async def refresh():
        async with machine._claude_plan_lock:
            await machine._recover_claude_plan(SID, refresh=True)
        return machine._claude_plans.get(SID)

    assert await refresh() is None
    # Only the parent changes. Both branches have the same depth and the
    # newly active plan records still lie inside the original file prefix.
    with chat.path.open("a") as out:
        out.write(json.dumps({**chat.rows[-1], "parentUuid": alternate}) + "\n")
    plan = await refresh()
    assert plan is not None and plan.document == "# alternate"
    assert await refresh() == plan
    args = _read(path, machine._history_index)
    warm = stream.transcript_plan_messages(SID, **args)
    assert [m.type for m in warm] == ["assistant", "user"]
    stream._plan_rows.pop(path)
    assert stream.transcript_plan_messages(SID, **args) == warm


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("compact", [False, True])
def test_team_rows_are_only_ancestry_edges_for_pages_and_plans(tmp_path, indexed, compact):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    if compact:
        chat.user("previous")
        chat.say("before compaction")
        chat.compact()
    first = chat.user("main request")
    chat.tool("ExitPlanMode", {"plan": "# main"})
    chat.say("main answer")
    start = len(chat.rows)
    chat.say("team answer")
    chat.user("team request")
    chat.tool("ExitPlanMode", {"plan": "# team"})
    chat.say("team output" * 2000)
    for row in chat.rows[start:]:
        row["teamName"] = "workers"
    team_ids = {row["uuid"] for row in chat.rows[start:]}
    path = chat.save()

    def check(expected):
        store = HistoryIndexStore(tmp_path / "index") if indexed else None
        args = _read(path, store)
        page = stream.transcript_compact_history_page(
            SID, limit=2, include_uncompacted=not compact, max_payload_bytes=8192, **args)
        assert page is not None
        assert [m.message["content"] for m in page.messages
                if m.type == "user" and isinstance(m.message["content"], str)
                and m.message["content"] in ("main request", "team request", "follow-up")] == expected
        assert team_ids.isdisjoint(m.uuid for m in page.messages)
        assert any(m.uuid == chat.rows[start - 1]["uuid"] for m in page.messages)
        plan = stream.transcript_plan_messages(SID, **args)
        assert [m.type for m in plan] == ["assistant", "user"]
        assert plan[0].message["content"][0]["input"]["plan"] == "# main"
        return stream.transcript_next_turn_cursor(
            turn_id=first, snapshot_size=chat.path.stat().st_size, **args)

    assert check(["main request"]) is None
    # A later main turn can link through the hidden rows. A warm graph must
    # retain that link without turning a teammate prompt into a page cursor.
    followup = chat.user("follow-up")
    chat.say("normal reply")
    with chat.path.open("a") as out:
        for row in chat.rows[-2:]:
            out.write(json.dumps(row) + "\n")
    assert check(["main request", "follow-up"]) == followup


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("paged", [False, True])
def test_team_compaction_links_main_pages_and_plan(tmp_path, indexed, paged):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    first = chat.user("first")
    chat.tool("ExitPlanMode", {"plan": "# main"})
    chat.say("main answer")
    main_ids = [r["uuid"] for r in chat.rows]
    chat.compact()
    chat.rows[-2]["teamName"] = "worker"
    # Only a compact boundary can redirect ancestry to a logical parent.
    chat.rows[-1].update(teamName="worker", logicalParentUuid=first)
    followup = chat.user("next")
    chat.say("latest")
    path = chat.save()
    args = _read(path, HistoryIndexStore(tmp_path / "index") if indexed else None)
    head = stream.transcript_compact_history_page(
        SID, limit=1, include_uncompacted=paged, **args)
    assert head is not None and head.has_more and head.oldest_cursor == followup
    assert [m.uuid for m in head.messages] == [followup, chat.parent]
    older = stream.transcript_compact_history_page(
        SID, limit=1, before=followup, include_uncompacted=paged, **args)
    assert older is not None and not older.has_more and older.oldest_cursor == first
    assert [m.uuid for m in older.messages] == main_ids
    assert not older.internal_events
    assert [m.uuid for m in stream.transcript_plan_messages(SID, **args)] == main_ids[1:3]


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("compact", [False, True])
def test_paged_tip_keeps_main_system_tail_after_team_edge(tmp_path, indexed, compact):
    from tests.test_claude_model_fallback import fallback

    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.parent = "missing-old-parent"
    prompt = chat.user("hello")
    if compact:
        chat.add("system", subtype="compact_boundary", teamName="worker",
                 logicalParentUuid=prompt, parentUuid=None)
    else:
        chat.say("team output")
        chat.rows[-1]["teamName"] = "worker"
    notice = fallback(parentUuid=chat.parent)
    chat.rows.append(notice)
    chat.add("progress", parentUuid=notice["uuid"])
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index") if indexed else None
    page, _ = _chain_events(path, store)
    assert [m.uuid for m in page.messages] == [prompt, notice["uuid"]]
    assert notice["uuid"] in page.internal_events


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [False, True])
async def test_recover_plan_missed_by_cached_team_compaction(tmp_path, monkeypatch, refresh):
    from tests.test_multisession import _mk_machine

    machine, _ = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("first")
    chat.tool("ExitPlanMode", {"plan": "# retained"})
    chat.add("system", subtype="compact_boundary", teamName="worker",
             parentUuid=None, logicalParentUuid=chat.parent)
    chat.user("next")
    path = chat.save()
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)
    stat = os.stat(path)
    source = [path, stat.st_ino, stat.st_size, stat.st_mtime_ns]
    store = machine._claude_plans
    with store._db() as db:
        store._save(db, SID, {"source": source, "projection_version": 2})
    async with machine._claude_plan_lock:
        await machine._recover_claude_plan(SID, refresh=refresh)
    assert store.get(SID).document == "# retained"
    assert store.source(SID) == source


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["team_only", "overwritten", "live"])
async def test_existing_team_plan_is_repaired_from_unchanged_history(tmp_path, monkeypatch, case):
    from tests.test_multisession import _mk_machine

    machine, _ = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("main")
    if case != "team_only":
        chat.tool("ExitPlanMode", {"plan": "# original"})
    chat.tool("ExitPlanMode", {"plan": "# team"})
    # Previous projections lost teamName before folding the tool events.
    old_events = list(_chain_events(chat.save(), machine._history_index)[1])
    for row in chat.rows[-2:]:
        row["teamName"] = "workers"
    path = chat.save()
    stat = os.stat(path)
    source = [path, stat.st_ino, stat.st_size, stat.st_mtime_ns]
    store = machine._claude_plans
    old = store.recover(SID, old_events, source=source)
    assert old.document == "# team"
    with store._db() as db:
        data = store._load(db, SID)
        data["projection_version"] = 1
        store._save(db, SID, data)
    if case == "live":
        # The main thread has advanced beyond the persisted transcript.
        store.observe(SID, ToolUse(message_id="live", tool_use_id="pending", tool="ExitPlanMode",
                                   input={"plan": "# latest"}))
        live = store.get(SID)
        assert live.document == "# latest"
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)
    async with machine._claude_plan_lock:
        await machine._recover_claude_plan(SID, refresh=True)
    restored = store.get(SID)
    if case == "live":
        assert restored == live
        return
    if case == "overwritten":
        assert restored.document == "# original" and restored.revision > old.revision
    else:
        assert restored is None
    assert store.source(SID) == source


@pytest.mark.asyncio
async def test_large_linear_history_excludes_teammate_finals_and_plans(tmp_path, monkeypatch):
    from cc_remote.wrapper import machine as machine_module
    from tests.test_multisession import _mk_machine

    machine, _ = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("earlier")
    chat.tool("Read", {"file_path": "large"}, _image(machine.HISTORY_DIRECT_READ_BYTES))
    chat.say("earlier reply")
    chat.user("main")
    chat.tool("ExitPlanMode", {"plan": "# original"})
    chat.say("main reply")
    chat.tool("ExitPlanMode", {"plan": "# other"})
    chat.say("teammate reply")
    for row in chat.rows[-3:]:
        row["teamName"] = "workers"
    path = chat.save()
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)
    monkeypatch.setattr(machine_module, "transcript_path", lambda *_a, **_kw: path)
    machine._watch[SID] = dict(path=path, engine="claude", external=False, size=os.stat(path).st_size)
    for _ in range(2):
        head = await machine._build_requested_history(
            SID, before=None, limit=1, cwd=None, detail="summary")
        assert head.authoritative and not head.error and head.has_more
        assert [turn.prompt for turn in head.turns] == ["main"]
        assert [block["text"] for block in head.turns[0].model_dump()["blocks"]
                if block.get("channel") == "final"] == ["main reply"]
        async with machine._claude_plan_lock:
            await machine._recover_claude_plan(SID, refresh=True)
        assert machine._claude_plans.get(SID).document == "# original"


def test_plan_append_rechecks_receipt_id_when_history_changes_in_place(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("start")
    chat.tool("TaskCreate", {"subject": "recover this task"})
    receipt = chat.rows[-1]
    call = receipt["message"]["content"][0]
    actual = call["tool_use_id"]
    call["tool_use_id"] = "x" * len(actual)
    chat.say("later")
    chat.rows[0]["padding"] = chat.rows[-1]["padding"] = "p" * 100_000
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    assert len(stream.transcript_plan_messages(SID, **_read(path, store))) == 1
    chat.say("appended")
    chat.save()
    assert len(stream.transcript_plan_messages(SID, **_read(path, store))) == 1
    call["tool_use_id"] = actual
    chat.say("appended again")
    chat.save()
    restored = stream.transcript_plan_messages(SID, **_read(path, store))
    assert [m.type for m in restored] == ["assistant", "user"]


def test_detached_team_compaction_does_not_force_main_chain_or_empty_page(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.add("user", {"role": "user", "content": "internal note"}, isMeta=True)
    note = chat.parent
    chat.add("system", subtype="compact_boundary", teamName="worker",
             parentUuid=None, logicalParentUuid=note)
    chat.say("teammate only")
    chat.rows[-1]["teamName"] = "worker"
    chat.add("system", subtype="local_command", parentUuid=note)
    args = _read(chat.save(), HistoryIndexStore(tmp_path / "index"))
    assert stream.transcript_compact_snapshot(SID, **args) is None
    assert stream.transcript_compact_history_page(SID, include_uncompacted=True, **args) is None


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("compact", [False, True])
def test_assistant_only_page_has_no_user_cursor_and_respects_limits(tmp_path, indexed, compact):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    if compact:
        chat.compact()
    chat.tool("Read", {"file_path": "/a.png"}, _image(8192))
    chat.say("finished")
    store = HistoryIndexStore(tmp_path / "index") if indexed else None
    args = dict(path=chat.save(), index_store=store, limit=1, include_uncompacted=not compact)
    page = stream.transcript_compact_history_page(
        SID, soft_payload_bytes=1, max_payload_bytes=16384, **args)
    assert page is not None and page.oldest_cursor is None and not page.has_more
    assert [m.uuid for m in page.messages] == [row["uuid"] for row in chat.rows]
    assert stream.transcript_compact_history_page(SID, before=chat.parent, **args) is None
    assert stream.transcript_compact_history_page(SID, max_payload_bytes=4096, **args) is None
    assert stream.transcript_compact_history_page(SID, max_record_bytes=4096, **args) is None


@pytest.mark.asyncio
async def test_large_assistant_only_history_opens_and_expands_without_full_read(tmp_path, monkeypatch):
    from cc_remote.protocol import GetTurnDetail
    from cc_remote.wrapper import machine as machine_module
    from tests.test_multisession import _mk_machine

    machine, _ = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.compact()
    chat.tool("Read", {"file_path": "large.png"}, _image(9 * 1024 ** 2))
    chat.say("answer after compaction")
    path = chat.save()
    size = os.stat(path).st_size
    assert machine.HISTORY_DIRECT_READ_BYTES < size < machine.cfg.history_source_max_bytes
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)
    monkeypatch.setattr(machine_module, "transcript_path", lambda *_a, **_kw: path)

    def no_full_read(*_args, **_kwargs):
        pytest.fail("A large assistant-only page must not fall back to a full read")

    monkeypatch.setattr(machine_module, "transcript_compact_snapshot", no_full_read)
    monkeypatch.setattr(machine, "_claude_catalog_messages", no_full_read)
    machine._watch[SID] = dict(path=path, engine="claude", external=False, size=size)
    for _ in range(2):
        head = await machine._build_requested_history(
            SID, before=None, limit=4, cwd=None, detail="summary")
        assert head.authoritative and not head.error and not head.has_more
        turn, = head.turns
        assert not turn.prompt and "answer after compaction" in turn.model_dump_json()
        detail = await machine._handle_get_turn_detail(GetTurnDetail(
            session_id=SID, turn_id=turn.id, revision=head.revision, client_id="browser"))
        assert detail.authoritative and not detail.error
        assert not any(e["type"] == "user_msg" for e in detail.events)
        images = [e for e in detail.events
                  if e["type"] == "process" and e.get("tool") == "view_image"]
        assert [e["input"]["file_path"] for e in images] == ["large.png"]


def test_soft_page_budget_drops_old_turns_but_never_the_newest(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    cursors = []
    for number in range(5):
        cursors.append(chat.user(f"turn {number}"))
        chat.tool("Read", {"file_path": "/a.png"}, _image(100_000))
        chat.say("ok")
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")

    def page(budget, before=None):
        return stream.transcript_compact_history_page(
            SID, limit=4, before=before, include_uncompacted=True,
            soft_payload_bytes=budget, **_read(path, store))

    assert page(None).oldest_cursor == cursors[1]
    bounded = page(250_000)
    assert (bounded.oldest_cursor, bounded.has_more) == (cursors[3], True)
    newest = page(1)
    assert (newest.oldest_cursor, newest.has_more) == (cursors[4], True)
    # The dropped turns remain reachable from the returned cursor.
    assert page(250_000, before=cursors[3]).oldest_cursor == cursors[1]


def test_missing_ancient_parent_still_pages_and_reads_plans(tmp_path):
    chat = _planned_session(tmp_path, compact=True)
    chat.rows = chat.rows[3:]  # the first remaining row names an absent parent
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    assert stream.transcript_compact_history_page(
        SID, limit=4, **_read(path, store)) is None
    page = stream.transcript_compact_history_page(
        SID, limit=4, include_uncompacted=True, **_read(path, store))
    assert page is not None and page.has_more
    assert stream.transcript_plan_messages(SID, **_read(path, store))


def test_half_written_last_record_does_not_hide_a_large_session(tmp_path):
    chat = _planned_session(tmp_path, compact=False)
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    complete = stream.transcript_compact_history_page(
        SID, limit=4, include_uncompacted=True, **_read(path, store))
    with open(path, "a") as source:
        source.write('{"type":"assistant","uuid":"half')
    writing = stream.transcript_compact_history_page(
        SID, limit=4, include_uncompacted=True, **_read(path, store))
    assert [m.uuid for m in writing.messages] == [m.uuid for m in complete.messages]
    assert stream.transcript_plan_messages(SID, **_read(path, store))


def test_plan_cache_keeps_no_plan_text_and_a_bounded_row_count(tmp_path, monkeypatch):
    monkeypatch.setattr(stream, "_plan_rows", OrderedDict())
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("plan it")
    marker = "checklist text "
    for number in range(16):
        chat.tool("TodoWrite", {"todos": [
            {"content": f"{marker}{number} " + "x" * 4000, "status": "pending"}]})
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    cold = stream.transcript_plan_messages(SID, **_read(path, store))
    warm = stream.transcript_plan_messages(SID, **_read(path, store))
    assert len(cold) == 32 and warm == cold
    assert marker not in repr(stream._plan_rows)

    monkeypatch.setattr(stream, "_PLAN_ROW_LIMIT", 10)
    assert stream.transcript_plan_messages(SID, **_read(path, store)) == cold
    assert not stream._plan_rows


@pytest.mark.parametrize("append", [False, True])
def test_rewritten_transcript_never_serves_the_old_plan(tmp_path, append):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("plan it")
    chat.tool("ExitPlanMode", {"plan": "# Old"})
    chat.tool("Bash", {"command": "x"}, "TodoWrite")
    # Keep the edited rows outside the sampled head and tail of the file.
    chat.rows[0]["padding"] = chat.rows[-1]["padding"] = "p" * 100_000
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    before = stream.transcript_plan_messages(SID, **_read(path, store))
    assert "# Old" in repr(before)

    chat.rows[1]["message"]["content"][0]["input"]["plan"] = "# New"
    if append:
        chat.say("later")
    chat.save()
    after = stream.transcript_plan_messages(SID, **_read(path, store))
    assert "# New" in repr(after) and "# Old" not in repr(after)
    cold = HistoryIndexStore(tmp_path / "cold")
    stream._plan_rows.clear()
    assert after == stream.transcript_plan_messages(SID, **_read(path, cold))


def test_plan_refresh_finds_new_call_inside_rewritten_prefix(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("start")
    chat.tool("Read", {"file_path": "a"})
    chat.say("done")
    chat.rows[0]["padding"] = chat.rows[-1]["padding"] = "x" * 100_000
    row = chat.rows[1]
    row["padding"] = " " * 500
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    assert stream.transcript_plan_messages(SID, **_read(path, store)) == []

    # Neither the offsets nor the before/after samples change on this append.
    size = len(json.dumps(row))
    row["message"]["content"][0].update(name="ExitPlanMode", input={"plan": "# confirmed"})
    row["padding"] = row["padding"][:size - len(json.dumps(row))]
    assert len(json.dumps(row)) == size
    chat.say("later")
    chat.save()
    plans = stream.transcript_plan_messages(SID, **_read(path, store))
    assert [m.type for m in plans] == ["assistant", "user"]
    recovered = ClaudePlanStore(tmp_path / "plans").recover(
        SID, stream.translate_history(plans, 65536))
    assert recovered.document == "# confirmed"


def test_oversized_plan_cache_does_not_flush_other_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(stream, "_plan_rows", OrderedDict())
    monkeypatch.setattr(stream, "_PLAN_ROW_LIMIT", 5)
    store = HistoryIndexStore(tmp_path / "index")
    small = _Transcript(tmp_path / "small.jsonl")
    small.user("small")
    small.tool("TaskCreate", {"subject": "keep"})
    path = small.save()
    assert stream.transcript_plan_messages(SID, **_read(path, store))
    kept = stream._plan_rows[path]
    big = _Transcript(tmp_path / "big.jsonl")
    big.user("large")
    for n in range(10):
        big.tool("TaskCreate", {"subject": f"task {n}"})
    assert len(stream.transcript_plan_messages(SID, **_read(big.save(), store))) == 20
    assert stream._plan_rows[path] is kept
    assert str(big.path) not in stream._plan_rows


@pytest.mark.parametrize("variation", ["same_batch", "other_batch", "team", "wrong_receipt"])
def test_paged_pending_image_keeps_the_current_human_after_parallel_calls(tmp_path, variation):
    from tests.test_claude_meta_tail import transcript

    path = tmp_path / f"{SID}.jsonl"
    rows = transcript()
    if variation == "other_batch":
        rows[2]["message"]["id"] = "different"
    elif variation == "team":
        rows[2]["teamName"] = "background"
    elif variation == "wrong_receipt":
        rows[3]["message"]["content"][0]["tool_use_id"] = "unowned"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    page, _ = _chain_events(str(path), HistoryIndexStore(tmp_path / "index"))
    ids = [m.uuid for m in page.messages]
    assert {"next-human", "answer", "call-a", "result-a"} <= set(ids)
    assert ids.count("call-b") == ids.count("result-b") == int(variation == "same_batch")


def _three_split_tools():
    from tests.test_claude_meta_tail import transcript
    from tests.test_claude_queued_prompt_history import record

    rows = transcript()
    call = record("call-c", "call-b", "assistant", [{
        "type": "tool_use", "id": "call-c", "name": "TaskCreate", "input": {"subject": "third"},
    }], 2)
    call["message"].update(id=rows[2]["message"]["id"], stop_reason="tool_use")
    receipt = record("result-c", "call-c", "user", [{
        "type": "tool_result", "tool_use_id": "call-c", "content": "created",
    }], 3, toolUseResult={"task": {"id": "3"}})
    rows[3:3] = [call, receipt]
    for row in rows:
        row["sessionId"] = SID
    return rows


def _split_batch_with_tail():
    from tests.test_claude_queued_prompt_history import record

    rows = _three_split_tools()
    # B and C share one assistant block, each has a separate receipt.
    rows[2]["message"]["content"] += rows[3]["message"]["content"]
    rows[4]["parentUuid"] = "call-b"
    rows.pop(3)
    parent = "call-b"
    for index, name in enumerate(("tail-1", "tail-2")):
        note = record(name, parent, "assistant", [{"type": "text", "text": name}], 2)
        note["message"]["id"] = rows[1]["message"]["id"]
        note["sessionId"] = SID
        rows.insert(3 + index, note)
        parent = name
    return rows


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("case", [
    "split", "chained", "combined", "reversed", "missing", "duplicate", "wrong_source",
    "foreign_parent", "other_message", "team", "subagent", "sidechain", "meta", "late",
    "common_parent", "last_text", "active_receipt", "other_batch", "subagent_receipt",
    "competing_tail",
])
def test_batch_coverage_and_terminal_narration_match_both_readers(tmp_path, indexed, case):
    from tests.test_claude_meta_tail import catalog

    rows = _split_batch_with_tail()
    note, result_c, result_b = rows[3], rows[5], rows[6]
    if case == "chained":
        result_b["parentUuid"] = "result-c"
    elif case == "combined":
        result_c["message"]["content"] += result_b["message"]["content"]
        rows.remove(result_b)
    elif case == "reversed":
        rows[5], rows[6] = result_b, result_c
    elif case == "missing":
        rows.remove(result_b)
    elif case == "duplicate":
        rows.insert(6, {**result_c, "uuid": "duplicate"})
    elif case == "wrong_source":
        result_b["sourceToolAssistantUUID"] = "call-a"
    elif case in {"common_parent", "last_text", "active_receipt"}:
        result_b["sourceToolAssistantUUID"] = "call-b"
        result_b["parentUuid"] = {"common_parent": "call-a", "last_text": "tail-2",
                                  "active_receipt": "result-a"}[case]
        if case == "active_receipt":
            rows.remove(result_b)
            rows.insert(-3, result_b)
    elif case == "other_batch":
        result_b["parentUuid"] = "human"
    elif case == "subagent_receipt":
        result_b["parent_tool_use_id"] = "agent"
    elif case == "foreign_parent":
        note["parentUuid"] = "human"
    elif case == "competing_tail":
        # A already continues into B on the native chain. A different
        # leaf under A is not an unambiguous continuation of B.
        rows[-3]["parentUuid"] = "result-b"
        note["parentUuid"] = "call-a"
    elif case == "other_message":
        note["message"]["id"] = "different"
    elif case == "team":
        note["teamName"] = "workers"
    elif case == "subagent":
        note["parentToolUseID"] = "agent"
    elif case == "sidechain":
        note["isSidechain"] = True
    elif case == "meta":
        note["isMeta"] = True
    elif case == "late":
        rows[-2:-2] = rows[3:5]
        del rows[3:5]
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.rows = rows
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index") if indexed else None
    page, _ = _chain_events(path, store)
    direct = stream.recover_claude_native_metadata(
        SID, catalog(rows), timestamps={}, internal_events={}, **_read(path, store))
    reject = set()
    if case in {"missing", "duplicate", "wrong_source", "other_batch", "subagent_receipt"}:
        reject.update(("call-b", "result-b", "result-c", "duplicate"))
    if case not in {"split", "chained", "combined", "reversed", "common_parent",
                    "last_text", "active_receipt"}:
        reject.update(("tail-1", "tail-2"))
    expected = [r["uuid"] for r in rows if r["uuid"] not in reject]
    assert [m.uuid for m in page.messages] == expected
    assert [m.uuid for m in direct] == expected


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("shape", ["inline", "between_calls", "after_calls"])
def test_server_results_do_not_discard_a_split_batch(tmp_path, indexed, shape):
    from tests.test_claude_meta_tail import catalog
    from tests.test_claude_queued_prompt_history import record

    rows = _three_split_tools()
    use = {"type": "server_tool_use", "id": "srv", "name": "web_search", "input": {"query": "q"}}
    found = {"type": "web_search_tool_result", "tool_use_id": "srv", "content": []}
    if shape == "inline":
        rows[2]["message"]["content"] += [use, found]
    else:
        # The native layout writes one row for each content block.
        parent = "call-b" if shape == "between_calls" else "call-c"
        added = []
        for uid, block in (("server-use", use), ("server-result", found)):
            row = record(uid, parent, "assistant", [block], 2)
            row["message"]["id"] = rows[1]["message"]["id"]
            row["sessionId"] = SID
            added.append(row)
            parent = uid
        if shape == "between_calls":
            rows[3]["parentUuid"] = parent
        at = 3 if shape == "between_calls" else 4
        rows[at:at] = added
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.rows = rows
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index") if indexed else None
    page, events = _chain_events(path, store)
    direct = stream.recover_claude_native_metadata(
        SID, catalog(rows), timestamps={}, internal_events={}, **_read(path, store))
    expected = [row["uuid"] for row in rows]
    assert [m.uuid for m in page.messages] == expected
    assert [m.uuid for m in direct] == expected
    assert sorted(e.tool_use_id for e in events if e.type == "tool_result") == [
        "call-a", "call-b", "call-c", "srv"]


def _write_orders(kinds):
    """Every native write order of one split response and its continuation.

    A block follows the previous block, or a receipt written after it. A
    receipt follows its own call, or the receipt written just before it. The
    next response can continue from any receipt. Kinds are t (client call),
    x (text) and s (server call with its result).
    """
    from tests.test_claude_queued_prompt_history import record

    def row(uid, parent, role, content):
        return record(uid, parent, role, content, 0)

    def step(rows, emitted, waiting, since):
        if emitted == len(kinds) and not waiting:
            yield rows
            return
        if emitted < len(kinds):
            uid, kind = f"b{emitted}", kinds[emitted]
            previous = f"b{emitted - 1}"
            content = {
                "t": [{"type": "tool_use", "id": uid, "name": "Read", "input": {}}],
                "x": [{"type": "text", "text": uid}],
                "s": [{"type": "server_tool_use", "id": f"s{emitted}", "name": "web_search",
                       "input": {}},
                      {"type": "web_search_tool_result", "tool_use_id": f"s{emitted}",
                       "content": []}],
            }[kind]
            parents = ["human"] if not emitted else [
                previous, *(receipt for receipt, root in since if root == previous)]
            for parent in parents:
                block = row(uid, parent, "assistant", content)
                block["message"]["id"] = "response"
                yield from step([*rows, block], emitted + 1,
                                waiting | ({uid} if kind == "t" else set()), [])
        for call in sorted(waiting):
            parents = [(call, call)]
            parents += [(uid, root) for uid, root in since[-1:] if uid == rows[-1]["uuid"]]
            for parent, root in parents:
                uid = f"r{call[1:]}"
                receipt = row(uid, parent, "user", [
                    {"type": "tool_result", "tool_use_id": call, "content": "ok"}])
                yield from step([*rows, receipt], emitted, waiting - {call},
                                [*since, (uid, root)])

    for body in step([row("human", None, "user", "go")], 0, set(), []):
        for receipt in body[1:]:
            if receipt["type"] == "user":
                yield [*body, row("answer", receipt["uuid"], "assistant",
                                  [{"type": "text", "text": "done"}])]


@pytest.mark.parametrize("kinds", ["tt", "tx", "ts", "xt", "ttt", "ttx", "txt", "xtt", "tts", "tst"])
def test_every_split_write_order_matches_the_snapshot_reader(tmp_path, kinds):
    from tests.test_claude_meta_tail import catalog
    from tests.test_claude_queued_prompt_history import record

    path = tmp_path / f"{SID}.jsonl"
    compacted = tmp_path / "compacted" / f"{SID}.jsonl"
    compacted.parent.mkdir()
    checked = 0
    for rows in _write_orders(kinds):
        for row in rows:
            row["sessionId"] = SID
        # The SDK reader puts every block of a response and its receipts back.
        expected = {message.uuid for message in catalog(rows)}
        layout = [f'{row["uuid"]}<{row["parentUuid"]}' for row in rows]
        chat = _Transcript(path)
        chat.rows = rows
        page = stream.transcript_compact_history_page(
            SID, path=chat.save(), limit=200, include_uncompacted=True)
        assert {m.uuid for m in page.messages} == expected, layout
        head = _Transcript(compacted)
        head.user("old")
        head.say("old answer")
        head.compact()
        head.rows += [{**rows[0], "parentUuid": head.parent}, *rows[1:]]
        page = stream.transcript_compact_history_page(SID, path=head.save(), limit=1)
        assert {m.uuid for m in page.messages} == expected, layout
        # A pending image prompt sends the SDK catalog through our tail repair.
        tail = [record("next", "answer", "user", "more", 0),
                record("note", "next", "user", "[img]", 0, isMeta=True)]
        for row in tail:
            row["sessionId"] = SID
        chat.rows = [*rows, *tail]
        repaired = stream.recover_claude_native_metadata(
            SID, catalog(chat.rows), path=chat.save(), timestamps={}, internal_events={})
        assert {m.uuid for m in repaired} - {"note"} == expected | {"next"}, layout
        checked += 1
    assert checked


def _read_uuids(path, rows, layout, store):
    """One reader path over these rows: the chain uuids it returns."""
    from tests.test_claude_meta_tail import catalog

    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    if layout == "direct":
        messages = stream.recover_claude_native_metadata(
            SID, catalog(rows), path=str(path), timestamps={}, internal_events={},
            index_store=store)
    else:
        messages = stream.transcript_compact_history_page(
            SID, path=str(path), limit=200, index_store=store,
            include_uncompacted=layout != "compact").messages
    return [m.uuid for m in messages]


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("layout", ["paged", "compact", "compact_paged", "direct"])
def test_identical_rewrites_do_not_change_the_read(tmp_path, layout, indexed):
    from tests.test_claude_queued_prompt_history import record

    path = tmp_path / f"{SID}.jsonl"
    number = 0
    for kinds in ("tt", "tx"):
        for body in list(_write_orders(kinds))[::2]:
            for row in body:
                row["sessionId"] = SID
            rows = body
            if layout.startswith("compact"):
                head = _Transcript(path)
                head.user("old")
                head.say("old answer")
                head.compact()
                rows = [*head.rows, {**body[0], "parentUuid": head.parent}, *body[1:]]
            elif layout == "direct":
                tail = [record("next", "answer", "user", "more", 0),
                        record("note", "next", "user", "[img]", 0, isMeta=True)]
                rows = [*body, *({**row, "sessionId": SID} for row in tail)]
            first = next(i for i, row in enumerate(rows) if row["uuid"] == "human")
            spans = [(i, j) for i in range(first, len(rows)) for j in range(i + 1, len(rows) + 1)]
            if indexed:
                # An index that already holds the rows only scans the copies.
                spans = [(i, j) for i, j in spans if j == i + 1 or (i, j) == (first, len(rows))]
            number += 1
            expected = _read_uuids(path, rows, layout, None)
            for i, j in spans:
                store = None
                if indexed:
                    number += 1
                    store = HistoryIndexStore(tmp_path / f"index-{number}")
                    assert _read_uuids(path, rows, layout, store) == expected
                copied = [row["uuid"] for row in rows[i:j]]
                assert _read_uuids(path, rows + rows[i:j], layout, store) == expected, (
                    [f'{row["uuid"]}<{row["parentUuid"]}' for row in rows], copied)


@pytest.mark.parametrize("indexed", [False, True])
def test_only_an_identical_copy_keeps_its_first_position(tmp_path, indexed):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    first = chat.user("first")
    chat.say("answer")
    store = HistoryIndexStore(tmp_path / "index") if indexed else None

    def graph(*appended):
        with chat.path.open("a") as out:
            for row in appended:
                out.write(json.dumps(row) + "\n")
        leaf, rows, _ = stream._transcript_graph_index(
            str(chat.path), index_store=store, paged=True)
        return leaf, rows[first][5]

    chat.save()
    answer = chat.parent
    assert graph() == (answer, 0)
    assert graph(chat.rows[0]) == (answer, 0)
    # A changed record is a new write, and so is a return to the old content.
    edited = {**chat.rows[0], "message": {"role": "user", "content": "edited"}}
    size = chat.path.stat().st_size
    assert graph(edited) == (first, size)
    size = chat.path.stat().st_size
    assert graph(chat.rows[0]) == (first, size)


@pytest.mark.parametrize("indexed", [False, True])
def test_rewritten_call_keeps_its_split_batch(tmp_path, indexed):
    from tests.test_claude_meta_tail import catalog, transcript

    rows = transcript()
    for row in rows:
        row["sessionId"] = SID
    path = tmp_path / f"{SID}.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in [*rows, rows[1]]))
    store = HistoryIndexStore(tmp_path / "index") if indexed else None
    page, events = _chain_events(str(path), store)
    direct = stream.recover_claude_native_metadata(
        SID, catalog(rows), timestamps={}, internal_events={}, **_read(str(path), store))
    assert [m.uuid for m in page.messages] == [row["uuid"] for row in rows]
    assert [m.uuid for m in direct] == [row["uuid"] for row in rows]
    assert sorted(e.tool_use_id for e in events if e.type == "tool_result") == ["call-a", "call-b"]


@pytest.mark.parametrize("incomplete", [False, True])
def test_multiple_owners_sharing_one_result_row_are_atomic(tmp_path, incomplete):
    rows = _three_split_tools()
    # A single native result row reports calls from two connected blocks.
    rows[4]["message"]["content"] += rows[5]["message"]["content"]
    rows.pop(5)
    if incomplete:
        rows[2]["message"]["content"].append({"type": "tool_use", "id": "unanswered",
                                              "name": "Read", "input": {}})
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.rows = rows
    page, _ = _chain_events(chat.save(), None)
    skipped = {"call-b", "call-c", "result-c"} if incomplete else set()
    assert [m.uuid for m in page.messages] == [r["uuid"] for r in rows if r["uuid"] not in skipped]


@pytest.mark.asyncio
@pytest.mark.parametrize("projection", [3, 4])
async def test_summary_detail_and_existing_plan_keep_split_batch_without_meta(
        tmp_path, monkeypatch, projection):
    from cc_remote.protocol import GetTurnDetail
    from cc_remote.wrapper import machine as machine_module
    from tests.test_multisession import _mk_machine

    machine, _ = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("earlier")
    chat.tool("Read", {"file_path": "large"}, _image(machine.HISTORY_DIRECT_READ_BYTES))
    chat.tool("ExitPlanMode", {"plan": "# checklist"})
    chat.say("earlier reply")
    rows = _split_batch_with_tail()[:-2]
    rows[0]["parentUuid"] = chat.parent
    chat.rows.extend(rows)
    path = chat.save()
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)
    monkeypatch.setattr(machine_module, "transcript_path", lambda *_a, **_kw: path)
    stat = os.stat(path)
    machine._watch[SID] = dict(path=path, engine="claude", external=False, size=stat.st_size)
    store = machine._claude_plans
    source = [path, stat.st_ino, stat.st_size, stat.st_mtime_ns]
    with store._db() as db:
        store._save(db, SID, {"source": source, "projection_version": projection})
    for _ in range(2):
        head = await machine._build_requested_history(
            SID, before=None, limit=1, cwd=None, detail="summary")
        assert head.authoritative and head.has_more and len(head.turns) == 1
        detail = await machine._handle_get_turn_detail(GetTurnDetail(
            session_id=SID, turn_id=head.turns[0].id, revision=head.revision, client_id="browser"))
        assert detail.authoritative and not detail.error
        for kind in ("tool_use", "tool_result"):
            assert sorted(e["tool_use_id"] for e in detail.events if e["type"] == kind) == [
                "call-a", "call-b", "call-c"]
        assert [e["text"] for e in detail.events if e["type"] == "delta"] == [
            "tail-1", "tail-2", "The diagram is ready."]
        async with machine._claude_plan_lock:
            await machine._recover_claude_plan(SID, refresh=True)
        assert store.get(SID).steps == [{"step": "third", "status": "pending"}]


def _narrated_split_tools():
    from tests.test_claude_queued_prompt_history import record

    rows = _three_split_tools()
    # Two off-chain calls share the same pair of non-tool ancestors.
    text = record("note", "call-a", "assistant", [{"type": "text", "text": "Check both files."}], 2)
    thought = record("thought", "note", "assistant", [{"type": "thinking", "thinking": "Compare."}], 2)
    for row in (text, thought):
        row["sessionId"] = SID
        row["message"]["id"] = rows[1]["message"]["id"]
    rows[2]["parentUuid"] = rows[3]["parentUuid"] = "thought"
    rows[2:2] = [text, thought]
    return rows


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("case", [
    "shared", "only_c", "through_b", "no_receipts", "wrong_source", "other_message",
    "team", "meta", "subagent", "sidechain",
])
def test_split_narration_requires_a_verified_descendant(tmp_path, indexed, case):
    rows = _narrated_split_tools()
    if case in {"only_c", "through_b"}:
        if case == "through_b":
            # The path proves the note, not the intervening tool without a receipt.
            rows[5]["parentUuid"] = "call-b"
        rows = [r for r in rows if r["uuid"] != "result-b"]
    elif case == "no_receipts":
        rows = [r for r in rows if r["uuid"] not in {"result-b", "result-c"}]
    elif case == "wrong_source":
        for r in rows:
            if r["uuid"] in {"result-b", "result-c"}:
                r["sourceToolAssistantUUID"] = "call-a"
    elif case == "other_message":
        rows[2]["message"]["id"] = "different"
    elif case == "team":
        rows[2]["teamName"] = "workers"
    elif case == "meta":
        rows[2]["isMeta"] = True
    elif case == "subagent":
        rows[2]["parentToolUseID"] = "other"
    elif case == "sidechain":
        rows[2]["isSidechain"] = True
    path = tmp_path / f"{SID}.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    store = HistoryIndexStore(tmp_path / "index") if indexed else None
    page, _ = _chain_events(str(path), store)
    expected = ["human", "call-a"]
    if case == "shared":
        expected += ["note", "thought", "call-b", "call-c", "result-c", "result-b"]
    elif case in {"only_c", "through_b"}:
        expected += ["note", "thought", "call-c", "result-c"]
    assert [m.uuid for m in page.messages] == [
        *expected, "result-a", "answer", "next-human", "image-note"]


def test_recovered_split_narration_counts_toward_the_page_budget(tmp_path):
    lines = [json.dumps(row) + "\n" for row in _narrated_split_tools()]
    path = tmp_path / f"{SID}.jsonl"
    path.write_text("".join(lines))
    size = len("".join(lines[:-2]).encode())
    args = dict(path=str(path), before="next-human", limit=1, include_uncompacted=True)
    page = stream.transcript_compact_history_page(SID, max_payload_bytes=size, **args)
    assert page is not None and len(page.messages) == len(lines) - 2
    assert stream.transcript_compact_history_page(SID, max_payload_bytes=size - 1, **args) is None


def _interleaved_split_tools():
    """Each tool finishes before the response writes its next call."""
    human, a, b, c, result_c, result_b, result_a, *rest = _three_split_tools()
    b["parentUuid"] = "result-a"
    c["parentUuid"] = "result-b"
    return [human, a, result_a, b, result_b, c, result_c, *rest]


@pytest.mark.asyncio
@pytest.mark.parametrize("shape", ["siblings", "narrated", "interleaved"])
async def test_large_parallel_batch_keeps_nested_split_in_detail_and_plan(tmp_path, monkeypatch, shape):
    from cc_remote.protocol import GetTurnDetail
    from cc_remote.wrapper import machine as machine_module
    from tests.test_multisession import _mk_machine

    machine, _ = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("earlier")
    chat.tool("Read", {"file_path": "large"}, _image(machine.HISTORY_DIRECT_READ_BYTES))
    chat.tool("ExitPlanMode", {"plan": "# checklist"})
    chat.say("earlier reply")
    narrated = shape == "narrated"
    rows = {"siblings": _three_split_tools, "narrated": _narrated_split_tools,
            "interleaved": _interleaved_split_tools}[shape]()
    rows[0]["parentUuid"] = chat.parent
    chat.rows.extend(rows)
    path = chat.save()
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)
    monkeypatch.setattr(machine_module, "transcript_path", lambda *_a, **_kw: path)
    machine._watch[SID] = dict(path=path, engine="claude", external=False, size=os.stat(path).st_size)

    for _ in range(2):
        head = await machine._build_requested_history(
            SID, before=None, limit=2, cwd=None, detail="summary")
        assert head.authoritative and not head.error and head.has_more
        assert [turn.prompt for turn in head.turns] == ["draw the diagram", "Explain this image"]
        detail = await machine._handle_get_turn_detail(GetTurnDetail(
            session_id=SID, turn_id=head.turns[0].id, revision=head.revision, client_id="browser"))
        assert detail.authoritative and not detail.error
        for kind in ("tool_use", "tool_result"):
            assert sorted(e["tool_use_id"] for e in detail.events if e["type"] == kind) == [
                "call-a", "call-b", "call-c"]
        if narrated:
            assert [(e["channel"], e["text"]) for e in detail.events if e["type"] == "delta"] == [
                ("commentary", "Check both files."), ("thinking", "Compare."),
                ("final", "The diagram is ready.")]
        async with machine._claude_plan_lock:
            await machine._recover_claude_plan(SID, refresh=True)
        assert machine._claude_plans.get(SID).steps == [{"step": "third", "status": "pending"}]


@pytest.mark.parametrize("variation", [
    "same_batch", "no_middle_receipt", "different_batch", "team", "subagent",
    "sidechain", "meta", "wrong_source", "ambiguous", "late",
])
def test_parallel_split_descendants_stay_in_their_batch(tmp_path, variation):
    rows = _three_split_tools()
    middle, receipt = rows[2], rows[4]
    if variation == "no_middle_receipt":
        rows.pop(5)
    elif variation == "different_batch":
        middle["message"]["id"] = "unrelated"
    elif variation == "team":
        middle["teamName"] = "workers"
    elif variation == "subagent":
        middle["parentToolUseID"] = "agent"
    elif variation == "sidechain":
        middle["isSidechain"] = True
    elif variation == "meta":
        middle["isMeta"] = True
    elif variation == "wrong_source":
        receipt["sourceToolAssistantUUID"] = "call-b"
    elif variation == "ambiguous":
        rows.insert(5, {**receipt, "uuid": "conflicting-result"})
    elif variation == "late":
        rows.remove(receipt)
        rows.insert(-2, receipt)
    path = tmp_path / f"{SID}.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    page, _ = _chain_events(str(path), None)
    ids = [m.uuid for m in page.messages]
    expected = variation in {"same_batch", "no_middle_receipt"}
    assert ids.count("call-c") == ids.count("result-c") == int(expected)
    assert "conflicting-result" not in ids
    if variation == "same_batch":
        assert ids == [row["uuid"] for row in rows]
    if variation == "no_middle_receipt":
        assert "call-b" not in ids


def test_paged_fallback_still_rejects_unreadable_ancestry_and_short_snapshots(tmp_path, monkeypatch):
    store = HistoryIndexStore(tmp_path / "index")
    monkeypatch.setattr(store, "get_claude_compact_index", lambda *a, **k: None)
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("start")
    chat.say("x" * 2048)
    chat.user("end")
    chat.say("ok")
    path = chat.save()
    options = dict(path=path, index_store=store, include_uncompacted=True, limit=1)
    assert stream.transcript_compact_history_page(SID, **options, max_record_bytes=1024) is None
    assert stream.transcript_compact_history_page(
        SID, **options, snapshot_size=os.stat(path).st_size + 1) is None
    assert stream.transcript_compact_history_page(SID, **options).has_more


def test_plan_cache_only_charges_matching_offsets_and_accepts_escaped_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(stream, "_plan_rows", OrderedDict())
    monkeypatch.setattr(stream, "_PLAN_ROW_LIMIT", 3)
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("start")
    for i in range(10):
        chat.tool("Bash", {"command": f"echo {i}"})
    chat.tool("ExitPlanMode", {"plan": "# plan"})
    custom_id = 'proxy"quoted'
    chat.rows[-2]["message"]["content"][0]["id"] = custom_id
    chat.rows[-1]["message"]["content"][0]["tool_use_id"] = custom_id
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    messages = stream.transcript_plan_messages(SID, **_read(path, store))
    assert [m.type for m in messages] == ["assistant", "user"]
    assert len(stream._plan_rows[path].offsets) == 1
    assert messages == stream.transcript_plan_messages(SID, **_read(path, store))


def test_gapped_page_preserves_its_model_fallback(tmp_path):
    from tests.test_claude_model_fallback import fallback

    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.parent = "ancient-missing"
    chat.user("hello")
    notice = fallback(parentUuid=chat.parent)
    chat.rows.append(notice)
    chat.parent = notice["uuid"]
    chat.say("yes")
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    page, _ = _chain_events(path, store)
    restored = stream.recover_claude_native_metadata(
        SID, page.messages, timestamps=page.timestamps, internal_events=page.internal_events,
        include_queued_prompts=False, path=path, index_store=store)
    assert [m.uuid for m in restored].count(notice["uuid"]) == 1
    assert notice["uuid"] in page.internal_events


def test_many_spills_share_two_files_and_bounded_disk(tmp_path):
    plain, spilling = _rings(tmp_path, max_events=300)
    disk = 0
    for seq in range(1, 6_000):
        event = _delta(seq, "x" * (seq % 700))
        plain.append(event)
        spilling.append(event)
        segments = spilling._buf._segments
        assert len(segments) <= 2
        disk = max(disk, sum(os.fstat(s.file.fileno()).st_size for s in segments))
    assert _wire([m for _, m in spilling._buf]) == _wire([m for _, m in plain._buf])
    # Retained events are about 0.1 MB; every event ever written is over 2 MB.
    assert 0 < disk < 600_000


def test_failed_write_to_a_shared_file_loses_nothing(tmp_path, monkeypatch):
    from cc_remote.wrapper import spill_deque

    plain, spilling = _rings(tmp_path)
    real, shared, failures = os.pwrite, [], []

    def flaky(fd, data, offset):
        if len(spilling._buf._segments) == 2:
            shared.append(offset)
            # Break three spills part way, after they wrote a few events.
            if len(failures) < 3 and len(shared) == 20 * (len(failures) + 1):
                failures.append(offset)
                raise OSError("disk full")
        return real(fd, bytes(data)[:97], offset)  # and force short writes

    monkeypatch.setattr(os, "pwrite", flaky)
    monkeypatch.setattr(spill_deque, "monotonic", lambda: float(seq))
    for seq in range(1, 390):
        event = _delta(seq, f"{seq}-" + "y" * 200)
        plain.append(event)
        spilling.append(event)
        assert spilling._buf.max_memory == 40_000
    assert len(failures) == 3 and shared[-1] > failures[-1]
    assert len(spilling._buf._segments) == 2 and spilling._buf._disk_count > 200
    assert _wire([m for _, m in spilling._buf]) == _wire([m for _, m in plain._buf])


@pytest.mark.asyncio
@pytest.mark.parametrize("before", [None, "older-turn"])
async def test_failed_large_page_never_replaces_the_browser_turns(tmp_path, monkeypatch, before):
    from cc_remote.wrapper import machine as machine_module
    from tests.test_multisession import _mk_machine

    path = tmp_path / f"{SID}.jsonl"
    path.write_text("{}\n" * 100)
    machine, _ = _mk_machine()
    monkeypatch.setattr(machine, "HISTORY_DIRECT_READ_BYTES", 10)
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: str(path))
    monkeypatch.setattr(machine_module, "transcript_path", lambda *_a, **_kw: str(path))
    monkeypatch.setattr(machine_module, "transcript_compact_history_page", lambda *_a, **_kw: None)
    history = await machine._build_history(SID, limit=4, before=before, detail="summary")
    assert history.authoritative is False and history.error
    assert "HISTORY_SOURCE_MAX_BYTES" not in history.error
    assert not history.turns


@pytest.mark.parametrize("tail", [
    "detached", "meta", "team", "old_hook", "no_index", "db_error",
    "main_meta", "main_team", "main_two_notes", "parallel_meta",
])
@pytest.mark.asyncio
async def test_paged_history_and_navigation_keep_the_active_conversation(tmp_path, monkeypatch, tail):
    from cc_remote.wrapper import machine as machine_module
    from tests.test_multisession import _mk_machine

    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    prompts = [f"prompt {n}" for n in range(1, 85)]
    for number, prompt in enumerate(prompts, 1):
        chat.user(prompt)
        if number == 10 and tail == "parallel_meta":
            from tests.test_claude_meta_tail import transcript

            # Both calls belong to one assistant message. Only one receipt
            # is an ancestor of the subsequent answer.
            parallel = transcript()[1:5]
            parallel[0]["parentUuid"] = chat.parent
            for row in parallel:
                row["sessionId"] = SID
            chat.rows.extend(parallel)
            chat.parent = parallel[-1]["uuid"]
        if number == 10 and tail.startswith("main_"):
            parent = chat.parent
            chat.say("old branch")
            chat.parent = parent
        if number == 78 and tail.startswith(("main_", "parallel_")):
            chat.tool("TaskCreate", {"subject": "current"})
        chat.say("reply")
    old = chat.rows[19]["uuid"]
    if tail == "meta":
        chat.add("user", {"role": "user", "content": "metadata"}, isMeta=True, parentUuid=old)
    elif tail == "team":
        chat.add("assistant", {"role": "assistant", "content": [
            {"type": "text", "text": "teammate"}]}, teamName="demo", parentUuid=old)
    elif tail in {"detached", "old_hook"}:
        chat.add("progress", parentUuid=old if tail == "old_hook" else None,
                 data={"type": "hook_progress", "hookEvent": "Stop"})
    elif tail == "main_team":
        chat.say("teammate only")
        chat.rows[-1]["teamName"] = "background"
    elif tail in {"main_meta", "main_two_notes", "parallel_meta"}:
        if tail == "main_two_notes":
            prompts.append("turn 85")
            chat.user(prompts[-1])
            chat.add("user", {"role": "user", "content": "first note"}, isMeta=True)
        chat.add("user", {"role": "user", "content": "source note"}, isMeta=True)
    path = chat.save()
    machine, transport = _mk_machine()
    monkeypatch.setattr(machine, "HISTORY_DIRECT_READ_BYTES", 10)
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)
    monkeypatch.setattr(machine_module, "transcript_path", lambda *_a, **_kw: path)
    machine._watch[SID] = dict(path=path, engine="claude", external=False, size=os.stat(path).st_size)
    if tail in {"no_index", "db_error"}:
        def unavailable(*args, **kwargs):
            if tail == "db_error":
                raise sqlite3.OperationalError("unable to open database file")
            return None

        monkeypatch.setattr(machine._history_index, "get_claude_compact_index", unavailable)
    head = await machine._build_requested_history(
        SID, before=None, limit=4, cwd=None, detail="summary")
    assert head.authoritative and not head.error
    assert [t.prompt for t in head.turns] == prompts[-4:]
    if tail.startswith(("main_", "parallel_")):
        assert "teammate only" not in head.model_dump_json()
        plan = stream.transcript_plan_messages(SID, **_read(path, machine._history_index))
        assert [m.type for m in plan] == ["assistant", "user"]
    await machine._handle_get_turn_navigation(GetTurnNavigation(
        session_id=SID, before=head.turns[0].id, revision=head.revision,
        client_id="browser", owner_id="demo", request_id="read", archive=True))
    frames = [f for f in transport.sent if f.type == "turn_navigation"]
    assert frames[-1].status == "complete"
    archive = [t for f in frames for t in f.archive_turns or []]
    assert [t.prompt for t in archive] == prompts
    assert len({t.id for t in archive}) == len(prompts)
