import asyncio
import base64
import json
import sqlite3
from contextlib import closing

import pytest

from cc_remote.media_upload import MEDIA_PROMPT_MARKER
from cc_remote.protocol import (
    GetDiff, GetHistoryImage, GetTurnDetail, GetTurnNavigation, History, NavigationTurn, serialize,
)
from cc_remote.wrapper import codex_detail_pages, codex_history, codex_stream, history_navigation, rollout_io
from cc_remote.wrapper.codex_history import CodexOfficialHistory
from cc_remote.wrapper.codex_rpc import CodexRpcRejected
from cc_remote.wrapper.history_navigation import (
    HistoryNavigation, HistoryNavigationUnavailable, archive_chunks, read_navigation_archive,
)
from cc_remote.wrapper.history_store import HistoryIndexStore
from cc_remote.wrapper.turn_changes import project_turn_changes
from tests.test_codex_generated_images import _image, _item, _rows
from tests.test_history_turn_changes import _patch, _record
from tests.test_multisession import _mk_ctx, _mk_machine


@pytest.mark.asyncio
async def test_idle_native_warm_only_runs_for_recently_opened_archives():
    navigation = HistoryNavigation()
    built = []

    async def build():
        built.append("archive")

    navigation.warm_native("session", "rev", build)
    await navigation.wait_native_warm("session", "rev")
    assert built == []

    navigation.note_native_archive("session")
    navigation.warm_native("session", "rev", build)
    navigation.warm_native("session", "rev", build)
    await navigation.wait_native_warm("session", "rev")
    assert built == ["archive"]
    await navigation.close()


def _write_native_history(rollout, items):
    with closing(sqlite3.connect(rollout.parent / "thread_history_1.sqlite")) as conn, conn:
        conn.executescript("""
            CREATE TABLE thread_history_projection_state(thread_id, next_rollout_byte_offset);
            CREATE TABLE thread_turns(thread_id, turn_id, rollout_ordinal, status,
                started_at, completed_at, duration_ms, first_user_item_id, final_agent_item_id);
            CREATE TABLE thread_items(thread_id, turn_id, item_id, rollout_ordinal, item_type, item_json);
            INSERT INTO thread_turns VALUES ('native', 'task', 0, 'completed', 100, 108, 8000, 'user-a', 'answer-b');
        """)
        conn.execute("INSERT INTO thread_history_projection_state VALUES ('native', ?)", (rollout.stat().st_size,))
        conn.executemany(
            "INSERT INTO thread_items VALUES ('native', 'task', ?, ?, ?, ?)",
            [(item["id"], i, item["type"], json.dumps(item)) for i, item in enumerate(items)],
        )


@pytest.mark.asyncio
async def test_navigation_cache_survives_eviction_but_not_a_cwd_move(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CC_REMOTE_CODEX_PROFILES_JSON", "")
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b'{}\n')
    _write_native_history(rollout, [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "Question"}]},
        {"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "Answer"},
    ])
    machine, _ = _mk_machine()
    sid = "native"
    ctx = _mk_ctx(sid, sid)
    ctx.engine = "codex"
    ctx.cwd = "/original"
    machine.sessions[sid] = ctx
    machine._watch[sid] = {"engine": "codex"}
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda _: str(rollout))
    monkeypatch.setattr(machine, "_codex_resume_cwd_for_wire", lambda _: "/original")
    reads = []
    read = codex_history.read_codex_navigation

    def count_read(*args, **kwargs):
        reads.append(args[1])
        return read(*args, **kwargs)

    monkeypatch.setattr(codex_history, "read_codex_navigation", count_read)
    original = await machine._codex_complete_navigation(sid)
    assert original and reads == [sid]
    del machine.sessions[sid]
    assert await machine._codex_complete_navigation(sid) == original
    assert reads == [sid]

    # A persisted move can precede the next catalog update. Use the same
    # directory as resume, even when an older watch still has a cwd.
    machine._watch[sid]["cwd"] = "/original"
    machine._codex_controls.set_cwd_override(sid, "/moved")
    assert await machine._codex_complete_navigation(sid) == original
    assert reads == [sid, sid]
    ctx.cwd = "/moved"
    machine.sessions[sid] = ctx
    assert await machine._codex_complete_navigation(sid) == original
    assert reads == [sid, sid]
    await machine._codex_history.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("image_count", [0, 1])
