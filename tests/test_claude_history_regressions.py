"""Cross-reader regressions for Claude sessions.

Adapted from JetElves' cc-remote PR #322, test_bounded_session_memory.py
at 3d810c95. Exercise the SQLite window, including its temporary fallback,
without depending on the separate spill queue or in-memory plan cache.
"""
import json
import os
import sqlite3
import uuid

import pytest

from cc_remote.protocol import Delta, GetTurnNavigation, StateEvent, ToolUse
from cc_remote.wrapper import history_store, stream
from cc_remote.wrapper.claude_plans import ClaudePlanStore
from cc_remote.wrapper.history_store import HistoryIndexStore
from cc_remote.wrapper.ringbuffer import RingBuffer

SID = "11111111-2222-4333-8444-555555555555"
RECORD_MAX = 64 * 1024 * 1024


def _delta(seq: int, text: str) -> Delta:
    event = Delta(message_id=f"m{seq // 7}", text=text, channel="final")
    event.seq = seq
    return event


def test_skipping_an_oversize_event_does_not_evict_state():
    ring = RingBuffer(2, 2048)
    state = StateEvent(state="running")
    state.seq = 1
    ring.append(state)
    ring.append(_delta(2, "ok"))
    ring.append(_delta(3, "x" * 4096))
    assert ring.latest_state() == "running"
    assert ring.replay_from(2, cc_session_id=SID, state="idle")[-1].truncated
    ring.append(_delta(4, "next"))
    assert ring.latest_state() is None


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
    classify = history_store.row_facts

    def spy(row):
        if row["type"] == "assistant":
            searched.append(row["uuid"])
        return classify(row)

    monkeypatch.setattr(history_store, "row_facts", spy)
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
    assert stream.transcript_compact_history_page(
        SID, limit=1, include_uncompacted=True, **_read(path, store))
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
    # Checking the old prefix is intentional. Only new rows may be
    # reclassified or materialized as JSON after this append.
    offsets = []
    scan, read = history_store.index_line, stream._read_plan_record

    def scanned(source, *args):
        offsets.append(source.tell())
        return scan(source, *args)

    def restored(source, metadata):
        offsets.append(metadata["source_offset"])
        return read(source, metadata)

    monkeypatch.setattr(history_store, "index_line", scanned)
    monkeypatch.setattr(stream, "_read_plan_record", restored)
    messages = stream.transcript_plan_messages(SID, **_read(path, store))
    assert [m.type for m in messages] == ["assistant", "user"]
    assert len(offsets) == 4 and min(offsets) == frontier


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
        store._save(db, SID, {"source": source, "projection_version": 1})
    async with machine._claude_plan_lock:
        await machine._recover_claude_plan(SID, refresh=refresh)
    assert store.get(SID).document == "# retained"
    assert store.source(SID) == [*source, stat.st_dev, stat.st_ctime_ns]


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
    assert store.source(SID) == [*source, stat.st_dev, stat.st_ctime_ns]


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
    assert marker.encode() not in store.path.read_bytes()
    # Exceeding the per-source limit invalidates this source alone.
    monkeypatch.setattr(stream, "_MAX_TRANSCRIPT_CHAIN_ENTRIES", 10)
    assert stream.transcript_plan_messages(SID, **_read(path, HistoryIndexStore(tmp_path / "cold"))) is None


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
    store = HistoryIndexStore(tmp_path / "index")
    small = _Transcript(tmp_path / "small.jsonl")
    small.user("small")
    small.tool("TaskCreate", {"subject": "keep"})
    path = small.save()
    assert stream.transcript_plan_messages(SID, **_read(path, store))
    monkeypatch.setattr(stream, "_MAX_TRANSCRIPT_CHAIN_ENTRIES", 5)
    big = _Transcript(tmp_path / "big.jsonl")
    big.user("large")
    for n in range(10):
        big.tool("TaskCreate", {"subject": f"task {n}"})
    assert stream.transcript_plan_messages(SID, **_read(big.save(), store)) is None
    monkeypatch.setattr(history_store, "index_line", lambda *_: pytest.fail("lost warm index"))
    assert len(stream.transcript_plan_messages(SID, **_read(path, store))) == 2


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
@pytest.mark.parametrize("projection", [None, 1])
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


