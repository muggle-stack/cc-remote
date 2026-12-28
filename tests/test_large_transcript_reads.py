"""An append to a huge transcript must not cost a reread of all of it."""

import asyncio
import hashlib
import json
import sqlite3
import threading
from contextlib import closing

import pytest

from cc_remote.protocol import GetTurnNavigation, History, Ping
from cc_remote.wrapper import claude_goal, claude_index, history_store
from cc_remote.wrapper import machine as wrapper_machine
from cc_remote.wrapper.claude_goal import read_claude_goal
from cc_remote.wrapper.history_navigation import HistoryNavigation
from cc_remote.wrapper import history_scan_cache
from cc_remote.wrapper.history_store import HistoryIndexStore, HistorySourceFingerprint
from tests.test_history_store import _page
from tests.test_multisession import _mk_ctx, _mk_machine

CHUNK = 4096
SID = "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def small_chunks(monkeypatch):
    monkeypatch.setattr(claude_index, "PREFIX_CHUNK", CHUNK)
    monkeypatch.setattr(claude_index, "CHUNKED_PREFIX_ABOVE", 4 * CHUNK)


class Counting:
    def __init__(self, path):
        self.file, self.read_bytes = open(path, "rb"), 0

    def seek(self, at):
        self.file.seek(at)

    def read(self, size):
        data = self.file.read(size)
        self.read_bytes += len(data)
        return data


def digest_of(data):
    digest = claude_index.new_prefix_digest(len(data))
    digest.update(data)
    return digest


def test_appended_prefix_is_verified_without_rereading_it(tmp_path, small_chunks):
    data = bytes(range(256)) * 400 + b"tail"
    path = tmp_path / "t"
    path.write_bytes(data + b"appended")
    source = Counting(path)

    resumed = claude_index.verify_prefix(source, len(data), digest_of(data).hexdigest(), turn=0)

    assert source.read_bytes <= 3 * CHUNK < len(data)
    resumed.update(b"appended")
    assert resumed.hexdigest() == digest_of(data + b"appended").hexdigest()


def test_every_chunk_is_reached_by_some_turn_and_recent_ones_at_once(tmp_path, small_chunks):
    data = bytearray(b"x" * (10 * CHUNK + 7))
    stored = digest_of(bytes(data)).hexdigest()
    for changed in (0, 3 * CHUNK + 1, 9 * CHUNK + 5, len(data) - 1):
        edited = bytearray(data)
        edited[changed] ^= 1
        path = tmp_path / "t"
        path.write_bytes(edited)
        seen = [claude_index.verify_prefix(Counting(path), len(data), stored, turn) is None
                for turn in range(10)]
        assert any(seen)
        if changed >= 9 * CHUNK:
            assert all(seen)


def test_a_digest_saved_whole_is_checked_whole_once_and_converted(tmp_path, small_chunks):
    data = b"y" * (6 * CHUNK)
    path = tmp_path / "t"
    path.write_bytes(data)

    converted = claude_index.verify_prefix(
        Counting(path), len(data), hashlib.sha256(data).hexdigest(), turn=0)

    assert converted.hexdigest() == digest_of(data).hexdigest()
    assert claude_index.verify_prefix(Counting(path), len(data), "0" * 64, turn=0) is None


def _goal(condition, **extra):
    return json.dumps({"type": "attachment", "timestamp": "2026-12-26T00:00:00Z",
                       "attachment": {"type": "goal_status", "met": False,
                                      "condition": condition, **extra}}) + "\n"


def test_goal_refresh_parses_only_appended_records(tmp_path, monkeypatch):
    path = tmp_path / "s.jsonl"
    path.write_text(_goal("ship it", sentinel=True) + '{"type":"user"}\n' * 50)
    parsed = []
    original = claude_goal._apply_goal_record
    monkeypatch.setattr(claude_goal, "_apply_goal_record",
                        lambda state, row, *a: (parsed.append(row), original(state, row, *a)))
    assert read_claude_goal("s", path=str(path), now=2e9)[1]["objective"] == "ship it"
    first = len(parsed)
    with path.open("a") as out:
        out.write(_goal("ship it", reason="not yet"))

    goal = read_claude_goal("s", path=str(path), now=2e9)[1]

    assert len(parsed) == first + 1
    assert (goal["iterations"], goal["lastReason"]) == (1, "not yet")