async def test_archive_video_samples_are_not_user_images(tmp_path, monkeypatch, image_count):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CC_REMOTE_CODEX_PROFILES_JSON", "")
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b'{}\n')
    identifier = "e" * 32
    prompt = f"Video{MEDIA_PROMPT_MARKER}{identifier}\noriginal-images:{image_count}\nPrivate instructions"
    _write_native_history(rollout, [
        {"id": "user-a", "type": "userMessage", "content": [
            {"type": "text", "text": prompt}, {"type": "image", "url": "video-sample"},
            {"type": "localImage", "path": "second-sample"},
        ]},
        {"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "Answer"},
    ])
    machine, _ = _mk_machine()
    sid = "native"
    machine._watch[sid] = {"engine": "codex", "cwd": "/repo"}
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda _: str(rollout))
    file = {"filename": "recording.mp4", "media_id": identifier, "media_type": "video/mp4"}
    monkeypatch.setattr(machine._artifacts.media, "history_files", lambda *_: [file])
    for _ in range(2):
        row, = await machine._codex_complete_navigation(sid)
        await machine._decorate_chat_media_records(sid, [row], ())
        assert row.prompt == "Video" and row.files == [file]
        assert ("image_deferred" in row.detailReasons) == bool(image_count)
        assert row.detailEventCount == image_count
    await machine._codex_history.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [False, True])
async def test_native_archive_only_counts_public_process(tmp_path, tool):
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b"{}\n")
    items = [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "Hello"}]},
        {"id": "internal", "type": "reasoning", "summary": [], "content": []},
        {"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "Hi"},
    ]
    if tool:
        items.insert(2, {"id": "command", "type": "commandExecution", "status": "completed"})
    _write_native_history(rollout, items)
    store = HistoryIndexStore(tmp_path / "state")
    for _ in range(2):
        reader = CodexOfficialHistory(tool_result_max=1024)
        row, = await reader.navigation_archive(
            "wire", "native", tmp_path, str(rollout), store=store, cache_inputs=lambda: ((), {}),
        )
        assert row.blocks[0]["text"] == "Hi"
        assert row.processDetailState == ("present" if tool else "none")
        assert ("process" in row.detailReasons) is tool
        assert row.detailEventCount == int(tool)


@pytest.mark.asyncio
@pytest.mark.parametrize("timed", [False, True])
async def test_steer_clocks_match_across_live_page_detail_and_archive(tmp_path, timed):
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b"{}\n")
    items = [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "Start"}]},
        {"id": "user-b", "type": "userMessage", "content": [{"type": "text", "text": "Continue"}]},
        {"id": "command", "type": "commandExecution", "command": "pwd", "status": "completed",
         "cwd": "/project", "exitCode": 0, "aggregatedOutput": "/project"},
        {"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "Done"},
    ]
    _write_native_history(rollout, items)
    if timed:
        with closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite")) as conn, conn:
            conn.execute("ALTER TABLE thread_items ADD COLUMN created_at_ms INTEGER")
            conn.execute("ALTER TABLE thread_items ADD COLUMN started_at_ms INTEGER")
            conn.execute("UPDATE thread_items SET created_at_ms=104125 WHERE item_id='user-b'")
            conn.execute("UPDATE thread_items SET started_at_ms=106375 WHERE item_id='command'")
            conn.execute("INSERT INTO thread_items VALUES "
                         "('other', 'task', 'user-b', 1, 'userMessage', '{}', 107999, NULL)")

    async def rpc(method, params, cwd=None):
        if method == "thread/items/list":
            return {"data": [
                {"turnId": "task", "item": item, "startedAtMs": stamp}
                for item, stamp in zip(items, [100000, 104125, 106375, 107000])
            ], "nextCursor": None}
        return {"data": [{"id": "task", "items": items, "itemsView": params["itemsView"],
                          "status": "inProgress", "startedAt": 100}], "nextCursor": None}

    reader = CodexOfficialHistory(1024, rpc=rpc, timing_source=lambda sid: (tmp_path, "native"))
    page = await reader.summary_page("wire", before=None, limit=1,
                                     active_turn_ids={"task"}, include_live_detail=True)
    first, second = page.turns
    assert first["ts"] == 100000 and first["done"] and not second["done"]
    assert second.get("ts") == (104125 if timed else None)
    tool = next(b for b in second["blocks"] if b["kind"] == "tool")
    assert tool.get("activityTs") == (106375 if timed else None)
    detail = await reader.turn_events("wire", "user-b")
    assert detail[0]["ts"] == 104.125
    assert next(e["ts"] for e in detail if e["type"] == "tool_use") == 106.375
    _, archived = await reader.navigation_archive("wire", "native", tmp_path, str(rollout))
    assert archived.ts == second.get("ts")


