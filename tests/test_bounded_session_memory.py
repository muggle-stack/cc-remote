"""A working session stays within its memory budget without losing history."""
from __future__ import annotations

from collections import OrderedDict
import os
import json
import uuid

import pytest

from cc_remote.protocol import Delta, StateEvent, UserMsg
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


def test_plan_refresh_reads_only_appended_records(tmp_path, monkeypatch):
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
    assert len(searched) == 2  # the two appended assistant rows
    assert len(second) == len(first) + 2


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
    for seq in range(1, 390):
        event = _delta(seq, f"{seq}-" + "y" * 200)
        plain.append(event)
        spilling.append(event)
        spilling._buf.max_memory = 40_000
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
