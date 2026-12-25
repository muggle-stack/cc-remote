"""Regression cases from JetElves' review of #326, through the public readers."""

import json

import pytest

from cc_remote.protocol import GetTurnDetail, ProcessEvent, ToolResult
from cc_remote.wrapper import claude_index, machine as machine_module, stream
from cc_remote.wrapper.history_store import HistoryIndexStore
from tests.test_claude_history_regressions import (
    SID, _chain_events, _image, _interleaved_rows, _read, _Transcript,
)
from tests.test_multisession import _mk_machine


def _reader(chat, monkeypatch):
    machine, _ = _mk_machine()
    path = chat.save()
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: path)
    monkeypatch.setattr(machine_module, "transcript_path", lambda *_a, **_kw: path)
    machine._watch[SID] = dict(path=path, engine="claude", external=False,
                               size=chat.path.stat().st_size)
    return machine


@pytest.mark.asyncio
@pytest.mark.parametrize("reuse", [False, True])
async def test_long_turn_navigation_and_every_detail_pair_in_both_directions(tmp_path, monkeypatch, reuse):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    old = chat.user("old")
    chat.say("one")
    turn = chat.user("large")
    expected = []
    # Exactly four 512-call parts. Never split a final answer into its own
    # tool-free part, which would hide the process expander in the browser.
    for i in range(2048):
        chat.tool("Read", {"file_path": f"/file-{i}"})
        if reuse:
            chat.rows[-2]["message"]["id"] = "reused"
        expected.append(chat.rows[-1]["message"]["content"][0]["tool_use_id"])
    chat.say("all done")
    latest = chat.user("next")
    chat.say("three")
    machine = _reader(chat, monkeypatch)
    assert chat.path.stat().st_size < machine.HISTORY_DIRECT_READ_BYTES
    page = await machine._build_history(SID, before=latest, limit=4, detail="summary")
    assert page.authoritative and not page.error and page.has_more
    assert page.oldest_id == turn and [t.prompt for t in page.turns] == ["large"]
    assert "all done" in page.model_dump_json()
    older = await machine._build_history(SID, before=turn, limit=4, detail="summary")
    assert [t.id for t in older.turns] == [old] and not older.has_more

    async def read(cursor=None, target=turn):
        return await machine._handle_get_turn_detail(GetTurnDetail(
            session_id=SID, turn_id=target, client_id="browser",
            revision=page.revision, limit=241, before=cursor))

    pages = []
    frame = await read()
    while True:
        assert frame.authoritative and not frame.error
        uses, results = ([e["tool_use_id"] for e in frame.events if e["type"] == kind]
                         for kind in ("tool_use", "tool_result"))
        assert uses and uses == results
        pages.append((uses, frame.oldest_cursor, frame.newer_cursor))
        if not frame.has_more:
            break
        assert frame.oldest_cursor and len(pages) < 40
        frame = await read(frame.oldest_cursor)
    assert [uid for ids, _, _ in reversed(pages) for uid in ids] == expected
    for ids, previous, following in reversed(pages[:-1]):
        assert frame.has_newer and frame.newer_cursor
        frame = await read(frame.newer_cursor)
        assert not frame.error
        assert [e["tool_use_id"] for e in frame.events if e["type"] == "tool_use"] == ids
        assert (frame.oldest_cursor, frame.newer_cursor) == (previous, following)
    assert not frame.has_newer
    cursor = pages[0][1]
    assert (await read(cursor, old)).reset_required
    chat.user("changed")
    chat.save()
    assert (await read(cursor)).reset_required