@pytest.mark.asyncio
async def test_codex_unopened_questions_survive_archive_cache_and_steer(tmp_path):
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b"{}\n")
    ask = {"type": "mcpToolCall", "id": "call", "tool": "ask_user", "server": "cc_remote_ask",
           "arguments": {"question": "Format?", "options": ["PDF", "Markdown"]}, "status": "completed",
           "result": {"content": [{"type": "text", "text": "Markdown"}], "_meta": {"hidden": 1}}}
    items = [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "export"}]},
        {**ask, "id": "private", "arguments": {"secret": True, "question": "hidden"}},
        {**ask, "id": "other", "server": "another-server"},
        ask,
        {"id": "message", "type": "agentMessage", "phase": "commentary", "text": "Reading files"},
        {"id": "two", "type": "userMessage", "content": [{"type": "text", "text": "continue"}]},
        {"id": "question", "type": "agentMessage", "phase": "final_answer", "text": "Style?",
         "delivery": "async", "questions": [{"title": "Style?", "options": ["Dark", "Light"]}]},
        {"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "Ready"},
    ]
    _write_native_history(rollout, items)
    store = HistoryIndexStore(tmp_path / "state")
    for _ in range(2):
        reader = CodexOfficialHistory(tool_result_max=1024)
        first, second = await reader.navigation_archive(
            "wire", "native", tmp_path, str(rollout), store=store, cache_inputs=lambda: ((), {}),
        )
        entry, = first.claudeQuestions
        assert entry.questions == ["Format?"] and entry.reply == "Markdown"
        assert first.claudeLastCommentary == "Reading files"
        assert "hidden" not in first.model_dump_json()
        assert not second.claudeQuestions
        assert second.blocks[0]["questions"][0]["title"] == "Style?"
        assert second.blocks[-1]["text"] == "Ready"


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
    _write_native_history(rollout, items)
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
async def test_native_archive_public_summary_follows_its_own_steer(tmp_path):
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b"{}\n")
    _write_native_history(rollout, [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "First"}]},
        {"id": "private", "type": "reasoning", "summary": ["   "], "content": ["PRIVATE"]},
        {"id": "user-b", "type": "userMessage", "content": [{"type": "text", "text": "Second"}]},
        {"id": "public", "type": "reasoning", "summary": ["Public summary"], "content": ["PRIVATE"]},
        {"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "After"},
    ])
    reader = CodexOfficialHistory(tool_result_max=1024)
    try:
        first, second = await reader.navigation_archive("wire", "native", tmp_path, str(rollout))
        assert first.processDetailState == "none"
        assert second.processDetailState == "present" and second.detailReasons == ["process"]
        assert "Public summary" not in second.model_dump_json() and "PRIVATE" not in str((first, second))
    finally:
        await reader.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("work_first", [True, False])
async def test_navigation_receipt_uses_native_opener_even_when_filtered(tmp_path, work_first):
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b"{}\n")
    work = {"type": "commandExecution", "id": "hidden"}
    output = {"type": "functionCallOutput", "id": "callback", "namespace": "cc_remote_tasks",
              "name": "task_result", "output": json.dumps({
                  "task_id": "01a278b6-dccb-7850-85bc-b71422c5af79", "state": "completed"})}
    _write_native_history(rollout, [
        *([work, output] if work_first else [output, work]),
        {"id": "answer-b", "type": "agentMessage", "text": "Result", "phase": "final_answer"},
    ])
    with closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite")) as conn, conn:
        conn.execute("UPDATE thread_turns SET first_user_item_id=NULL")
    reader = CodexOfficialHistory(tool_result_max=1024)
    try:
        turn, = await reader.navigation_archive("wire", "native", tmp_path, str(rollout))
        assert not turn.prompt
        assert turn.blocks[0]["input"] == {"task_origin": "in_turn" if work_first else "callback"}
    finally:
        await reader.close()