@pytest.mark.asyncio
async def test_ping_is_answered_while_a_session_is_publishing_slowly():
    machine, transport = _mk_machine()
    ctx = _mk_ctx("busy", "busy")
    machine.sessions[ctx.key], machine.focused_sid = ctx, ctx.key
    assert machine._focused_ctx() is ctx
    async with ctx.emit_lock:
        await asyncio.wait_for(machine._dispatch_incoming_command(Ping(n=3)), 1)
        await asyncio.wait_for(machine._command_scheduler.drain(), 1)
        assert [(m.type, m.n) for m in transport.sent if m.type == "pong"] == [("pong", 3)]
    await machine._command_scheduler.close()


@pytest.mark.parametrize("reopen", [False, True])
def test_an_edit_behind_an_append_is_found_by_later_unchanged_reads(
        tmp_path, small_chunks, monkeypatch, reopen):
    # Keep the head and tail samples from covering this small stand-in file.
    monkeypatch.setattr(history_store, "_FINGERPRINT_SAMPLE_BYTES", 256)
    path = tmp_path / "s.jsonl"

    def row(number, parent):
        return json.dumps({"type": "user", "uuid": f"u{number:03}", "parentUuid": parent,
                           "message": {"role": "user", "content": "x" * 900}}) + "\n"

    path.write_text("".join(row(i, f"u{i - 1:03}") for i in range(1, 61)))
    store = HistoryIndexStore(tmp_path / "index")

    def visible(_row):
        return True

    def parent_of_edited():
        index = store.get_claude_compact_index(
            str(path), snapshot_size=None, max_record_bytes=1 << 20,
            max_entries=1000, visible_user=visible)
        return index.rows["u020"][2]

    assert parent_of_edited() == "u019"
    path.write_text(path.read_text().replace('"parentUuid": "u019"', '"parentUuid": "u007"')
                    + row(61, "u060"))
    chunks = path.stat().st_size // CHUNK
    seen = []
    for _ in range(chunks + 1):
        if reopen:
            store = HistoryIndexStore(tmp_path / "index")
        seen.append(parent_of_edited())

    assert seen[-1] == "u007"


@pytest.mark.parametrize("change", ["append", "metadata"])
def test_a_digest_that_outgrew_the_threshold_is_saved_before_it_is_compared(
        tmp_path, small_chunks, change):
    path = tmp_path / "s.jsonl"

    def rows(first, stop):
        return "".join(json.dumps({
            "type": "user", "uuid": f"u{number:03}", "parentUuid": f"u{number - 1:03}",
            "message": {"role": "user", "content": "x" * 900},
        }) + "\n" for number in range(first, stop))

    store = HistoryIndexStore(tmp_path / "index")

    def visible(_row):
        return True

    def read(snapshot_size):
        return store.get_claude_compact_index(
            str(path), snapshot_size=snapshot_size, max_record_bytes=1 << 20,
            max_entries=1000, visible_user=visible)

    # Indexed below the threshold, then extended past it: still a whole digest.
    path.write_text(rows(1, 11))
    read(None)
    with path.open("a") as out:
        out.write(rows(11, 31))
    grown = read(None).indexed_size

    # Neither read below has new records to publish.
    if change == "append":
        with path.open("a") as out:
            out.write(rows(31, 32))
        index = read(grown)
    else:
        path.chmod(0o600)
        index = read(None)

    assert index is not None
    assert (index.indexed_size, index.leaf) == (grown, "u030")


def _linked_rows(first, stop):
    return "".join(json.dumps({
        "type": "user", "uuid": f"u{number:03}", "parentUuid": f"u{number - 1:03}",
        "sessionId": SID, "isSidechain": False,
        "timestamp": f"2026-09-19T13:{number // 60:02d}:{number % 60:02d}Z",
        "message": {"role": "user", "content": "x" * 900},
    }) + "\n" for number in range(first, stop))


def _visible(_row):
    return True


def _read(store, path):
    return store.get_claude_compact_index(
        str(path), snapshot_size=None, max_record_bytes=1 << 20, max_entries=1000,
        visible_user=_visible)


def _reparent_behind_an_append(path, number, appended):
    text = path.read_text()
    changed = text.replace(
        f'"uuid": "u{number:03}", "parentUuid": "u{number - 1:03}"',
        f'"uuid": "u{number:03}", "parentUuid": "u{number - 2:03}"')
    assert changed != text
    path.write_text(changed + appended)


def _verification(store):
    with sqlite3.connect(store.path) as connection:
        return connection.execute(
            "SELECT prefix_turn, prefix_pending, indexed_size FROM claude_compact_sources"
        ).fetchone()


