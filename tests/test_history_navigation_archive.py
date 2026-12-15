import asyncio
import json
import sqlite3

import pytest

from cc_remote.protocol import GetTurnNavigation, History, NavigationTurn, serialize
from cc_remote.wrapper import history_navigation
from cc_remote.wrapper.codex_history import CodexOfficialHistory
from cc_remote.wrapper.history_navigation import (
    HistoryNavigationUnavailable, archive_chunks, read_navigation_archive,
)
from tests.test_multisession import _mk_machine


@pytest.mark.asyncio
async def test_native_archive_preserves_steers_and_unclipped_text(tmp_path):
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b'{}\n')
    user = "完整问题" * 34_000
    reply = "完整答复" * 67_000
    items = [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": user}]},
        {"id": "answer-a", "type": "agentMessage", "phase": "final_answer", "text": reply},
        {"id": "user-b", "type": "userMessage", "clientId": "browser-steer",
         "content": [{"type": "text", "text": "第二问"}]},
        {"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "第二答"},
    ]
    conn = sqlite3.connect(tmp_path / "thread_history_1.sqlite")
    with conn:
        conn.executescript("""
            CREATE TABLE thread_history_projection_state(thread_id, next_rollout_byte_offset);
            CREATE TABLE thread_turns(thread_id, turn_id, rollout_ordinal, status,
                started_at, completed_at, duration_ms, first_user_item_id, final_agent_item_id);
            CREATE TABLE thread_items(thread_id, turn_id, item_id, rollout_ordinal, item_type, item_json);
            INSERT INTO thread_turns VALUES ('native', 'task', 0, 'completed', 100, 108, 8000, 'user-a', 'answer-b');
            INSERT INTO thread_history_projection_state VALUES ('native', 3);
        """)
        conn.executemany(
            "INSERT INTO thread_items VALUES ('native', 'task', ?, ?, ?, ?)",
            [(item["id"], i, item["type"], json.dumps(item)) for i, item in enumerate(items)],
        )
    conn.close()
    reader = CodexOfficialHistory(tool_result_max=1024)
    rows = await reader.navigation_archive("wire", "native", tmp_path, str(rollout))
    assert [turn.id for turn in rows] == ["user-a", "user-b"]
    assert rows[0].prompt == user and rows[0].blocks[0]["text"] == reply
    assert rows[1].clientMsgId == "browser-steer"
    assert rows[1].blocks[0]["text"] == "第二答"
    assert reader._locator("wire", "user-b").native_turn_id == "task"
    with rollout.open("ab") as stream:
        stream.write(b'{}\n')
    assert await reader.navigation_archive("wire", "native", tmp_path, str(rollout)) is None


@pytest.mark.asyncio
async def test_archive_sends_chronological_rows_with_one_complete_receipt(monkeypatch):
    machine, transport = _mk_machine()
    sid = "archive-session"
    revision = machine._history_revision(sid)
    reads = []

    async def read(sid, *, before, limit, **_kwargs):
        reads.append(before)
        turn_id = "old" if before else "new"
        return History(
            session_id=sid, revision=revision, detail="summary", before=before,
            has_more=before is None, oldest_id=turn_id,
            turns=[{"id": turn_id, "prompt": turn_id, "done": True}],
        )

    monkeypatch.setattr(machine, "_build_requested_history", read)
    cmd = GetTurnNavigation(session_id=sid, before="new", revision=revision,
                            client_id="browser", owner_id="account", request_id="read", archive=True)
    await machine._handle(cmd)
    frames = [frame for frame in transport.sent if frame.type == "turn_navigation"]
    assert reads == [None, "new"]
    assert [frame.status for frame in frames] == ["archive", "complete"]
    assert [row.id for row in frames[0].archive_turns] == ["old", "new"]
    assert frames[1].archive_total == 2
    assert all(frame.to == "browser" and frame.owner_id == "account" for frame in frames)
    assert '"archive":' not in serialize(cmd.model_copy(update={"archive": False}))


@pytest.mark.asyncio
async def test_archive_backpressure_waits_for_the_requesting_connection(monkeypatch):
    machine, transport = _mk_machine()
    sid = "archive-session"
    revision = machine._history_revision(sid)
    monkeypatch.setattr(history_navigation, "ARCHIVE_CHUNK_BYTES", 1)
    first_sent = asyncio.Event()
    original_send = transport.send

    async def send(frame):
        await original_send(frame)
        if frame.type == "turn_navigation" and frame.archive_wait:
            first_sent.set()

    async def read(*_args, **_kwargs):
        return History(session_id=sid, revision=revision, detail="summary", has_more=False,
                       turns=[{"id": "old"}, {"id": "new"}])

    monkeypatch.setattr(transport, "send", send)
    monkeypatch.setattr(machine, "_build_requested_history", read)
    cmd = GetTurnNavigation(session_id=sid, before="new", revision=revision,
                            client_id="browser", owner_id="account", route_id="socket",
                            request_id="read", archive=True)
    task = asyncio.create_task(machine._handle(cmd))
    try:
        await asyncio.wait_for(first_sent.wait(), 1)
        ack = cmd.model_copy(update={"archive_ack": 1})
        await machine._handle(ack.model_copy(update={"route_id": "different-socket"}))
        await machine._handle(ack.model_copy(update={"archive_ack": 2}))
        assert not task.done()
        await machine._handle(ack)
        await asyncio.wait_for(task, 1)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert [(frame.status, frame.archive_wait) for frame in transport.sent] == [
        ("archive", True), ("archive", False), ("complete", False),
    ]
    assert transport.sent[-1].archive_total == 2
    assert all(frame.route_id == "socket" for frame in transport.sent)


@pytest.mark.asyncio
async def test_archive_does_not_advertise_truncated_summary():
    async def read(before, _limit):
        return History(session_id="s", revision="r", detail="summary", before=before,
                       turns=[{"id": "a", "detailReasons": ["answer_truncated"]}])

    with pytest.raises(HistoryNavigationUnavailable):
        await read_navigation_archive("s", "r", read)


def test_archive_chunks_reject_duplicate_id():
    with pytest.raises(HistoryNavigationUnavailable):
        archive_chunks([NavigationTurn(id="duplicate"), NavigationTurn(id="duplicate")])