@pytest.mark.asyncio
async def test_native_archive_keeps_task_receipts_between_complete_answers(tmp_path):
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b"{}\n")

    def receipt(item_id, state, *, namespace="cc_remote_tasks"):
        return {
            "type": "functionCallOutput", "id": item_id,
            "namespace": namespace, "name": "task_result",
            "output": json.dumps({
                "task_id": "01a278b6-dccb-7850-85bc-b71422c5af79",
                "state": state, "title": "Verify archive", "output": "PRIVATE_TASK_OUTPUT",
            }),
        }

    _write_native_history(rollout, [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "Inspect"}]},
        {"id": "answer-a", "type": "agentMessage", "phase": "final_answer", "text": "Before"},
        receipt("running", "running"),
        receipt("completed", "completed"),
        receipt("foreign", "completed", namespace="other"),
        receipt("failed", "failed"),
        {"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "After"},
    ])
    reader = CodexOfficialHistory(tool_result_max=1024)
    try:
        turn, = await reader.navigation_archive("wire", "native", tmp_path, str(rollout))
        assert [block.get("message_id") or block.get("item_id") for block in turn.blocks] == [
            "answer-a", "completed", "failed", "answer-b",
        ]
        assert [block["status"] for block in turn.blocks[1:3]] == ["succeeded", "failed"]
        assert "PRIVATE_TASK_OUTPUT" not in turn.model_dump_json()
        assert "PRIVATE_TASK_OUTPUT" not in json.dumps(reader.summary_events("wire", turn.id))
    finally:
        await reader.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("indexed", [False, True])
async def test_native_archive_recovers_goal_objective_without_duplicating_resume(tmp_path, indexed):
    rollout = tmp_path / "session.jsonl"
    goal = {"threadId": "native", "objective": "核对回归结果", "status": "active",
            "tokensUsed": 0, "timeUsedSeconds": 0, "createdAt": 1, "updatedAt": 1}

    def encode(*rows):
        return b"".join((json.dumps(row) + "\n").encode() for row in rows)

    goal_start = encode(_record("thread_goal_updated", goal=goal))
    first = encode(
        _record("task_started", turn_id="task"),
        _record("task_complete", turn_id="task"),
        _record("thread_goal_updated", goal={**goal, "tokensUsed": 15, "updatedAt": 2}),
    )
    resumed = encode(
        _record("task_started", turn_id="resumed"),
        _record("task_complete", turn_id="resumed"),
    )
    padding = encode({"type": "compacted", "payload": {"message": "x" * 5000}})
    rollout.write_bytes(goal_start + first + resumed + padding)
    goal_reply = {"id": "answer-b", "type": "agentMessage",
                  "phase": "final_answer", "text": "已完成核对"}
    _write_native_history(rollout, [goal_reply])
    next_reply = {"id": "resumed-answer", "type": "agentMessage",
                  "phase": "final_answer", "text": "续行完成"}
    with closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite")) as conn, conn:
        conn.execute("UPDATE thread_turns SET first_user_item_id=NULL")
        conn.execute(
            "INSERT INTO thread_turns VALUES "
            "('native', 'resumed', 1, 'completed', 110, 120, 10000, NULL, 'resumed-answer')"
        )
        conn.execute("INSERT INTO thread_items VALUES ('native', 'resumed', ?, 1, 'agentMessage', ?)",
                     (next_reply["id"], json.dumps(next_reply)))
        if indexed:
            conn.execute("ALTER TABLE thread_turns ADD COLUMN rollout_byte_offset")
            conn.executemany("UPDATE thread_turns SET rollout_byte_offset=? WHERE turn_id=?", [
                (len(goal_start), "task"), (len(goal_start + first), "resumed"),
            ])

    calls = []

    async def recover_users(sid, native_ids):
        calls.append((sid, native_ids))
        return codex_stream.codex_history_turn_users(
            str(rollout), native_ids, max_scan_bytes=1024 if indexed else 10_000,
        ).users

    async def rpc(method, params, cwd=None):
        assert method == "thread/items/list" and params["turnId"] == "task"
        return {"data": [{"turnId": "task", "item": goal_reply}]}

    reader = CodexOfficialHistory(1024, rpc=rpc, recover_users=recover_users)
    archive = await reader.navigation_archive("wire", "native", tmp_path, str(rollout))
    assert calls == [("wire", ("task", "resumed"))]
    assert [(row.id, row.prompt, row.blocks[-1]["text"]) for row in archive] == [
        ("task", goal["objective"], "已完成核对"),
        ("resumed", "", "续行完成"),
    ]
    assert reader.summary_events("wire", "task")[0]["prompt"] == goal["objective"]
    detail = await reader.turn_events("wire", "task")
    assert detail[0]["prompt"] == goal["objective"]
    assert reader.rollout_fallback("wire", "task").segment_index == 0
    assert reader.archive_location("wire", "task").user_count == 0
    await reader.navigation_archive("wire", "native", tmp_path, str(rollout))
    assert calls[-1] == ("wire", ("resumed",))
    await reader.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unsupported", "incompatible", "empty", "evicted", "envelope-only"])