@pytest.fixture
def chunked_session(tmp_path, small_chunks, monkeypatch):
    """A transcript above the chunk threshold, indexed once."""
    monkeypatch.setattr(history_store, "_FINGERPRINT_SAMPLE_BYTES", 256)
    path = tmp_path / "s.jsonl"
    path.write_text(_linked_rows(1, 61))
    store = HistoryIndexStore(tmp_path / "index")
    _read(store, path)
    return store, path


def test_a_failed_deferred_check_drops_the_pages_built_on_it(chunked_session):
    store, path = chunked_session
    # Turn 0 rechecks the first and last chunks, so row 30 is left for later.
    _reparent_behind_an_append(path, 30, _linked_rows(61, 62))
    assert _read(store, path).rows["u030"][2] == "u029"
    source = HistorySourceFingerprint.capture(path)
    assert store.put_page("sid", "claude", source, before=None, limit=4, page=_page("stale"))

    # Cached page reads alone have to finish the check.
    for _ in range(20):
        if store.get_page("sid", "claude", source, before=None, limit=4) is None:
            break

    assert store.get_page("sid", "claude", source, before=None, limit=4) is None
    assert store.get_turn_detail("sid", "claude", source, "stale") is None
    # A build that began before the check failed must not put the page back.
    assert not store.put_page("sid", "claude", source, before=None, limit=4, page=_page("stale"))
    assert store.get_page("sid", "claude", source, before=None, limit=4) is None
    assert _read(store, path).rows["u030"][2] == "u028"

    # The file is unchanged, but what is built from now on can be cached again.
    fresh = HistorySourceFingerprint.capture(path)
    assert fresh.token == source.token and fresh != source
    assert store.put_page("sid", "claude", fresh, before=None, limit=4, page=_page("fresh"))
    assert store.get_page("sid", "claude", fresh, before=None, limit=4) is not None
    assert store.get_turn_detail("sid", "claude", fresh, "fresh") is not None


@pytest.mark.parametrize("publisher", ["put_page", "put_turn_details", "put_image_assets"])
def test_a_publish_begun_before_a_failed_check_leaves_nothing(
        chunked_session, monkeypatch, publisher):
    store, path = chunked_session
    _reparent_behind_an_append(path, 30, _linked_rows(61, 62))
    _read(store, path)
    source = HistorySourceFingerprint.capture(path)

    def finish_the_check():
        for _ in range(20):
            store._verify_pending_prefix(str(path))

    prepare = store._prepare_turn_details

    def fail_while_serializing(*args, **kwargs):
        monkeypatch.setattr(store, "_prepare_turn_details", prepare)
        finish_the_check()
        return prepare(*args, **kwargs)

    monkeypatch.setattr(store, "_prepare_turn_details", fail_while_serializing)
    if publisher == "put_page":
        store.put_page("sid", "claude", source, before=None, limit=4, page=_page("stale"))
    elif publisher == "put_turn_details":
        store.put_turn_details("sid", "claude", source, _page("stale").events)
    else:
        finish_the_check()
        store.put_image_assets(
            "sid", "claude", source, [("stale", "image", "full", "image/png", 1, 1, b"x")])

    with sqlite3.connect(store.path) as connection:
        for table in ("history_pages", "history_turn_details", "history_image_assets"):
            assert not connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], table


@pytest.mark.asyncio
@pytest.mark.parametrize("during_walk", [False, True])
async def test_a_failed_check_also_retires_navigation_indexes(chunked_session, during_walk):
    store, path = chunked_session
    navigation = HistoryNavigation()
    walks = []

    def finish_the_check():
        for _ in range(20):
            store._verify_pending_prefix(str(path))

    async def read_page(before, limit):
        walks.append(before)
        if during_walk and len(walks) == 1:
            finish_the_check()
        return History(session_id="sid", revision="rev", detail="summary",
                       before=before, turns=[], has_more=False)

    _reparent_behind_an_append(path, 30, _linked_rows(61, 62))
    _read(store, path)
    await navigation.read("sid", "rev", "head", read_page)
    finish_the_check()
    await navigation.read("sid", "rev", "head", read_page)
    await navigation.read("sid", "rev", "head", read_page)

    # One walk from the rejected graph, one from the rebuilt one, then cached.
    assert len(walks) == 2
    await navigation.close()