@pytest.mark.parametrize("prefix", ["thinking", "text", None])
@pytest.mark.parametrize("reuse", ["never", "ends", "always"])
def test_large_turn_cuts_keep_whole_replies_and_late_receipts(tmp_path, prefix, reuse):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    prompt = chat.user("check")
    expected = []

    def call(key, mid):
        return chat.add("assistant", {"role": "assistant", "id": mid, "content": [
            {"type": "tool_use", "name": "Read", "id": key, "input": {}}]})

    def receipt(key):
        return chat.add("user", {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": key, "content": "y" * 3000}]})

    if prefix is None:
        call("interrupted", "first")  # No receipt anywhere in this turn.
    for i in range(24):
        key = f"batch-{i}"
        mid = "same" if reuse == "always" or (reuse == "ends" and i in (0, 23)) else key
        group = []
        if prefix:
            group.append(chat.add("assistant", {"role": "assistant", "id": mid, "content": [
                {"type": prefix, prefix: "checking"}]}))
        group.append(call(key, mid))
        if i != 2:
            group.append(receipt(key))
        expected.append(group)
        if i == 4:
            expected[2].append(receipt("batch-2"))  # After the normal split threshold.
    chat.say("done")
    opts = _read(chat.save(), HistoryIndexStore(tmp_path / "index"))

    def load(part=None):
        return stream.transcript_compact_history_page(
            SID, **opts, limit=1, lazy_images=True, include_uncompacted=True,
            max_payload_bytes=24 << 10, tool_result_max=1024, detail_part=part)

    latest = load()
    assert latest is not None and latest.detail_parts > 1
    parts = [[m.uuid for m in load(i).messages] for i in range(latest.detail_parts)]
    assert all(part[0] == prompt for part in parts)
    assert [uid for part in parts for uid in part[1:]] == [r["uuid"] for r in chat.rows[1:]]
    assert all(any(set(group) <= set(part) for part in parts) for group in expected)
    assert latest.messages[-1].uuid == chat.parent and expected[-1][-1] in parts[-1]


def _parallel_calls(chat, count):
    for i in range(count):
        owners = {}
        for key in (f"task-{i}", f"file-{i}"):
            owners[key] = chat.add("assistant", {"role": "assistant", "id": "shared", "content": [
                {"type": "tool_use", "id": key, "name": "ExitPlanMode",
                 "input": {"plan": key}}]})
        for key, owner in owners.items():
            chat.parent = owner
            chat.add("user", {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": key, "content": "ok"}]},
                sourceToolAssistantUUID=owner)


def test_reused_id_large_parallel_history_and_plan_use_same_order(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("question")
    _parallel_calls(chat, 1050)
    chat.say("finished")
    opts = _read(chat.save(), HistoryIndexStore(tmp_path / "index"))
    expected = [r["uuid"] for r in chat.rows]
    plan = stream.transcript_plan_messages(SID, **opts)
    assert plan is not None and [m.uuid for m in plan] == expected[1:-1]

    def read(part=None):
        return stream.transcript_compact_history_page(
            SID, **opts, limit=1, lazy_images=True, include_uncompacted=True,
            max_payload_bytes=32 << 20, tool_result_max=65536, detail_part=part)

    latest = read()
    assert latest and latest.detail_parts > 1 and latest.messages[-1].uuid == expected[-1]
    parts = [[m.uuid for m in read(i).messages[1:]] for i in range(latest.detail_parts)]
    assert all(len(part) % 4 == 0 for part in parts[:-1])
    assert [uid for part in parts for uid in part] == expected[1:]


@pytest.mark.parametrize("case", ["late", "ambiguous", "wrong_source", "missing"])
def test_reused_id_splits_preserve_off_spine_receipt_checks(tmp_path, monkeypatch, case):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("question")
    _parallel_calls(chat, 15)
    chat.say("done")
    # First receipt is off the spine. Its late arrival or duplicate can
    # change which blocks are proven even after a second batch started.
    if case == "late":
        chat.rows.insert(8, chat.rows.pop(3))
    elif case == "ambiguous":
        chat.rows.insert(9, dict(chat.rows[3], uuid="duplicate"))
    elif case == "wrong_source":
        chat.rows[4]["sourceToolAssistantUUID"] = "wrong"
    else:
        chat.rows.pop(3)
    path = chat.save()

    def read(folder):
        opts = _read(path, HistoryIndexStore(tmp_path / folder))
        page = stream.transcript_compact_history_page(SID, **opts, include_uncompacted=True)
        assert page
        return ([m.uuid for m in page.messages],
                [m.uuid for m in stream.transcript_plan_messages(SID, **opts)])

    expected = read("whole")
    if case == "late":
        assert expected[0] == [row["uuid"] for row in chat.rows]
    monkeypatch.setattr(claude_index, "_MAX_STRUCTURE", 6000)
    assert read("bounded") == expected


def test_indivisible_parallel_group_still_obeys_structure_budget(tmp_path, monkeypatch):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("question")
    _parallel_calls(chat, 2)
    chat.say("done")
    # Each individual JSONL row fits but neither complete pair of sibling
    # calls fits. Never return a partially verified branch as authoritative.
    monkeypatch.setattr(claude_index, "_MAX_STRUCTURE", 1500)
    opts = _read(chat.save(), HistoryIndexStore(tmp_path / "index"))
    assert stream.transcript_compact_history_page(SID, **opts, include_uncompacted=True) is None
    assert stream.transcript_plan_messages(SID, **opts) is None


@pytest.mark.parametrize("case", ["parallel", "native", "mcp"])
def test_projected_receipts_match_normal_preview(tmp_path, case):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("show outputs")
    large = "x" * (600 << 10)
    if case == "parallel":
        chat.add("assistant", {"role": "assistant", "id": "batch", "content": [
            {"type": "tool_use", "id": key, "name": "mcp__demo", "input": {}}
            for key in ("one", "two")]})
        chat.add("user", {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": key, "content": key + large[:300 << 10]}
            for key in ("one", "two")]})
    elif case == "native":
        chat.tool("Edit", {"file_path": "/a"}, "The file /a has been updated successfully.",
                  toolUseResult={"originalFile": large})
    else:
        chat.tool("mcp__demo", {}, [
            {"type": "text", "text": "first"},
            {"type": "image", "data": "not-for-display"},
            {"type": "text", "text": "MCP_PREFIX_OK " + large}])
    chat.say("ready")
    opts = _read(chat.save(), HistoryIndexStore(tmp_path / "index"))

    def preview(budget):
        page = stream.transcript_compact_history_page(
            SID, **opts, limit=1, lazy_images=True, include_uncompacted=True,
            max_payload_bytes=budget, tool_result_max=4096)
        assert page and page.messages[-1].uuid == chat.parent
        return [(e.tool_use_id, e.content, e.truncated) for e in
                stream.translate_history(page.messages, 4096) if isinstance(e, ToolResult)]

    full = preview(4 << 20)
    assert len(full) == (2 if case == "parallel" else 1)
    assert preview(512 << 10) == full
    assert "not-for-display" not in str(full)


@pytest.mark.parametrize("escape", [False, True])
def test_projected_mcp_preview_counts_characters_not_encoded_bytes(tmp_path, escape):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("check")
    text = "语言配置😀" * 40000
    chat.tool("mcp__demo", {}, [{"type": "text", "text": text}])
    chat.say("done")
    chat.path.write_text("".join(json.dumps(r, ensure_ascii=escape) + "\n" for r in chat.rows))
    page = stream.transcript_compact_history_page(
        SID, **_read(str(chat.path), HistoryIndexStore(tmp_path / "index")), limit=1,
        lazy_images=True, include_uncompacted=True, max_payload_bytes=256 << 10,
        tool_result_max=65536)
    assert page is not None
    result, = [e for e in stream.translate_history(page.messages, 65536)
               if isinstance(e, ToolResult)]
    assert result.truncated and result.content == text[:65536]


def test_large_preview_preference_cannot_override_page_budget(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("check")
    chat.tool("mcp__demo", {}, "prefix " + "x" * (3 << 20))
    chat.say("done")
    page = stream.transcript_compact_history_page(
        SID, **_read(chat.save(), HistoryIndexStore(tmp_path / "index")), limit=1,
        lazy_images=True, include_uncompacted=True, max_payload_bytes=1 << 20,
        tool_result_max=4 << 20)
    assert page is not None
    result, = [e for e in stream.translate_history(page.messages, 4 << 20)
               if isinstance(e, ToolResult)]
    assert result.truncated and result.content.startswith("prefix ") and len(result.content) < 1 << 20


@pytest.mark.asyncio
async def test_first_large_detail_rebuilt_during_append_uses_current_source(tmp_path, monkeypatch):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    turn = chat.user("inspect")
    for _ in range(2048):
        chat.tool("Read", {})
    chat.say("done")
    machine = _reader(chat, monkeypatch)
    build = machine._build_history

    async def append_then_rebuild(*args, **kwargs):
        chat.say("append")
        with chat.path.open("a") as out:
            out.write(json.dumps(chat.rows[-1]) + "\n")
        return await build(*args, **kwargs)

    monkeypatch.setattr(machine, "_build_history", append_then_rebuild)
    cmd = GetTurnDetail(session_id=SID, turn_id=turn, client_id="reader",
                        revision=machine._history_revision(SID), limit=192)
    first = await machine._handle_get_turn_detail(cmd)
    assert first.authoritative and not first.reset_required and first.oldest_cursor
    assert "append" in first.model_dump_json()
    older = await machine._handle_get_turn_detail(cmd.model_copy(update={"before": first.oldest_cursor}))
    assert older.authoritative and not older.reset_required


@pytest.mark.parametrize("kind", ["text", "mcp", "unverified"])
def test_oversize_receipts_keep_the_turn_without_granting_image_access(tmp_path, kind):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("check")
    text = "response " + "z" * (600 * 1024)
    chat.tool("mcp__screenshot" if kind == "mcp" else "Read",
              {"file_path": "/tmp/file.png"}, text if kind == "text" else _image(600 * 1024))
    chat.say("finished")
    path = chat.save()
    page = stream.transcript_compact_history_page(
        SID, limit=1, lazy_images=True, include_uncompacted=True,
        max_payload_bytes=512 * 1024, tool_result_max=4096,
        **_read(path, HistoryIndexStore(tmp_path / "index")))
    assert page is not None and page.messages[-1].uuid == chat.parent
    events = stream.translate_history(page.messages, 4096)
    if kind == "mcp":
        result, = [e for e in events if isinstance(e, ToolResult)]
        assert "图片" in result.content and len(result.content) < 64
    else:
        result, = [e for e in events if isinstance(e, ProcessEvent) and e.phase == "end"]
        assert result.tool == "Read" and "history_image" not in result.input
        if kind == "text":
            assert result.truncated and result.output.startswith(text[:4096])
        else:
            assert "图片" in result.output and len(result.output) < 64


def test_duplicate_append_preserves_position_but_an_equal_size_edit_replaces_it(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("first")
    chat.tool("TaskCreate", {"subject": "task"}, toolUseResult={"task": {"id": "17"}})
    chat.say("done")
    chat.user("second")
    chat.say("later")
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "warm")
    original, _ = _chain_events(path, store)
    with chat.path.open("a") as f:
        f.write(json.dumps(chat.rows[0]) + "\n")
    for index in (store, HistoryIndexStore(tmp_path / "cold")):
        page, _ = _chain_events(path, index)
        assert page.messages == original.messages
        assert len(stream.transcript_plan_messages(SID, **_read(path, index))) == 2
    with chat.path.open("a") as f:
        f.write(json.dumps({**chat.rows[0], "message": {"role": "user", "content": "other"}}) + "\n")
    updated, _ = _chain_events(path, store)
    assert updated.messages[0].message["content"] == "other"


@pytest.mark.parametrize("parent", ["call-a", "result-a"])
@pytest.mark.parametrize("kind", ["user", "assistant"])
def test_unrelated_team_note_bridges_a_split_but_never_owns_a_task(tmp_path, parent, kind):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    rows = _interleaved_rows("valid")
    b = rows[3]
    b["parentUuid"] = "team"
    rows.insert(2 if parent == "call-a" else 3, {
        **b, "uuid": "team", "parentUuid": parent, "teamName": "worker",
        "type": kind, "message": {"role": kind, **({"id": "teammate"} if kind == "assistant" else {}),
                    "content": [{"type": "text", "text": "private"}]}})
    chat.rows = rows
    path = chat.save()
    store = HistoryIndexStore(tmp_path / "index")
    page, _ = _chain_events(path, store)
    assert [m.uuid for m in page.messages] == [r["uuid"] for r in rows if r["uuid"] != "team"]
    plan = stream.transcript_plan_messages(SID, **_read(path, store))
    assert [m.uuid for m in plan] == ["call-b", "result-b"]


@pytest.mark.parametrize("edge", ["meta", "sidechain", "child", "receipt", "same-reply"])
def test_team_owned_edges_do_not_promote_dependents(tmp_path, edge):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    rows = _interleaved_rows("valid")
    b = rows[3]
    note = {**b, "uuid": "team", "parentUuid": "call-a", "teamName": "worker",
            "type": "user", "message": {"role": "user", "content": "private"}}
    if edge == "receipt":
        note["message"]["content"] = [{"type": "tool_result", "tool_use_id": "call-a"}]
    elif edge == "same-reply":
        note.update(type="assistant", message={
            "role": "assistant", "id": b["message"]["id"],
            "content": [{"type": "text", "text": "private"}]})
    else:
        note.update({"meta": {"isMeta": True}, "sidechain": {"isSidechain": True},
                     "child": {"parentToolUseID": "worker"}}[edge])
    b["parentUuid"] = "team"
    rows.insert(2, note)
    chat.rows = rows
    page, _ = _chain_events(chat.save(), HistoryIndexStore(tmp_path / "index"))
    assert {"call-a", "result-a"} <= {m.uuid for m in page.messages}
    assert not {"team", "call-b", "result-b"} & {m.uuid for m in page.messages}


@pytest.mark.parametrize("case", ["prompt", "budget"])
def test_projection_never_truncates_a_prompt_or_exceeds_the_page_budget(tmp_path, case):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("question")
    keys = ["a", "b", "c"]
    chat.add("assistant", {"role": "assistant", "id": "batch", "content": [
        {"type": "tool_use", "id": key, "name": "Read", "input": {}} for key in keys]})
    receipts = [{"type": "tool_result", "tool_use_id": key, "content": key * (400 << 10)}
                for key in keys]
    if case == "prompt":
        receipts.append({"type": "text", "text": "user question"})
    chat.add("user", {"role": "user", "content": receipts})
    chat.say("answer")
    page = stream.transcript_compact_history_page(
        SID, **_read(chat.save(), HistoryIndexStore(tmp_path / "index")), limit=1,
        lazy_images=True, include_uncompacted=True, max_payload_bytes=320 << 10,
        tool_result_max=4096 if case == "prompt" else 125 << 10)
    assert page is None


@pytest.mark.asyncio
async def test_plan_budget_is_for_unresolved_calls_not_all_past_checklists(tmp_path, monkeypatch):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("plan")
    chat.tool("EnterPlanMode", {})
    for i in range(50):
        chat.tool("TodoWrite", {"todos": [{"content": f"step {i}", "status": "pending"}]})
    machine = _reader(chat, monkeypatch)
    monkeypatch.setattr(stream, "_PLAN_READ_BYTES", 1024)
    assert stream.transcript_plan_messages(SID, **_read(str(chat.path), machine._history_index)) is None
    await machine._recover_claude_plan(SID, refresh=True)
    assert machine._claude_plans.get(SID).steps == [{"step": "step 49", "status": "pending"}]


def test_meta_only_source_is_empty_not_corrupt(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.add("user", {"role": "user", "content": "metadata"}, isMeta=True)
    page, events = _chain_events(chat.save(), HistoryIndexStore(tmp_path / "index"))
    assert not page.has_more and not events


def test_parallel_reply_with_600_receipts_preserves_every_sibling(tmp_path):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("inspect")
    calls = []
    for i in range(600):
        calls.append(chat.add("assistant", {"id": "batch", "role": "assistant", "content": [
            {"type": "tool_use", "id": f"read{i}", "name": "Read", "input": {}}]}))
    for i, owner in enumerate(calls):
        chat.parent = owner
        chat.add("user", {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"read{i}", "content": "ok"}]})
    chat.parent = chat.rows[601]["uuid"]
    chat.say("done")
    page, _ = _chain_events(chat.save(), HistoryIndexStore(tmp_path / "index"))
    assert [m.uuid for m in page.messages] == [r["uuid"] for r in chat.rows]


@pytest.mark.parametrize("tool", ["Read", "TaskCreate"])
@pytest.mark.asyncio
async def test_team_boundary_does_not_turn_read_metadata_into_a_task(tmp_path, monkeypatch, tool):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("before")
    chat.tool(tool, {"subject": "verify"} if tool == "TaskCreate" else {"file_path": "/tmp/a"},
              toolUseResult={"task": {"id": "11"}})
    chat.say("done")
    chat.add("system", subtype="compact_boundary", logicalParentUuid=chat.parent,
             teamName="worker", compactMetadata={"trigger": "auto"})
    chat.rows[-1]["parentUuid"] = None
    chat.user("after")
    chat.say("complete")
    machine = _reader(chat, monkeypatch)
    await machine._recover_claude_plan(SID, refresh=True)
    with machine._claude_plans._db() as db:
        tasks = (machine._claude_plans._load(db, SID) or {}).get("tasks", {})
    assert list(tasks) == (["11"] if tool == "TaskCreate" else [])


@pytest.mark.asyncio
async def test_unresolved_plan_over_budget_never_replaces_last_good_plan(tmp_path, monkeypatch):
    chat = _Transcript(tmp_path / f"{SID}.jsonl")
    chat.user("plan")
    chat.tool("ExitPlanMode", {"plan": "saved"})
    machine = _reader(chat, monkeypatch)
    await machine._recover_claude_plan(SID, refresh=True)
    original = machine._claude_plans.get(SID)
    for i in range(12):
        chat.add("assistant", {"id": f"msg-{i}", "role": "assistant", "content": [{
            "type": "tool_use", "id": f"pending-{i}", "name": "TaskCreate",
            "input": {"subject": "t" * 180}}]})
    chat.save()
    monkeypatch.setattr(stream, "_PLAN_READ_BYTES", 1024)
    with pytest.raises(ValueError):
        await machine._recover_claude_plan(SID, refresh=True)
    assert machine._claude_plans.get(SID) == original
