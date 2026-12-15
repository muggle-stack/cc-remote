"""Read the durable public-message projection of a local Codex rollout."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import TypeVar

from cc_remote.wrapper.history_store import (
    HistorySourceFingerprint, history_source_extends,
)


_Row = TypeVar("_Row")
ReadNavigationItem = Callable[[str, dict, int], tuple[dict | None, int]]


def read_codex_navigation(
    home: Path, native_id: str, rollout: str,
    project: Callable[[dict, ReadNavigationItem], list[_Row]],
) -> list[_Row] | None:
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
            turns = {}
            for tid, status, started, completed, duration, is_process, first, last in conn.execute(
                """
                SELECT t.turn_id, t.status, t.started_at, t.completed_at, t.duration_ms,
                    EXISTS (SELECT 1 FROM thread_items i
                        WHERE i.thread_id=t.thread_id AND i.turn_id=t.turn_id
                        AND i.item_type NOT IN ('userMessage', 'agentMessage')),
                    t.first_user_item_id, t.final_agent_item_id
                FROM thread_turns t WHERE t.thread_id=? ORDER BY t.rollout_ordinal
                """, (native_id,),
            ):
                if status not in {"completed", "inProgress", "interrupted", "failed"}:
                    return None
                turns[tid] = {
                    "id": tid, "status": status, "startedAt": started, "completedAt": completed,
                    "durationMs": duration, "items": [],
                    "has_process": bool(is_process),
                    "anchors": {value for value in (first, last) if value is not None},
                }
            for tid, iid, item_type, data in conn.execute(
                """
                SELECT turn_id, item_id, item_type,
                    CASE WHEN item_type NOT IN ('fileChange', 'imageGeneration') THEN item_json END
                FROM thread_items
                WHERE thread_id=? AND (item_type IN ('userMessage', 'agentMessage', 'fileChange', 'imageGeneration')
                    OR CASE WHEN item_type='functionCallOutput' THEN
                        json_extract(item_json, '$.namespace')='codex_app'
                        AND json_extract(item_json, '$.name') IN
                            ('create_thread', 'send_message_to_thread', 'handoff_thread')
                    ELSE 0 END)
                ORDER BY rollout_ordinal
                """, (native_id,),
            ):
                # Retain item order for steering and read large bodies only
                # while projecting their own segment.
                deferred = item_type in {"fileChange", "imageGeneration"}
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

            rows = [row for turn in turns.values() for row in project(turn, read_item)]
        current = HistorySourceFingerprint.capture(rollout)
        return rows if history_source_extends(source, current) else None
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None