def test_the_rejection_count_moves_after_the_commit_and_before_any_publish(
        chunked_session, monkeypatch):
    store, path = chunked_session
    _reparent_behind_an_append(path, 30, _linked_rows(61, 62))
    _read(store, path)
    source = HistorySourceFingerprint.capture(path)
    publisher = threading.Thread(
        target=store.put_page, args=("sid", "claude", source),
        kwargs={"before": None, "limit": 4, "page": _page("stale")})
    visible_at_count = []

    class Watched(dict):
        def __setitem__(self, key, value):
            # What a reader that gets the new count would find in SQLite.
            with closing(sqlite3.connect(store.path)) as other:
                visible_at_count.append(other.execute(
                    "SELECT prefix_digest FROM claude_compact_sources").fetchone()[0])
            publisher.start()
            publisher.join(0.5)
            super().__setitem__(key, value)

    monkeypatch.setattr(history_store, "_PREFIX_REJECTIONS", Watched())
    for _ in range(20):
        store._verify_pending_prefix(str(path))
    publisher.join()

    assert visible_at_count == [""]
    with closing(sqlite3.connect(store.path)) as other:
        assert not other.execute("SELECT COUNT(*) FROM history_pages").fetchone()[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("during_build", [False, True])
async def test_a_failed_check_starts_a_new_history_revision(
        chunked_session, monkeypatch, during_build):
    store, path = chunked_session
    machine, _ = _mk_machine()
    machine._history_index = store
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_k: str(path))
    sid = SID

    async def build():
        return await machine._build_history(
            sid, limit=4, detail="summary", allow_stale=True)

    held = (await build()).revision
    _reparent_behind_an_append(path, 30, _linked_rows(61, 62))
    _read(store, path)
    if during_build:
        # Point the cursor at the edited chunk: the build itself finds it.
        bad = path.read_bytes().index(b'"uuid": "u030"') // CHUNK
        with closing(sqlite3.connect(store.path)) as other, other:
            other.execute("UPDATE claude_compact_sources SET prefix_turn=?", (bad,))
    else:
        for _ in range(20):
            store._verify_pending_prefix(str(path))

    history = await build()

    # Only a new revision makes a browser drop the turns it already holds.
    assert history.revision != held and history.authoritative
    assert (await build()).revision == history.revision


@pytest.mark.parametrize("restart", [False, True])
def test_a_failed_check_retires_scan_projections_built_before_it(
        chunked_session, tmp_path, monkeypatch, restart):
    store, path = chunked_session
    monkeypatch.setattr(history_scan_cache, "_CHECKPOINT_MIN_BYTES", 0)

    def scans():
        projection = history_scan_cache.IncrementalJsonlProjection()
        projection.directory = tmp_path / "scans"
        return projection

    def update(state, row, _index):
        if row["uuid"] == "u030":
            state["parent"] = row["parentUuid"]

    def scan(projection):
        return projection.read(path, dict, update, lambda stream: stream)["parent"]

    projection = scans()
    assert scan(projection) == "u029"
    _reparent_behind_an_append(path, 30, _linked_rows(61, 62))
    # The samples still match, so the scan continues from what it had.
    assert scan(projection) == "u029"
    _read(store, path)
    for _ in range(20):
        store._verify_pending_prefix(str(path))

    if restart:
        monkeypatch.setattr(history_store, "_PREFIX_REJECTIONS", {})
        HistoryIndexStore(tmp_path / "index")
        projection = scans()
    else:
        with path.open("a") as out:
            out.write(_linked_rows(62, 63))

    assert scan(projection) == "u028"


@pytest.mark.asyncio
async def test_a_rejection_from_before_a_restart_starts_no_new_revision(
        chunked_session, tmp_path, monkeypatch):
    store, path = chunked_session
    _reparent_behind_an_append(path, 30, _linked_rows(61, 62))
    _read(store, path)
    for _ in range(20):
        store._verify_pending_prefix(str(path))

    monkeypatch.setattr(history_store, "_PREFIX_REJECTIONS", {})
    machine, _ = _mk_machine()
    machine._history_index = HistoryIndexStore(tmp_path / "index")
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_k: str(path))
    sid = SID

    history = await machine._build_history(sid, limit=4, detail="summary", allow_stale=True)

    # No browser holds a page of this run yet, so there is nothing to retire.
    assert history_store.prefix_rejections(str(path.resolve())) == 1
    assert history.authoritative and history.revision.endswith("-0")