@pytest.mark.asyncio
@pytest.mark.parametrize("narrated", [False, True])
async def test_large_parallel_batch_keeps_nested_split_in_detail_and_plan(tmp_path, monkeypatch, narrated):
    from cc_remote.protocol import GetTurnDetail
    from cc_remote.wrapper import machine as machine_module
    from tests.test_multisession import _mk_machine

    machine, _ = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("earlier")
    chat.tool("Read", {"file_path": "large"}, _image(machine.HISTORY_DIRECT_READ_BYTES))
    chat.tool("ExitPlanMode", {"plan": "# checklist"})
    chat.say("earlier reply")
    rows = _narrated_split_tools() if narrated else _three_split_tools()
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
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("unavailable index")

    monkeypatch.setattr(store, "read_claude_window", unavailable)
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


def test_plan_cache_accepts_escaped_receipt(tmp_path, monkeypatch):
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
    monkeypatch.setattr(history_store, "index_line", lambda *_: pytest.fail("rescanned source"))
    assert messages[-1].message["content"][0]["tool_use_id"] == custom_id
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
    if tail == "no_index":
        machine._history_index = None
    elif tail == "db_error":
        def unavailable(*args, **kwargs):
            raise sqlite3.OperationalError("unable to open database file")

        monkeypatch.setattr(machine._history_index, "read_claude_window", unavailable)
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


def _interleaved_rows(case):
    from tests.test_claude_meta_tail import transcript

    human, a, b, rb, ra, *tail = transcript()
    b["parentUuid"] = "result-a"
    b["message"]["content"][0].update(name="TaskCreate", input={"subject": "inspect"})
    rb.update(toolUseResult={"task": {"id": "17"}}, sourceToolAssistantUUID="call-b")
    ra["sourceToolAssistantUUID"] = "call-a"
    if case == "other_message":
        b["message"]["id"] = "elsewhere"
    elif case == "team":
        b["teamName"] = "workers"
    elif case == "sidechain":
        b["isSidechain"] = True
    elif case == "wrong_source":
        ra["sourceToolAssistantUUID"] = "unrelated"
    elif case == "wrong_receipt":
        rb["sourceToolAssistantUUID"] = "call-a"
    elif case == "ambiguous":
        a["message"]["content"].append({
            "type": "tool_use", "name": "Read", "id": "pending", "input": {}})
    elif case == "late":
        return [human, a, ra, tail[0], b, rb, *tail[1:]]
    elif case == "duplicate":
        return [human, a, ra, {**ra, "uuid": "duplicate-a"}, b, rb, *tail]
    elif case == "missing_server":
        a["message"]["content"].append({
            "type": "server_tool_use", "name": "web_search", "id": "srv", "input": {}})
    elif case == "inline_server":
        a["message"]["content"].extend([
            {"type": "server_tool_use", "name": "web_search", "id": "srv", "input": {}},
            {"type": "web_search_tool_result", "tool_use_id": "srv", "content": []}])
    rows = [human, a, ra, b, rb, *tail]
    if case == "through_receipt":
        # Only A's reply is on the selected spine. B's receipt links to it,
        # and a further off-spine block must be reachable through B's reply.
        from tests.test_claude_queued_prompt_history import record
        c = record("call-c", "result-b", "assistant", [
            dict(type="tool_use", id="call-c", name="Read", input={})], 4)
        c["message"]["id"] = a["message"]["id"]
        rc = record("result-c", "call-c", "user", [
            dict(type="tool_result", tool_use_id="call-c", content="C")], 4)
        rows[5:5] = [c, rc]
    return rows


@pytest.mark.parametrize("case", [
    "valid", "through_receipt", "other_message", "team", "sidechain",
    "wrong_source", "wrong_receipt", "ambiguous", "late",
    "duplicate", "missing_server", "inline_server",
])
def test_split_calls_can_cross_only_proven_receipts(tmp_path, case):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.rows = _interleaved_rows(case)
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    page, _ = _chain_events(path, store)
    valid = case in {"valid", "through_receipt", "inline_server"}
    expected = [r["uuid"] for r in chat.rows
                if valid or r["uuid"] not in {"call-b", "result-b", "duplicate-a"}]
    assert [m.uuid for m in page.messages] == expected
    plan = stream.transcript_plan_messages(SID, **_read(path, store))
    assert [m.uuid for m in plan] == (["call-b", "result-b"] if valid else [])