async def test_native_archive_expands_exact_old_steers_without_item_pages(tmp_path, monkeypatch, mode):
    rollout = tmp_path / "session.jsonl"

    def user(item_id, prompt):
        return {"id": item_id, "type": "userMessage",
                "content": [{"type": "text", "text": prompt}]}

    def answer(item_id, text):
        return {"id": item_id, "type": "agentMessage", "phase": "final_answer", "text": text}

    def encode(*rows):
        return b"".join((json.dumps(row) + "\n").encode() for row in rows)

    header = encode({"type": "session_meta", "payload": {"id": "native", "cwd": "/repo"}})
    older = encode(
        _record("task_started", turn_id="task"),
        _record("user_message", message="first"),
        _patch("first-edit", "A", "B"),
        _record("user_message", message="steer"),
        _patch("steer-edit", "B", "C"),
        _record("task_complete", turn_id="task"),
    )
    latest = encode(
        _record("task_started", turn_id="new-task"),
        _record("user_message", message="latest"),
        _patch("new-edit", "C", "D"),
        _record("task_complete", turn_id="new-task"),
    )
    rollout.write_bytes(header + older + latest)
    _write_native_history(rollout, [
        user("user-a", "first"), answer("answer-a", "first answer"),
        user("user-b", "steer"), answer("answer-b", "second answer"),
    ])
    with closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite")) as conn, conn:
        conn.execute(
            "INSERT INTO thread_turns VALUES "
            "('native', 'new-task', 1, 'completed', 110, 120, 10000, 'new-user', 'new-answer')"
        )
        conn.executemany(
            "INSERT INTO thread_items VALUES ('native', 'new-task', ?, ?, ?, ?)",
            [(item["id"], index, item["type"], json.dumps(item)) for index, item in enumerate(
                [user("new-user", "latest"), answer("new-answer", "latest answer")], start=4)],
        )
        if mode != "unsupported":
            conn.execute("ALTER TABLE thread_turns ADD COLUMN rollout_byte_offset")
            conn.execute("ALTER TABLE thread_turns ADD COLUMN rollout_end_byte_offset")
            conn.execute(
                "UPDATE thread_turns SET rollout_byte_offset=?, rollout_end_byte_offset=? WHERE turn_id='task'",
                (len(header), len(header + older)),
            )

    calls = []

    async def rpc(method, params, cwd=None):
        calls.append(method)
        assert method == "thread/items/list" and params["turnId"] == "task"
        if mode == "unsupported":
            raise CodexRpcRejected("method not found", code=-32601)
        if mode == "empty":
            return {"data": []}
        if mode == "envelope-only":
            return {"data": [
                {"turnId": "task", "item": user("user-a", "first")},
                {"turnId": "task", "item": user("user-b", "steer")},
            ]}
        return {"data": [{"turnId": "new-task", "item": user("new-user", "latest")}]}

    reader = CodexOfficialHistory(1024, rpc=rpc)
    archive = await reader.navigation_archive("native", "native", tmp_path, str(rollout))
    assert [row.id for row in archive] == ["user-a", "user-b", "new-user"]
    if mode == "evicted":
        await reader.close()
        reader = CodexOfficialHistory(1024, rpc=rpc)
        # Simulate a much larger live tail which has not reached the native
        # database. An old archived steer still has a direct source location.
        with rollout.open("ab") as stream:
            stream.write(encode({"type": "compacted", "payload": {"message": "x" * 50_000}}) * 30)

    if mode != "unsupported":
        boundaries = codex_detail_pages._history_boundary_records

        def bounded(path, **kwargs):
            assert kwargs["end_offset"] == len(header + older)
            assert kwargs["max_scan_bytes"] == len(older) + 1
            return boundaries(path, **kwargs)

        monkeypatch.setattr(codex_detail_pages, "_history_boundary_records", bounded)
        monkeypatch.setattr(
            codex_stream, "_codex_history_record_window",
            lambda *_args, **_kwargs: pytest.fail("scanned unrelated rollout bytes for images"),
        )

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CC_REMOTE_CODEX_PROFILES_JSON", "")
    machine, _ = _mk_machine()
    machine.cfg.codex_history_window_max_bytes = 1024 * 1024
    machine._codex_history = reader
    machine._watch["native"] = {"engine": "codex", "cwd": "/repo"}
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda _sid: str(rollout))

    async def already_watching(_sid):
        pass

    monkeypatch.setattr(machine, "_watch_session", already_watching)
    for visible, prompt, expected in (
        ("user-a", "first", "first-edit"), ("user-b", "steer", "steer-edit"),
    ):
        detail = await machine._handle(GetTurnDetail(
            session_id="native", turn_id=visible, revision=machine._history_revision("native"),
            client_id="browser",
        ))
        assert detail.authoritative and detail.error is None
        assert [event["msg_id"] for event in detail.events if event["type"] == "user_msg"] == [visible]
        assert [event["prompt"] for event in detail.events if event["type"] == "user_msg"] == [prompt]
        assert {event["tool_use_id"] for event in detail.events if event["type"] == "tool_use"} == {expected}
    assert calls == ([] if mode == "evicted" else ["thread/items/list"] * 2)
    await reader.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("oversized", [False, True])