@pytest.mark.asyncio
@pytest.mark.parametrize("cache", ["finished page", "navigation"])
async def test_a_request_served_from_a_cache_still_advances_the_check(
        chunked_session, monkeypatch, cache):
    store, path = chunked_session
    machine, _ = _mk_machine()
    machine._history_index = store
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_k: str(path))
    # Page through the index, as a transcript too large to read whole does.
    monkeypatch.setattr(machine, "HISTORY_DIRECT_READ_BYTES", 1)
    sid = SID

    def check_state(turn, pending):
        with closing(sqlite3.connect(store.path)) as other, other:
            other.execute("UPDATE claude_compact_sources SET prefix_turn=?, "
                          "prefix_pending=?", (turn, pending))

    _reparent_behind_an_append(path, 30, _linked_rows(61, 62))
    _read(store, path)
    check_state(0, 0)
    head = await machine._build_history(sid, limit=4, detail="summary")
    assert head.has_more and head.oldest_id

    async def request():
        if cache == "finished page":
            await machine._build_requested_history(
                sid, before=head.oldest_id, limit=4, cwd=None, detail="summary")
        else:
            await machine._handle(GetTurnNavigation(
                session_id=sid, client_id="browser", request_id="walk",
                before=head.oldest_id, revision=machine._history_revision(sid)))

    await request()
    resolved = str(path.resolve())
    assert not history_store.prefix_rejections(resolved)
    # The next step of the check is the edited chunk.
    check_state(path.read_bytes().index(b'"uuid": "u030"') // CHUNK, 1)

    await request()

    assert history_store.prefix_rejections(resolved) == 1


@pytest.mark.asyncio
async def test_a_failed_check_makes_the_saved_plan_projection_stale(
        chunked_session, monkeypatch):
    store, path = chunked_session
    machine, _ = _mk_machine()
    machine._history_index = store
    monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_k: str(path))
    sid = SID
    projections = []
    project = wrapper_machine.transcript_plan_projection

    def counting(*args, **kwargs):
        projections.append(1)
        return project(*args, **kwargs)

    monkeypatch.setattr(wrapper_machine, "transcript_plan_projection", counting)
    _reparent_behind_an_append(path, 30, _linked_rows(61, 62))
    _read(store, path)
    with closing(sqlite3.connect(store.path)) as other, other:
        other.execute("UPDATE claude_compact_sources SET prefix_pending=0")
    for _ in range(2):
        await machine._recover_claude_plan(sid, refresh=True)
    assert len(projections) == 1

    with closing(sqlite3.connect(store.path)) as other, other:
        other.execute("UPDATE claude_compact_sources SET prefix_turn=?, prefix_pending=1",
                      (path.read_bytes().index(b'"uuid": "u030"') // CHUNK,))
    store._verify_pending_prefix(str(path))
    await machine._recover_claude_plan(sid, refresh=True)

    assert len(projections) == 2


@pytest.mark.parametrize("edited", range(5, 56, 3))
def test_two_first_checks_of_one_change_skip_no_chunk(chunked_session, monkeypatch, edited):
    store, path = chunked_session
    original = history_store.verify_prefix

    def overlapped(*args):
        # A second reader checks the same change before this one records it.
        monkeypatch.setattr(history_store, "verify_prefix", original)
        digest = original(*args)
        _read(store, path)
        return digest

    _reparent_behind_an_append(path, edited, "")
    monkeypatch.setattr(history_store, "verify_prefix", overlapped)
    index = _read(store, path)
    for _ in range(path.stat().st_size // CHUNK + 2):
        index = _read(store, path)

    assert index.rows[f"u{edited:03}"][2] == f"u{edited - 2:03}"


@pytest.mark.parametrize("edited", range(5, 56, 3))
def test_growth_cannot_leave_an_old_chunk_unchecked(chunked_session, edited):
    store, path = chunked_session
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE claude_compact_sources SET prefix_turn=28")
    before = path.stat().st_size // CHUNK
    _reparent_behind_an_append(path, edited, _linked_rows(61, 66))
    published = path.stat().st_size // CHUNK
    assert published > before

    index = _read(store, path)
    for _ in range(published):
        index = _read(store, path)

    assert index.rows[f"u{edited:03}"][2] == f"u{edited - 2:03}"


def test_overlapping_checks_of_one_chunk_count_once(chunked_session, monkeypatch):
    store, path = chunked_session
    with path.open("a") as out:
        out.write(_linked_rows(61, 62))
    _read(store, path)
    turn, pending, _ = _verification(store)
    assert pending > 1
    original = history_store.verify_chunk

    def overlapped(*args):
        # A second reader checks the same chunk before this one records it.
        monkeypatch.setattr(history_store, "verify_chunk", original)
        store._verify_pending_prefix(str(path))
        return original(*args)

    monkeypatch.setattr(history_store, "verify_chunk", overlapped)
    store._verify_pending_prefix(str(path))

    assert _verification(store)[:2] == (turn + 1, pending - 1)