@pytest.mark.asyncio
async def test_interleaved_task_survives_paged_detail_and_recovery(tmp_path, monkeypatch):
    from cc_remote.protocol import GetTurnDetail
    from cc_remote.wrapper import machine as machine_module
    from tests.test_multisession import _mk_machine

    machine, _ = _mk_machine()
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("first")
    chat.say("a" * machine.HISTORY_DIRECT_READ_BYTES)
    rows = _interleaved_rows("valid")
    rows[0]["parentUuid"] = chat.parent
    chat.rows.extend(rows)
    path = chat.save()
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)
    monkeypatch.setattr(machine_module, "transcript_path", lambda *_a, **_kw: path)
    machine._watch[SID] = dict(path=path, engine="claude", external=False, size=os.stat(path).st_size)
    head = await machine._build_requested_history(
        SID, before=None, limit=2, cwd=None, detail="summary")
    assert head.authoritative and head.has_more
    turn, latest = head.turns
    assert turn.prompt == "draw the diagram" and latest.prompt == "Explain this image"
    detail = await machine._handle_get_turn_detail(GetTurnDetail(
        session_id=SID, turn_id=turn.id, revision=head.revision, client_id="browser"))
    assert detail.authoritative and not detail.error
    for kind in ("tool_use", "tool_result"):
        assert [e["tool_use_id"] for e in detail.events if e["type"] == kind] == ["call-a", "call-b"]
    async with machine._claude_plan_lock:
        await machine._recover_claude_plan(SID, refresh=True)
    with machine._claude_plans._db() as db:
        assert machine._claude_plans._load(db, SID)["tasks"]["17"]["step"] == "inspect"


@pytest.mark.asyncio
async def test_legacy_plan_waits_for_live_call_without_repeated_reads(tmp_path, monkeypatch):
    from cc_remote.wrapper import machine as machine_module
    from tests.test_multisession import _mk_machine

    machine, _ = _mk_machine()
    store = machine._claude_plans
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("start")
    path = chat.save()
    stat = os.stat(path)
    source = [path, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_dev, stat.st_ctime_ns]
    store.observe(SID, ToolUse(message_id="live", tool_use_id="toolu_00001", tool="ExitPlanMode",
                               input={"plan": "# latest"}))
    with store._db() as db:
        data = store._load(db, SID)
        data.update(projection_version=1, source=source)
        store._save(db, SID, data)
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)
    reads = []
    project = machine_module.transcript_plan_projection

    def count(*args, **kwargs):
        reads.append(kwargs["snapshot_size"])
        return project(*args, **kwargs)

    monkeypatch.setattr(machine_module, "transcript_plan_projection", count)
    async with machine._claude_plan_lock:
        for refresh in (False, True):
            await machine._recover_claude_plan(SID, refresh=refresh)
            assert store.get(SID).document == "# latest"
            assert store.get(SID).phase == "pending"
        assert reads == [stat.st_size]
        chat.tool("ExitPlanMode", {"plan": "# latest"})
        chat.save()
        await machine._recover_claude_plan(SID, refresh=True)
        await machine._recover_claude_plan(SID, refresh=True)
        assert store.get(SID).phase == "approved"
        assert reads == [stat.st_size, os.stat(path).st_size]


def test_team_migration_needs_exclusive_evidence(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("main")
    chat.tool("ExitPlanMode", {"plan": "# original"})
    chat.tool("ExitPlanMode", {"plan": "# team"})
    for row in chat.rows[-2:]:
        row["teamName"] = "workers"
    chat.rows[-2]["message"]["content"][0]["id"] = "toolu_00001"
    chat.rows[-1]["message"]["content"][0]["tool_use_id"] = "toolu_00001"
    result = stream.transcript_plan_projection(
        SID, legacy_calls={"toolu_00001", "absent"}, **_read(chat.save(), HistoryIndexStore(tmp_path)))
    assert result is not None and not result[1]
    assert [row.uuid for row in result[0]] == [row["uuid"] for row in chat.rows[1:3]]