async def test_native_archive_keeps_generated_images_on_their_visible_segment(tmp_path, monkeypatch, oversized):
    raw, encoded = _image()
    rollout = tmp_path / "session.jsonl"
    records = _rows(encoded)
    for row in records:
        if row["payload"].get("turn_id") == "native-1":
            row["payload"]["turn_id"] = "task"
    rollout.write_text("".join(json.dumps(row) + "\n" for row in records))
    saved = tmp_path / "generated.png"
    saved.write_bytes(raw)
    image = _item(encoded, id="raw-image-call", savedPath=str(saved))
    if oversized:
        monkeypatch.setattr(codex_history, "_NAVIGATION_IMAGE_ITEM_BYTES", 512)
        image["result"] = "A" * 4096
    _write_native_history(rollout, [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "draw"}]},
        image,
        {"id": "user-b", "type": "userMessage", "content": [{"type": "text", "text": "next"}]},
        {"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "done"},
    ])
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CC_REMOTE_CODEX_PROFILES_JSON", "")
    machine, transport = _mk_machine()
    sid = "native"
    machine._watch[sid] = {"engine": "codex", "cwd": str(tmp_path)}
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda _sid: str(rollout))

    async def already_watching(_sid):
        pass

    monkeypatch.setattr(machine, "_watch_session", already_watching)
    revision = machine._history_revision(sid)
    await machine._handle(GetTurnNavigation(
        session_id=sid, before="user-b", revision=revision,
        client_id="browser", request_id="images", archive=True,
    ))
    chunk, done = transport.sent
    assert chunk.status == "archive" and done.status == "complete"
    assert encoded not in serialize(chunk)
    first, second = chunk.archive_turns
    assert (first.id, second.id) == ("user-a", "user-b")
    generated, = [block for block in first.blocks if block.get("tool") == "image_generation"]
    assert all(block.get("tool") != "image_generation" for block in second.blocks)
    assert generated["input"]["file_path"] == str(saved)
    if oversized:
        assert "history_image" not in generated["input"]
        return
    ref = generated["input"]["history_image"]
    # A browser can reopen the archive after this reader evicts its locators.
    machine._codex_history.invalidate_thread(sid)
    for variant in ("thumbnail", "full"):
        receipt = await machine._handle(GetHistoryImage(
            session_id=sid, turn_id=first.id, image_id=ref["image_id"], variant=variant,
            revision=revision, client_id="browser", request_id=variant,
        ))
        assert receipt.error is None and receipt.data
        if variant == "full":
            assert base64.b64decode(receipt.data) == raw


