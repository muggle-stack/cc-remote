"""Read the durable public-message projection of a local Codex rollout."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, replace
from itertools import chain
from pathlib import Path
from typing import TypeVar

from cc_remote.task_store import TASK_SERVER, parse_task_receipt
from cc_remote.wrapper.codex_stream import reasoning_summary
from cc_remote.wrapper.history_store import (
    HistorySourceFingerprint, history_source_extends, public_question_input,
)
from cc_remote.wrapper.sanitize import bounded_text


_Row = TypeVar("_Row")
ReadNavigationItem = Callable[[str, dict, int], tuple[dict | None, int]]
_DELTA_MIN_TURNS = 128


def _item_start_column(conn: sqlite3.Connection) -> str:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(thread_items)")}
    if "started_at_ms" in columns and "created_at_ms" in columns:
        return "coalesce(started_at_ms, created_at_ms)"
    if "started_at_ms" in columns:
        return "started_at_ms"
    return "created_at_ms" if "created_at_ms" in columns else "NULL"


def read_codex_item_starts(
    home: Path, native_id: str, turn_id: str, item_ids: list[str],
) -> dict[tuple[str, str], int]:
    """Refine a split official turn by exact native identities, never by ordinal."""
    db = home / "thread_history_1.sqlite"
    try:
        if not db.is_file():
            return {}
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)) as conn:
            conn.execute("BEGIN")
            column = _item_start_column(conn)
            if column == "NULL":
                return {}
            starts = {}
            for offset in range(0, len(item_ids), 500):
                ids = item_ids[offset:offset + 500]
                for iid, kind, stamp in conn.execute(
                    f"SELECT item_id, item_type, {column} FROM thread_items "
                    f"WHERE thread_id=? AND turn_id=? AND item_id IN ({','.join('?' for _ in ids)})",
                    (native_id, turn_id, *ids),
                ):
                    if type(stamp) is int:
                        starts[iid, kind] = stamp
            return starts
    except (OSError, sqlite3.Error):
        # A busy or older native index cannot make the official page fail.
        return {}


@dataclass(frozen=True)
class CodexArchiveLocation:
    native_turn_id: str
    # An assistant-only prefix ahead of actual users is -1. An independent
    # assistant-only turn has index and count zero.
    user_index: int
    user_count: int
    rollout_span: tuple[int, int] | None = None


def find_codex_archive_location(
    home: Path, native_id: str, rollout: str, visible_id: str,
    known: CodexArchiveLocation | None,
) -> CodexArchiveLocation | None:
    """Resolve only the requested turn in the native projection.

    A cached browser archive can outlive the reader's in-memory locators.
    Older native schemas omit byte offsets; the rollout pager can still locate
    a source-proven segment using its native identity and steering order.
    """
    db = home / "thread_history_1.sqlite"
    if not db.is_file():
        return known
    location = known
    try:
        source = HistorySourceFingerprint.capture(rollout)
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=1)) as conn:
            conn.execute("BEGIN")
            projection = conn.execute(
                "SELECT next_rollout_byte_offset FROM thread_history_projection_state "
                "WHERE thread_id=?", (native_id,),
            ).fetchone()
            # Older completed turns can still have usable offsets while the
            # native database catches up with an append at the live tail.
            if (projection is None or type(projection[0]) is not int
                    or not 0 < projection[0] <= source.size):
                return known
            if location is None:
                matches = conn.execute(
                    """
                    SELECT turn_id FROM thread_turns WHERE thread_id=? AND turn_id=?
                    UNION
                    SELECT turn_id FROM thread_items
                    WHERE thread_id=? AND item_type='userMessage' AND item_id=?
                    LIMIT 2
                    """, (native_id, visible_id, native_id, visible_id),
                ).fetchall()
                if len(matches) != 1:
                    return None
                turn_id = matches[0][0]
                users = [row[0] for row in conn.execute(
                    "SELECT item_id FROM thread_items WHERE thread_id=? AND turn_id=? "
                    "AND item_type='userMessage' ORDER BY rollout_ordinal",
                    (native_id, turn_id),
                )]
                if visible_id not in users and (users or turn_id != visible_id):
                    return None
                location = CodexArchiveLocation(
                    turn_id, users.index(visible_id) if users else 0, len(users),
                )
            try:
                span = conn.execute(
                    "SELECT rollout_byte_offset, rollout_end_byte_offset FROM thread_turns "
                    "WHERE thread_id=? AND turn_id=?", (native_id, location.native_turn_id),
                ).fetchone()
            except sqlite3.OperationalError:
                span = None
        if not history_source_extends(source, HistorySourceFingerprint.capture(rollout)):
            return known
        if (span and all(type(offset) is int for offset in span)
                and 0 <= span[0] < span[1] <= projection[0]):
            location = replace(location, rollout_span=span)
        return location
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return known


def read_codex_navigation(
    home: Path, native_id: str, rollout: str,
    project: Callable[[dict, ReadNavigationItem], _Row],
    *,
    previous_source: HistorySourceFingerprint | None = None,
    previous_versions: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, _Row], HistorySourceFingerprint] | None:
    """Use a known native schema at an exact rollout cut, or let history fall back.

    Codex owns this database and advances its projection on append. Use a read
    transaction for visible messages, file edits and generated images. The
    ordinary history reader handles missing or lagging projections.
    """
    db = home / "thread_history_1.sqlite"
    if not db.is_file():
        return None
    try:
        source = HistorySourceFingerprint.capture(rollout)
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True,
                                     timeout=1)) as conn:
            conn.execute("BEGIN")
            cursor = conn.execute(
                "SELECT next_rollout_byte_offset FROM thread_history_projection_state "
                "WHERE thread_id=?", (native_id,),
            ).fetchone()
            if cursor != (source.size,):
                return None
            if (previous_source is not None
                    and (source.size <= previous_source.size
                         or not history_source_extends(previous_source, source))):
                previous_versions = None
            has_offsets = any(
                column[1] == "rollout_byte_offset"
                for column in conn.execute("PRAGMA table_info(thread_turns)")
            )
            offset_column = "t.rollout_byte_offset" if has_offsets else "NULL"
            turns = {}
            # Public summaries are checked per segment below. Their presence
            # on a later steer must not create a disclosure on the earlier one.
            for tid, status, started, completed, duration, is_process, first, last, start in conn.execute(
                f"""
                SELECT t.turn_id, t.status, t.started_at, t.completed_at, t.duration_ms,
                    EXISTS (SELECT 1 FROM thread_items i
                        WHERE i.thread_id=t.thread_id AND i.turn_id=t.turn_id
                        AND i.item_type NOT IN ('userMessage', 'agentMessage', 'reasoning')),
                    t.first_user_item_id, t.final_agent_item_id, {offset_column}
                FROM thread_turns t WHERE t.thread_id=? ORDER BY t.rollout_ordinal
                """, (native_id,),
            ):
                if status not in {"completed", "inProgress", "interrupted", "failed"}:
                    return None
                turns[tid] = {
                    "id": tid, "status": status, "startedAt": started, "completedAt": completed,
                    "durationMs": duration, "items": [],
                    "source_start": start if type(start) is int and 0 <= start < source.size else None,
                    "has_process": bool(is_process),
                    "anchors": {value for value in (first, last) if value is not None},
                }
            versions = {}
            if len(turns) >= _DELTA_MIN_TURNS and any(
                column[1] == "updated_at_ordinal"
                for column in conn.execute("PRAGMA table_info(thread_items)")
            ):
                # Counts detect removed items. The native mutation ordinal
                # detects late writes to an earlier turn even at equal counts.
                # One statement for the thread. Keep the two index probes
                # separate so max() can use the last entry of each turn.
                for tid, count, latest in conn.execute(
                    """
                    SELECT t.turn_id,
                        (SELECT count(*) FROM thread_items i
                         WHERE i.thread_id=t.thread_id AND i.turn_id=t.turn_id),
                        (SELECT max(i.updated_at_ordinal) FROM thread_items i
                         WHERE i.thread_id=t.thread_id AND i.turn_id=t.turn_id)
                    FROM thread_turns t WHERE t.thread_id=? ORDER BY t.rollout_ordinal
                    """, (native_id,),
                ):
                    turn = turns[tid]
                    versions[tid] = json.dumps([
                        turn["status"], turn["startedAt"], turn["completedAt"], turn["durationMs"],
                        turn["source_start"], turn["has_process"], sorted(turn["anchors"]),
                        count, latest,
                    ], separators=(",", ":"))
            changed = [tid for tid in turns if not previous_versions or not versions
                       or previous_versions.get(tid) != versions[tid]]
            incremental = bool(previous_versions and versions and len(changed) <= len(turns) // 4)
            query = f"""
                SELECT turn_id, item_id, item_type, {_item_start_column(conn)},
                    CASE WHEN item_type='reasoning' THEN json_extract(item_json, '$.summary')
                         WHEN item_type NOT IN ('fileChange', 'imageGeneration') THEN item_json END
                FROM thread_items
                WHERE thread_id=? {{scope}} AND
                    (item_type IN ('userMessage', 'agentMessage', 'fileChange', 'imageGeneration')
                    OR CASE WHEN item_type='reasoning' THEN json_array_length(item_json, '$.summary') > 0
                    WHEN item_type='functionCallOutput' THEN
                        (json_extract(item_json, '$.namespace')='codex_app'
                         AND json_extract(item_json, '$.name') IN
                             ('create_thread', 'send_message_to_thread', 'handoff_thread'))
                        OR (json_extract(item_json, '$.namespace')='cc_remote_tasks'
                            AND json_extract(item_json, '$.name')='task_result')
                    WHEN item_type='mcpToolCall' AND length(CAST(item_json AS BLOB)) <= 131072 THEN
                        json_extract(item_json, '$.server') IN ('cc_remote_ask', 'cc-remote-ask')
                        AND json_extract(item_json, '$.tool')='ask_user'
                    ELSE 0 END)
                ORDER BY rollout_ordinal
                """
            if incremental:
                turns = {tid: turns[tid] for tid in changed}
                items = chain.from_iterable(
                    conn.execute(query.format(scope="AND turn_id=?"), (native_id, tid))
                    for tid in changed
                )
            else:
                items = conn.execute(query.format(scope=""), (native_id,))
            for tid, iid, item_type, started, data in items:
                # Retain item order for steering and read large bodies only
                # while projecting their own segment.
                if item_type == "reasoning" and not reasoning_summary({"summary": json.loads(data)}):
                    continue
                deferred = item_type in {"fileChange", "imageGeneration", "reasoning"}
                item = {"id": iid, "type": item_type} if deferred else json.loads(data)
                if (tid not in turns or not isinstance(item, dict)
                        or item.get("id") != iid or item.get("type") != item_type):
                    return None
                native = turns[tid]
                if not deferred:
                    native["anchors"].discard(iid)
                if item_type == "userMessage":
                    content = item.get("content")
                    if not isinstance(content, list) or any(not isinstance(p, dict) for p in content):
                        return None
                    item = {**item, "content": [p for p in content if p.get("type") == "text"],
                            "_archive_images": any(p.get("type") in {"image", "localImage"} for p in content)}
                elif item_type == "agentMessage" and not isinstance(item.get("text"), str):
                    return None
                elif item_type == "mcpToolCall":
                    if not public_question_input(item.get("arguments")):
                        continue
                elif item_type == "functionCallOutput" and item.get("namespace") == TASK_SERVER:
                    receipt = parse_task_receipt(item)
                    if receipt is None:
                        continue
                    if "_task_origin" not in native:
                        # The lightweight SELECT deliberately drops most tools.
                        # Check the actual opener, without reading tool bodies.
                        first = conn.execute(
                            "SELECT item_id FROM thread_items WHERE thread_id=? AND turn_id=? "
                            "ORDER BY rollout_ordinal LIMIT 1", (native_id, tid),
                        ).fetchone()
                        native["_task_origin"] = "callback" if first[0] == iid else "in_turn"
                    title, _ = bounded_text(receipt.get("title"), 120)
                    # Keep the native boundary and its label without retaining
                    # a session's worth of command output in the archive reader.
                    item["output"] = json.dumps({
                        "task_id": receipt["task_id"], "state": receipt["state"], "title": title,
                    })
                if type(started) is int:
                    item["startedAtMs"] = started
                native["items"].append(item)
            if (any(turn["anchors"] for turn in turns.values())
                    or not history_source_extends(source, HistorySourceFingerprint.capture(rollout))):
                return None

            def read_item(turn_id: str, marker: dict, limit: int) -> tuple[dict | None, int]:
                row = conn.execute(
                    """
                    SELECT CASE
                        WHEN length(CAST(item_json AS BLOB)) <= ? THEN CAST(item_json AS BLOB)
                        WHEN item_type = 'imageGeneration' THEN CAST(json_object(
                            'id', json_extract(item_json, '$.id'),
                            'type', json_extract(item_json, '$.type'),
                            'status', substr(json_extract(item_json, '$.status'), 1, 64),
                            'savedPath', substr(json_extract(item_json, '$.savedPath'), 1, 16384)
                        ) AS BLOB)
                    END
                    FROM thread_items WHERE thread_id=? AND turn_id=? AND item_id=? AND item_type=?
                    """, (limit, native_id, turn_id, marker["id"], marker["type"]),
                ).fetchone()
                if row is None or row[0] is None:
                    return None, 0
                raw = row[0]
                try:
                    item = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    return None, len(raw)
                if (not isinstance(item, dict) or item.get("id") != marker["id"]
                        or item.get("type") != marker["type"]):
                    return None, len(raw)
                return item, len(raw)

            rows = {tid: project(turn, read_item) for tid, turn in turns.items()}
        current = HistorySourceFingerprint.capture(rollout)
        return (versions, rows, source) if history_source_extends(source, current) else None
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None
