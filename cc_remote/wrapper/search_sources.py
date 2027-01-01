"""Bounded, read-only question/answer projections. Never start an SDK for search."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from itertools import islice
import json
from pathlib import Path
import sqlite3
import stat
import sys
from time import monotonic
from unicodedata import normalize
import zlib

from cc_remote.media_upload import chat_media_title
from cc_remote.wrapper import antigravity_history as gemini
from cc_remote.wrapper.codex_history import _segments, _translate_segment, _user_message
from cc_remote.wrapper.codex_stream import (
    _MAX_LIVE_ITEMS, _assistant_channel, _history_boundary_records, _live_id, codex_translate_history,
)
from cc_remote.wrapper.history_store import (
    HistorySourceFingerprint, history_source_extends, materialize_history_turns,
)
from cc_remote.wrapper.rollout_io import bounded_rollout_size, is_compressed_rollout, single_frame_rollout_size
from cc_remote.wrapper.stream import transcript_compact_history_page, translate_history

_MIB = 1024 * 1024


@dataclass(frozen=True, slots=True)
class Document:
    source: tuple
    # Newest first, no events, processes, attachment bodies or query strings.
    turns: tuple[tuple[str, str | None, str, str], ...]
    incomplete: bool
    size: int
    # Only an aligned official projection can establish a reusable prefix.
    prefix: HistorySourceFingerprint | None = None
    packed: bytes | None = None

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
    def __init__(self, cancelled, *, seconds=3):
        self.cancelled = cancelled
        self.end = monotonic() + seconds
        self.turns = []
        self.size = 0
        self.incomplete = False

    def stopped(self):
        if self.cancelled.is_set() or monotonic() >= self.end or self.size >= 8 * _MIB or len(self.turns) >= 4096:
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


def _claude(machine, path, native, size, out, *, active):
    # An unindexed giant transcript must not trigger an unbounded graph walk.
    if size > min(128 * _MIB, machine.cfg.history_source_max_bytes):
        raise ValueError("transcript exceeds search budget")
    before = None
    for _ in range(12):
        if out.stopped():
            break
        page = transcript_compact_history_page(
            native, path=path, before=before, limit=48, snapshot_size=size, lazy_images=True,
            max_payload_bytes=8 * _MIB, soft_payload_bytes=2 * _MIB, include_uncompacted=True,
            tool_result_max=1024, index_store=machine._history_index, check=out.check)
        if page is None:
            out.incomplete = True
            break
        out.incomplete |= page.detail_parts > 1
        out.add(_translated(translate_history(
            page.messages, 1024, page.timestamps, page.internal_events,
            snapshot_in_progress=active and page.at_head)))
        if not page.has_more:
            return
        if not page.oldest_cursor or before == page.oldest_cursor:
            break
        before = page.oldest_cursor
    out.incomplete = True


def _append_only(path, start, end, out):
    """Reject a rollback, an unrelated stream or an unbounded catch-up scan."""
    if not 0 < start < end or end - start > 8 * _MIB:
        return False
    with open(path, "rb") as file:
        file.seek(start - 1)
        if file.read(1) != b"\n":
            return False
        while file.tell() < end:
            out.check()
            # A tool result or image may occupy most of the bounded suffix.
            # Validate the entire record, including any following rollback.
            line = file.readline(end - file.tell())
            if not line.endswith(b"\n"):
                return False
            if not line.strip():
                continue
            record = json.loads(line)
            if not isinstance(record, dict):
                return False
            if not record or record.get("type") in {"turn_context", "response_item", "compacted"}:
                continue
            payload = record.get("payload")
            if (record.get("type") != "event_msg" or not isinstance(payload, dict)
                    or not isinstance(payload.get("type"), str)):
                return False
            kind = payload["type"].lower().replace("_", "").replace("-", "")
            if "rollback" in kind or "rolledback" in kind:
                return False
    return True


def _projection_prefix(conn, native, cut, source, cached, out):
    # For small files the raw reader can include the entire suffix. For large
    # ones require independent evidence tying the DB cut to this rollout.
    if (not source or source.size <= 8 * _MIB or type(cut) is not int
            or not _append_only(source.path, cut, source.size, out)):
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
        if cursor != (size,):
            if not cursor or not _projection_prefix(conn, native, cursor[0], source, cached, out):
                return False
            out.incomplete = True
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
            parts = _segments(items)
            for i in reversed(range(len(parts))):
                if out.stopped():
                    break
                if status == "completed" and _plain_codex_segment(parts[i], out):
                    continue
                events = _translate_segment(sid, turn, parts[i], segment_index=i,
                                            segment_count=len(parts), tool_result_max=1024)
                out.add(materialize_history_turns(events, complete_text=True, include_codex_questions=True))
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
    return (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def read_document(machine, engine, sid, cached: Document | None, cancelled, *, service_home=None) -> Document:
    # Large, cold native indexes can take several seconds even though only
    # message items are read. The whole batch has its own 12-second deadline.
    out = _Projection(cancelled, seconds=5 if engine == "codex" else 3)
    prefix = None
    aligned = False
    if engine == "antigravity":
        account = machine._antigravity.account(sid)
        home, native = service_home or account.history_home(machine.sessions.get(sid)), account.native_id(sid)
        with gemini._open_transcript(home, native) as (_, info):
            source = (home, *gemini._source(info))
        if cached and cached.source == source:
            return cached
        history = gemini.read_native_history(home, native, None, check=out.check)
        if history is None or history.source != source[1:]:
            raise ValueError("unavailable transcript")
        out.incomplete = info.st_size > gemini._MAX_TRANSCRIPT_BYTES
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
        if cached and cached.source == source:
            return cached
        if engine == "claude":
            _claude(machine, path, native, source[3], out, active=active)
        else:
            if not is_compressed_rollout(path):
                prefix = HistorySourceFingerprint.capture(path)
                if source != _stamp(path):
                    raise ValueError("changed transcript")
            aligned = _codex(profile, path, sid, native, source[3], out, prefix, cached)
        current = _stamp(path)
        if engine == "claude":
            current = (*current, _claude_in_progress(machine, sid))
        if source != current:
            # A live Codex turn may append while the SQLite transaction reads
            # previously completed turns. Never cache that partial snapshot or
            # carry it across a rewrite, rotation, truncation or stale index.
            if prefix is None or current[3] <= prefix.size:
                raise ValueError("changed transcript")
            extended = HistorySourceFingerprint.capture(path)
            if (not history_source_extends(prefix, extended)
                    or not _append_only(extended.path, prefix.size, extended.size, out)):
                raise ValueError("changed transcript")
            out.incomplete = True
    return Document(source, tuple(out.turns), out.incomplete, out.size,
                    prefix if aligned and not out.incomplete else None)
