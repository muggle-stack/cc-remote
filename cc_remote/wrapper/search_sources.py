"""Bounded, read-only question/answer projections. Never start an SDK for search."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, replace
from itertools import islice
import json
from pathlib import Path
import sqlite3
import stat
import sys
from time import monotonic
from typing import Literal
from unicodedata import normalize
import zlib

from cc_remote.media_upload import chat_media_title
from cc_remote.wrapper import antigravity_history as gemini
from cc_remote.wrapper import stream
from cc_remote.wrapper.codex_history import _segments, _translate_segment, _user_message
from cc_remote.wrapper.codex_stream import (
    _MAX_LIVE_ITEMS, _assistant_channel, _history_boundary_records, _live_id, codex_translate_history,
)
from cc_remote.wrapper.file_version import settle_file_version
from cc_remote.wrapper.history_store import (
    HistorySourceFingerprint, history_source_extends, materialize_history_turns,
)
from cc_remote.wrapper.rollout_io import bounded_rollout_size, is_compressed_rollout, single_frame_rollout_size

_MIB = 1024 * 1024
_CLAUDE_SCAN_LIMIT = 128 * _MIB
_CLAUDE_INDEX_SLICE = 8 * _MIB
_EARLY_HIT_MIN_BYTES = 64 * _MIB


class ClaudeIndexNeeded(ValueError):
    """Only the scheduler may admit a separate structural index step."""


@dataclass(frozen=True, slots=True)
class ClaudeIndexProgress:
    source: tuple
    offset: int
    worked: bool

    @property
    def complete(self):
        return self.offset == self.source[3]


def advance_claude_index(machine, sid, cancelled, previous=None):
    """Prepare offsets for a large local transcript, with no SDK or page read."""
    if cancelled.is_set() or machine._history_index is None:
        return None
    profile, native = machine._claude_target(sid)
    if not stream._SAFE_SESSION_ID.fullmatch(native):
        return None
    path = machine._claude_transcript_path(profile, native)
    if not path:
        return None
    source = _stamp(path)
    if source[3] <= _CLAUDE_SCAN_LIMIT:
        return None
    if previous and previous.source != source:
        raise ValueError("changed transcript")
    deadline = monotonic() + 5

    def check():
        if cancelled.is_set() or monotonic() >= deadline:
            raise InterruptedError("index preparation stopped")

    step = machine._history_index.read_claude_window(
        path, snapshot_size=source[3], prepare_bytes=_CLAUDE_INDEX_SLICE,
        max_record_bytes=min(stream._MAX_TRANSCRIPT_RECORD_CHARS, machine.cfg.history_source_max_bytes),
        max_entries=stream._MAX_TRANSCRIPT_CHAIN_ENTRIES, visible_user=stream._compact_user_cursor,
        select=None, check=check)
    if step is None:
        raise ValueError("unavailable Claude index")
    offset, worked = step
    if not offset or (previous and offset <= previous.offset) or _stamp(path) != source:
        raise ValueError("incomplete Claude index")
    return ClaudeIndexProgress(source, offset, worked)


@dataclass(frozen=True, slots=True)
class _ClaudeCursor:
    # In-flight only. Restart the interrupted page, never half of a turn.
    before: str | None
    pages: int
    count: int
    size: int
    incomplete: bool


@dataclass(frozen=True, slots=True)
class Document:
    source: tuple
    # Newest first, no events, processes, attachment bodies or query strings.
    turns: tuple[tuple[str, str | None, str, str], ...]
    incomplete: bool
    size: int
    # Aligned native projection, optionally extended by verified metadata only.
    prefix: HistorySourceFingerprint | None = None
    packed: bytes | None = None
    resume: _ClaudeCursor | None = None

    def for_cache(self):
        # A sequential scan larger than the LRU would evict every previous
        # result before its next use. Compact only complete, large projections
        # on the disk worker. No persisted text, paths or keyword index.
        if self.incomplete or self.packed is not None or self.size < 128 * 1024:
            return self
        blob = zlib.compress(json.dumps(self.turns, ensure_ascii=False, separators=(",", ":")).encode(), 1)
        if len(blob) >= self.size:
            return self
        return Document(self.source, (), False, sys.getsizeof(blob), self.prefix, blob)

    def rows(self):
        return self.turns if self.packed is None else json.loads(zlib.decompress(self.packed))


class _Projection:
    def __init__(self, cancelled, *, seconds=3, deadline=None):
        self.cancelled = cancelled
        self.end = deadline if deadline is not None else monotonic() + seconds
        self.turns = []
        self.size = 0
        self.incomplete = False
        self.index_behind = False
        self.resume = None
        self.timed_out = False
        self.preview = None

    def stopped(self):
        if self.cancelled.is_set() or self.size >= 8 * _MIB or len(self.turns) >= 4096:
            self.incomplete = True
            return True
        if monotonic() >= self.end:
            self.timed_out = True
            self.incomplete = True
            return True
        return False

    def check(self, *_):
        if self.stopped():
            raise InterruptedError("search read stopped")

    def add(self, rows):
        for row in reversed(rows):
            if self.stopped():
                return
            if row.get("continuation") == "subagent" or not row.get("done"):
                continue
            reasons = row.get("detailReasons", ())
            if "prompt_truncated" in reasons or "answer_truncated" in reasons:
                self.incomplete = True
            answer = "\n".join(
                block["text"] for block in row.get("blocks", ())
                if block.get("kind") == "text" and isinstance(block.get("text"), str)
                and block.get("channel") not in ("thinking", "commentary")
                and not block.get("background") and block.get("delivery") != "async"
            )
            self.add_text(row["id"], row.get("clientMsgId"), row.get("prompt"), answer)

    def add_text(self, turn_id, client, prompt, answer):
        prompt = chat_media_title(prompt) or ""
        if not prompt and not answer:
            return
        entry = (turn_id, client, normalize("NFC", prompt), normalize("NFC", answer))
        weight = 96 + sum(map(sys.getsizeof, entry))
        if weight > 8 * _MIB - self.size:
            self.incomplete = True
            return
        self.turns.append(entry)
        self.size += weight


def _translated(events):
    return materialize_history_turns(
        [event.model_dump(mode="json") for event in events], complete_text=True)


def _claude_in_progress(machine, sid):
    ctx = machine.sessions.get(sid)
    return ctx is not None and ctx.state != "idle" and ctx.claude_write_active


def _claude_parts(last, read, budget, out):
    """A split turn repeats the prompt. Translate it once to preserve channel boundaries."""
    if last.detail_parts > 8 or not last.messages:
        return None
    messages, timestamps, internal = [], {}, {}
    for part in range(last.detail_parts):
        out.check()
        page = last if part == last.detail_part else read(part)
        if (not page or not page.messages or page.oldest_cursor != last.oldest_cursor
                or page.detail_parts != last.detail_parts or page.detail_part != part
                or page.messages[0].uuid != last.messages[0].uuid):
            return None
        for message in page.messages[1 if part else 0:]:
            # Charge the compact payload, not the original tool bodies. Do
            # not multiply the per-page memory limit by the number of parts.
            budget -= len(json.dumps(message.message, ensure_ascii=False).encode())
            if budget < 0 or len(messages) >= 4096:
                return None
            messages.append(message)
        timestamps.update(page.timestamps)
        internal.update(page.internal_events)
    return replace(last, messages=messages, timestamps=timestamps, internal_events=internal)


def _claude(machine, path, native, size, out, *, active, previous=None):
    # Bound the structural pass separately from the resident page. The SDK's
    # whole-file reader is never used, even on an index miss.
    indexed_only = size > _CLAUDE_SCAN_LIMIT
    if not stream._SAFE_SESSION_ID.fullmatch(native) or (indexed_only and machine._history_index is None):
        raise ValueError("transcript exceeds search budget")
    budget = min(8 * _MIB, machine.cfg.history_source_max_bytes)
    record_limit = min(stream._MAX_TRANSCRIPT_RECORD_CHARS, machine.cfg.history_source_max_bytes)

    def scan(window):
        # A busy index can retry select() against a private store. Publish
        # only a verified attempt, but share its original time budget.
        result = _Projection(out.cancelled, deadline=out.end)
        cursor = previous.resume if previous else None
        before = cursor.before if cursor else None
        if cursor:
            result.turns.extend(previous.turns[:cursor.count])
            result.size = cursor.size
            result.incomplete = cursor.incomplete

        def read(part=None):
            return stream._window_page(
                native, path, window, before, limit=48, budget=budget, max_record_bytes=record_limit,
                include_uncompacted=True, soft=budget, lazy_images=True, tool_result_max=1024,
                detail_part=part, check=result.check)

        for page_number in range(cursor.pages if cursor else 0, 128):
            checkpoint = _ClaudeCursor(before, page_number, len(result.turns), result.size, result.incomplete)
            if result.stopped():
                break
            try:
                page = read()
                if page is None:
                    break
                if page.detail_parts > 1:
                    combined = _claude_parts(page, read, budget, result)
                    if combined is None:
                        result.incomplete = True
                    else:
                        page = combined
            except (stream.IndexLimit, InterruptedError):
                # Keep newer, verified turns when a previous one cannot fit.
                break
            result.add(_translated(stream.translate_history(
                page.messages, 1024, page.timestamps, page.internal_events,
                snapshot_in_progress=active and page.at_head)))
            if result.timed_out:
                break
            if not page.has_more:
                return result
            if not page.oldest_cursor or before == page.oldest_cursor:
                break
            before = page.oldest_cursor
        result.incomplete = True
        if result.timed_out and not cursor:
            result.resume = checkpoint
        return result

    # Build and validate the active branch once across all cursors.
    result = stream._read_window(path, machine._history_index, size, record_limit, scan,
                                 check=out.check, indexed_only=indexed_only)
    if result is None:
        if indexed_only:
            raise ClaudeIndexNeeded("transcript exceeds search budget")
        if out.timed_out and previous is None and machine._history_index is not None:
            # The structural index may have committed at the deadline, before
            # the first page. The second pass must revalidate the whole source.
            out.resume = _ClaudeCursor(None, 0, 0, 0, False)
            return out
        raise ValueError("unavailable transcript")
    return result


class _UnfinishedRecord(ValueError):
    """The writer has not terminated the last JSONL record yet."""


def _append_kind(path, start, end, native, out) -> Literal["metadata", "events"] | None:
    """Only known bookkeeping can leave the completed projection unchanged."""
    if not 0 < start < end or end - start > 8 * _MIB:
        return None
    events = False
    with open(path, "rb") as file:
        file.seek(start - 1)
        if file.read(1) != b"\n":
            return None
        while file.tell() < end:
            out.check()
            # A tool result or image may occupy most of the bounded suffix.
            # Validate the entire record, including any following rollback.
            line = file.readline(end - file.tell())
            if not line.endswith(b"\n"):
                raise _UnfinishedRecord("changed transcript")
            if not line.strip():
                events = True
                continue
            record = json.loads(line)
            if not isinstance(record, dict):
                return None
            payload = record.get("payload")
            if record.get("type") == "token_usage_record":
                if not isinstance(payload, dict) or payload.get("thread_id") != native:
                    return None
                continue
            if record.get("type") == "world_state":
                if (not isinstance(payload, dict) or not isinstance(payload.get("full"), bool)
                        or not isinstance(payload.get("state"), dict)):
                    return None
                continue
            if (record.get("type") == "event_msg" and isinstance(payload, dict)
                    and payload.get("type") == "token_count"):
                continue
            events = True
            if not record or record.get("type") in {"turn_context", "response_item", "compacted"}:
                continue
            if (record.get("type") != "event_msg" or not isinstance(payload, dict)
                    or not isinstance(payload.get("type"), str)):
                return None
            kind = payload["type"].lower().replace("_", "").replace("-", "")
            if "rollback" in kind or "rolledback" in kind:
                return None
    return "events" if events else "metadata"


def _projection_prefix(conn, native, cut, source, cached, out):
    # For small files the raw reader can include the entire suffix. For large
    # ones require independent evidence tying the DB cut to this rollout.
    if (not source or source.size <= 8 * _MIB or type(cut) is not int
            or not 0 < cut < source.size or source.size - cut > 8 * _MIB):
        return False
    if cached and cached.prefix and cached.prefix.size == cut:
        return history_source_extends(cached.prefix, source)
    # Cold cache. Verify the thread and a native task boundary from SQLite.
    last = conn.execute(
        "SELECT turn_id,rollout_byte_offset,rollout_end_byte_offset FROM thread_turns "
        "WHERE thread_id=? AND status='completed' ORDER BY rollout_ordinal DESC LIMIT 1",
        (native,)).fetchone()
    if not last or not all(type(x) is int for x in last[1:]) or not 0 < last[1] < last[2] <= cut:
        return False
    with open(source.path, "rb") as stream:
        meta = json.loads(stream.readline(_MIB))
        stream.seek(last[1] - 1)
        if stream.read(1) != b"\n":
            return False
        task = json.loads(stream.readline(min(_MIB, last[2] - last[1])))
    return (isinstance(meta, dict) and meta.get("type") == "session_meta"
            and isinstance(meta.get("payload"), dict) and meta["payload"].get("id") == native
            and isinstance(task, dict) and task.get("type") == "event_msg"
            and isinstance(task.get("payload"), dict) and task["payload"].get("type") == "task_started"
            and task["payload"].get("turn_id") == last[0])


def _plain_codex_segment(items, out):
    """Project ordinary completed exchanges without constructing live events.

    Leave continuations, unphased legacy messages, async delivery and item
    replacement to the history translator. Reuse its prompt and wire IDs.
    """
    if items[0]["type"] != "userMessage" or len(items) > _MAX_LIVE_ITEMS:
        return False
    seen = set()
    answers = []
    for item in items[1:]:
        channel = _assistant_channel(item.get("phase"))
        if channel == "unknown" or item.get("delivery") == "async":
            return False
        text = item.get("text")
        if not isinstance(text, str) or not text:
            continue
        key = _live_id(item.get("id") or text, "agent-message")
        if key in seen:
            return False
        seen.add(key)
        if channel == "final":
            answers.append(text)
    user = _user_message(items[0], ts=None)
    out.add_text(user.msg_id, user.client_msg_id, user.prompt, "\n".join(answers))
    return True


def _official_codex(db, sid, native, size, out, source, cached):
    # Consume one turn at a time, excluding tool bodies and reasoning in SQL.
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.15)) as conn:
        conn.execute("PRAGMA cache_size=-2048")
        conn.set_progress_handler(lambda: int(out.stopped()), 20000)
        conn.execute("BEGIN")
        cursor = conn.execute(
            "SELECT next_rollout_byte_offset FROM thread_history_projection_state WHERE thread_id=?",
            (native,)).fetchone()
        preview = out.preview if cursor == (size,) else None
        if cursor != (size,):
            out.index_behind = bool(cursor and type(cursor[0]) is int and 0 < cursor[0] < size)
            if not cursor or not _projection_prefix(conn, native, cursor[0], source, cached, out):
                return False
            suffix = _append_kind(source.path, cursor[0], size, native, out)
            if suffix is None:
                return False
            out.incomplete = suffix == "events"
        for tid, status, start, end in conn.execute(
            "SELECT turn_id,status,started_at,completed_at FROM thread_turns "
            "WHERE thread_id=? ORDER BY rollout_ordinal DESC", (native,)
        ):
            if out.stopped():
                break
            if status == "inProgress":
                continue
            if status not in {"completed", "interrupted", "failed"}:
                raise ValueError("unsupported turn status")
            turn = {"id": tid, "status": status, "startedAt": start, "completedAt": end}
            items = []
            total = 0
            for kind, data in conn.execute(
                "SELECT item_type, CASE WHEN length(CAST(item_json AS BLOB)) <= 4194304 THEN item_json END "
                "FROM thread_items WHERE thread_id=? AND turn_id=? AND item_type IN "
                "('userMessage','agentMessage') ORDER BY rollout_ordinal", (native, tid)
            ):
                if not data or (total := total + len(data)) > 8 * _MIB or out.stopped():
                    items.clear()
                    out.incomplete = True
                    break
                item = json.loads(data)
                if item.get("type") != kind:
                    raise ValueError("unexpected projection")
                if kind == "userMessage":
                    item["content"] = [part for part in item["content"] if part.get("type") == "text"]
                items.append(item)
            if not items:
                continue
            first = len(out.turns)
            parts = _segments(items)
            for i in reversed(range(len(parts))):
                if out.stopped():
                    break
                if status == "completed" and _plain_codex_segment(parts[i], out):
                    continue
                events = _translate_segment(sid, turn, parts[i], segment_index=i,
                                            segment_count=len(parts), tool_result_max=1024)
                out.add(materialize_history_turns(events, complete_text=True, include_codex_questions=True))
            if preview and len(out.turns) > first and preview(out.turns[first:]):
                preview = None
        return True


def _codex(profile, path, sid, native, size, out, source, cached):
    compressed = is_compressed_rollout(path)
    db = profile.home / "thread_history_1.sqlite"
    try:
        if db.is_file() and not db.is_symlink():
            # The catalog already verified this native session's metadata.
            # Only use decoded coordinates for an aligned native projection.
            if compressed:
                size = single_frame_rollout_size(path, check=out.check)
                if size is None:
                    size = bounded_rollout_size(path, decode_limit=8 * _MIB, check=out.check)
            if _official_codex(db, sid, native, size, out, source, cached):
                return True
    except (sqlite3.Error, ValueError, TypeError, KeyError):
        if out.turns or out.stopped():
            out.incomplete = True
            return
    if out.stopped():
        return
    # This read cannot use the ordinary pager's unbounded backwards seek for
    # a previous turn. Even a single tool record can span many megabytes.
    budget = 8 * _MIB
    if compressed:
        size = bounded_rollout_size(path, decode_limit=budget, check=out.check)
    start = 0
    for tasks in (True, False):
        boundaries = _history_boundary_records(
            path, use_turns=tasks, end_offset=size, max_scan_bytes=budget, capture=out.check)
        recent = list(islice(boundaries, 129))
        if out.stopped():
            return
        if recent:
            if size > budget or len(recent) > 128:
                start = recent[min(127, len(recent) - 1)].offset
            break
    out.incomplete = start > 0 or size > budget
    if size - start > budget:
        return
    events, _ = codex_translate_history(path, 1024, start_offset=start, end_offset=size, check=out.check)
    out.add(_translated(events))


def _stamp(path):
    info = Path(path).lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not a transcript")
    settle_file_version(info.st_ctime_ns)
    return (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _verify_snapshot(path, native, source, prefix, out):
    current = _stamp(path)
    if source == current:
        return source, prefix, False
    if not prefix or current[3] <= prefix.size:
        raise ValueError("changed transcript")
    extended = HistorySourceFingerprint.capture(path)
    if not history_source_extends(prefix, extended):
        raise ValueError("changed transcript")
    try:
        tail = _append_kind(path, prefix.size, extended.size, native, out)
    except _UnfinishedRecord:
        # A writer can split one record across writes, even during the SQLite
        # retry. Allow one short wait, then validate the entire suffix again.
        if out.end - monotonic() <= 0.025:
            raise
        if out.cancelled.wait(0.025):
            raise InterruptedError("search read stopped") from None
        out.check()
        current = _stamp(path)
        settled = HistorySourceFingerprint.capture(path)
        if (settled.size <= extended.size or not history_source_extends(extended, settled)
                or not history_source_extends(prefix, settled)):
            raise
        extended = settled
        tail = _append_kind(path, prefix.size, extended.size, native, out)
    if not tail or current != _stamp(path):
        raise ValueError("changed transcript")
    return current, extended, tail == "events"


def _codex_document(profile, path, sid, native, source, cached, out, preview=None):
    prefix = None
    if not is_compressed_rollout(path):
        prefix = HistorySourceFingerprint.capture(path)
        latest = _stamp(path)
        if source != latest:
            # Nothing has been read from SQLite yet. Re-sample once if the
            # same rollout grew while acquiring its initial fingerprint.
            if source[:3] != latest[:3] or latest[3] <= source[3]:
                raise ValueError("changed transcript")
            source = latest
            prefix = HistorySourceFingerprint.capture(path)
            if source != _stamp(path):
                raise ValueError("changed transcript")
        if (cached and cached.prefix and cached.prefix.size < prefix.size
                and history_source_extends(cached.prefix, prefix)):
            try:
                tail = _append_kind(path, cached.prefix.size, prefix.size, native, out)
            except ValueError:
                tail = None
            if tail == "metadata" and source == _stamp(path):
                return replace(cached, source=source, prefix=prefix)

    if preview and prefix and source[3] >= _EARLY_HIT_MIN_BYTES:
        # A preview is a prefix of this same newest-first, aligned SQLite
        # snapshot. A concurrent write disables it; only the final result
        # can use the more expensive append / rollback validation.
        out.preview = lambda rows: preview(rows, lambda: source == _stamp(path))
    aligned = _codex(profile, path, sid, native, source[3], out, prefix, cached)
    source, prefix, appended = _verify_snapshot(path, native, source, prefix, out)
    out.incomplete |= appended

    # The writer may have committed between the rollout stat and the SQLite
    # snapshot. Try only this thread once more, within the same deadline. An
    # unaligned index must not replace the verified partial result.
    if prefix and out.incomplete and (appended or out.index_behind) and not out.stopped():
        db = profile.home / "thread_history_1.sqlite"
        if db.is_file() and not db.is_symlink():
            retry = _Projection(out.cancelled, deadline=out.end)
            try:
                if (_official_codex(db, sid, native, prefix.size, retry, None, None)
                        and not retry.incomplete):
                    out, aligned = retry, True
            except (sqlite3.Error, ValueError, TypeError, KeyError):
                pass
            source, prefix, appended = _verify_snapshot(path, native, source, prefix, out)
            out.incomplete |= appended
    return Document(source, tuple(out.turns), out.incomplete, out.size,
                    prefix if aligned and not out.incomplete else None)


def read_document(machine, engine, sid, cached: Document | None, cancelled, *, service_home=None, preview=None) -> Document:
    # Large, cold native indexes can take several seconds even though only
    # message items are read. The whole batch has its own 12-second deadline.
    out = _Projection(cancelled, seconds=5 if engine in ("codex", "claude") else 3)
    if engine == "antigravity":
        account = machine._antigravity.account(sid)
        home, native = service_home or account.history_home(machine.sessions.get(sid)), account.native_id(sid)
        with gemini._history_files(home, native) as files:
            info = files[0][1]
            for _, meta in files:
                settle_file_version(meta.st_ctime_ns)
            source = (home, *gemini._source(*(meta for _, meta in files)))
        if cached and cached.source == source:
            return cached
        history = gemini.read_native_history(home, native, None, check=out.check)
        if history is None or history.source != source[1:]:
            raise ValueError("unavailable transcript")
        out.incomplete = info.st_size > gemini._MAX_TRANSCRIPT_BYTES or history.transcript.has_incomplete_replies
        for events in reversed(history.transcript.groups.values()):
            if out.stopped():
                break
            out.add(materialize_history_turns(events, complete_text=True, include_live_detail=True,
                                              preserve_steered_tools=True, preserve_block_order=True))
    else:
        if engine == "claude":
            profile, native = machine._claude_target(sid)
            path = machine._claude_transcript_path(profile, native)
        elif engine == "codex":
            profile, native = machine._codex_target(sid)
            path = machine._codex_rollout_for_wire(sid)
            if path and not any(machine._codex_catalog_rollout_is_profile_local(
                    profile, path, archived=archived) for archived in (False, True)):
                raise ValueError("rollout outside profile")
        else:
            raise ValueError("unsupported harness")
        if not path:
            raise ValueError("missing transcript")
        source = _stamp(path)
        if engine == "claude":
            # Claude's terminal SDK result does not change the JSONL. The
            # same bytes can describe an open turn or a completed exchange.
            active = _claude_in_progress(machine, sid)
            source = (*source, active)
        if cached and cached.source == source and not cached.incomplete:
            return cached
        if engine == "codex":
            return _codex_document(profile, path, sid, native, source, cached, out, preview)
        previous = cached if cached and cached.resume else None
        if previous and previous.source != source:
            raise ValueError("changed transcript")
        out = _claude(machine, path, native, source[3], out, active=active, previous=previous)
        if source != (*_stamp(path), _claude_in_progress(machine, sid)):
            raise ValueError("changed transcript")
    return Document(source, tuple(out.turns), out.incomplete, out.size, resume=out.resume)