@pytest.mark.asyncio
@pytest.mark.parametrize("second_source", ["native", "oversized", "saved"])
async def test_native_archive_keeps_exact_diffs_for_each_steer_segment(tmp_path, monkeypatch, second_source):
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b"{}\n")
    relative_path = "src/code.py"

    def change(item_id, before, after):
        return {"id": item_id, "type": "fileChange", "status": "completed", "changes": [
            {"path": relative_path, "kind": "update",
             "diff": f"--- {relative_path}\n+++ {relative_path}\n@@ -1 +1 @@\n-{before}\n+{after}\n"},
        ]}

    items = [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "first"}]},
        change("edit-a", "A", "B"),
        {"id": "answer-a", "type": "agentMessage", "phase": "final_answer", "text": "first answer"},
        {"id": "user-b", "type": "userMessage", "clientId": "browser-steer",
         "content": [{"type": "text", "text": "second"}]},
    ]
    if second_source == "oversized":
        monkeypatch.setattr(codex_history, "HISTORY_FILE_CHANGE_ITEM_BYTES", 512)
        items.append(change("large-edit", "B", "C" * 512))
    second_edit = change("edit-b", "B", "C")
    if second_source != "saved":
        items.append(second_edit)
    items.append({"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "second answer"})
    _write_native_history(rollout, items)

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CC_REMOTE_CODEX_PROFILES_JSON", "")
    machine, transport = _mk_machine()
    sid = "native"
    machine._watch[sid] = {"engine": "codex", "cwd": "/repo"}
    if second_source == "saved":
        payload = project_turn_changes([{"type": "turn_diff", "diff": second_edit["changes"][0]["diff"]}], "/repo")
        machine._turn_change_archive.put(f"codex:{sid}", "browser-steer", payload, final=True)
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda _sid: str(rollout))

    async def unexpected_history(*_args, **_kwargs):
        pytest.fail("the native archive fell back to paged history")

    monkeypatch.setattr(machine, "_build_requested_history", unexpected_history)
    await machine._handle(GetTurnNavigation(
        session_id=sid, before="user-b", revision=machine._history_revision(sid),
        client_id="browser", request_id="changes", archive=True,
    ))
    chunk, done = transport.sent
    assert chunk.status == "archive" and done.status == "complete"
    first, second = chunk.archive_turns
    assert (first.id, second.id) == ("user-a", "user-b")
    path = "/repo/src/code.py"
    for turn, before, after in [(first, "A", "B"), (second, "B", "C")]:
        summary = turn.fileChanges
        file, = summary.files
        assert file.path == path
        result = await machine._handle(GetDiff(
            sid=sid, turn_id=turn.id, engine="codex", revision=summary.revision, file=path,
        ))
        if second_source == "oversized" and turn == second:
            assert summary.truncated and file.state == "unavailable"
            assert result.type == "error"
        else:
            assert file.state == "available"
            assert result.type == "diff_report" and f"-{before}\n+{after}\n" in result.diff


@pytest.mark.asyncio
async def test_native_archive_restores_file_only_messages_on_cache_hits(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CC_REMOTE_CODEX_PROFILES_JSON", "")
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b'{}\n')
    prompt = "[用户附件,请用工具读取以下文件]:\n/tmp/cc-remote-turn-staged/00-notes.txt"
    _write_native_history(rollout, [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": prompt}]},
        {"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "Answer"},
    ])
    machine, transport = _mk_machine()
    sid = "native"
    machine._watch[sid] = {"engine": "codex", "cwd": str(tmp_path)}
    monkeypatch.setattr(machine, "_codex_rollout_for_wire", lambda _: str(rollout))
    for request in ("initial", "cached"):
        await machine._handle(GetTurnNavigation(
            session_id=sid, before="user-a", revision=machine._history_revision(sid),
            client_id="browser", request_id=request, archive=True,
        ))
        chunk, done = transport.sent[-2:]
        assert chunk.status == "archive" and done.status == "complete"
        row, = chunk.archive_turns
        assert row.prompt == "" and row.files == [{"filename": "notes.txt"}]
        assert "cc-remote-turn-" not in serialize(chunk)
    await machine._codex_history.close()
    await machine._history_navigation.close()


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


@pytest.mark.asyncio
async def test_native_archive_reopens_packed_source_without_decoding(tmp_path, monkeypatch):
    plain = tmp_path / "session.jsonl"
    plain.write_bytes(b"{}\n")
    _write_native_history(plain, [
        {"id": "user-a", "type": "userMessage", "content": [{"type": "text", "text": "Question"}]},
        {"id": "answer-b", "type": "agentMessage", "phase": "final_answer", "text": "Exact answer"},
    ])
    packed = tmp_path / "session.jsonl.zst"
    packed.write_bytes(rollout_io.zstd.compress(plain.read_bytes()))
    state = tmp_path / "state"
    reader = CodexOfficialHistory(tool_result_max=1024)
    original = await reader.navigation_archive(
        "wire", "native", tmp_path, str(packed), store=HistoryIndexStore(state),
        cache_inputs=lambda: ((), {}),
    )
    await reader.close()
    assert original and original[0].blocks[0]["text"] == "Exact answer"

    with rollout_io._lock:
        rollout_io._discard(str(packed))
    def must_not_decode(*args, **kwargs):
        pytest.fail("An unchanged compressed source must not be opened for archive reuse")
    monkeypatch.setattr(rollout_io, "_decoded_path", must_not_decode)
    reader = CodexOfficialHistory(tool_result_max=1024)
    result = await reader.navigation_archive(
        "wire", "native", tmp_path, str(packed), store=HistoryIndexStore(state),
        cache_inputs=lambda: ((), {}),
    )
    assert result == original
    assert reader.archive_location("wire", "user-a").native_turn_id == "task"
    await reader.close()


@pytest.mark.asyncio
async def test_archive_append_reprojects_late_item_and_terminal_updates(tmp_path, monkeypatch):
    rollout = tmp_path / "session.jsonl"
    rollout.write_bytes(b"{}\n" * 136)
    state = HistoryIndexStore(tmp_path / "state")
    _write_native_history(rollout, [])
    with closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite")) as db, db:
        db.execute("ALTER TABLE thread_items ADD COLUMN updated_at_ordinal INTEGER NOT NULL DEFAULT 0")
        db.execute("DELETE FROM thread_turns")
        for i in range(136):
            db.execute("INSERT INTO thread_turns VALUES ('native', ?, ?, 'completed', 100, 108, 8000, ?, ?)",
                       (f"turn-{i}", i, f"user-{i}", f"answer-{i}"))
            items = [
                {"id": f"user-{i}", "type": "userMessage", "content": [{"type": "text", "text": f"Question {i}"}]},
                {"id": f"answer-{i}", "type": "agentMessage", "phase": "final_answer", "text": f"Answer {i}"},
            ]
            for n, item in enumerate(items):
                db.execute("INSERT INTO thread_items VALUES ('native', ?, ?, ?, ?, ?, ?)",
                           (f"turn-{i}", item["id"], i * 2 + n, item["type"], json.dumps(item), i * 2 + n))

    async def read(store):
        reader = CodexOfficialHistory(tool_result_max=1024)
        try:
            return await reader.navigation_archive(
                "wire", "native", tmp_path, str(rollout), store=store, cache_inputs=lambda: ((), {}),
            )
        finally:
            await reader.close()

    original = await read(state)
    assert original is not None and len(original) == 136
    with rollout.open("ab") as stream:
        stream.write(b"{}\n")
    with closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite")) as db, db:
        db.execute("UPDATE thread_history_projection_state SET next_rollout_byte_offset=?", (rollout.stat().st_size,))
        answer = {"id": "answer-5", "type": "agentMessage", "phase": "final_answer", "text": "Late answer"}
        db.execute("UPDATE thread_items SET item_json=?, updated_at_ordinal=300 WHERE item_id='answer-5'",
                   (json.dumps(answer),))
        db.execute("UPDATE thread_turns SET duration_ms=9000, completed_at=109 WHERE turn_id='turn-9'")
        db.execute("DELETE FROM thread_items WHERE turn_id='turn-12'")
        db.execute("DELETE FROM thread_turns WHERE turn_id='turn-12'")
    fresh = await read(None)
    translated = []
    translate = codex_history._translate_segment
    def record(sid, turn, *args, **kwargs):
        translated.append(turn["id"])
        return translate(sid, turn, *args, **kwargs)
    monkeypatch.setattr(codex_history, "_translate_segment", record)
    statements = []
    connect = sqlite3.connect

    def trace(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", trace)
        incremental = await read(state)
    # Version probes share one read transaction and one statement, even
    # when an older item changed without changing the number of items.
    assert sum("max(" in sql.lower() and "updated_at_ordinal" in sql
               for sql in statements) == 1
    assert translated == ["turn-5", "turn-9"]
    assert incremental == fresh
    assert next(turn for turn in incremental if turn.id == "user-5").blocks[0]["text"] == "Late answer"
    assert "user-12" not in {turn.id for turn in incremental}
