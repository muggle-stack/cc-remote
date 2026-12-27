"""Private, on-demand display groups for Codex child rollouts.

The staging database is anonymous and closed after translation. Only bounded
public display groups survive in a temporary file. Neither the task dock nor
the settings reader creates one.
"""
from __future__ import annotations

from array import array
from collections import OrderedDict
from contextlib import closing
import errno
import json
import sqlite3
import tempfile
import threading


_MAX_GROUPS = 200_000
_MAX_PACKED = 256 * 1024 * 1024
_MAX_GROUP_INPUT = 32 * 1024 * 1024
_LIMIT_ERROR = "协作代理过程超过本机索引预算"


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


class _Staging:
    """Keep first occurrence order, including late authoritative tool results."""

    def __init__(self, db):
        self.db = db
        self.count = 0
        db.executescript("""
            PRAGMA temp_store=FILE;
            PRAGMA cache_size=-2048;
            PRAGMA journal_mode=OFF;
            PRAGMA page_size=4096;
            PRAGMA max_page_count=131072;
            CREATE TABLE events (key TEXT, kind TEXT, body BLOB);
            CREATE INDEX by_key ON events(key, kind);
            CREATE TABLE parents (key TEXT PRIMARY KEY) WITHOUT ROWID;
        """)

    def append(self, event):
        from cc_remote.wrapper.codex_agents import _PUBLIC_EVENTS
        from cc_remote.wrapper.machine import _turn_detail_event_group

        if event.type not in _PUBLIC_EVENTS:
            return
        row = event.model_dump(exclude_none=True)
        key = _turn_detail_event_group(row)
        if key is None:
            return
        self.count += 1
        if self.count > 5 * _MAX_GROUPS:
            raise ValueError(_LIMIT_ERROR)
        if row.get("kind") == "agent" and row.get("parent_id"):
            self.db.execute("INSERT OR IGNORE INTO parents VALUES (?)", ("tool:" + row["parent_id"],))
        self.db.execute("INSERT INTO events VALUES (?,?,?)", (key, event.type, _encode(row)))

    def _tool(self, key):
        hit = self.db.execute(
            "SELECT rowid, body FROM events WHERE key=? AND kind='tool_use' ORDER BY rowid DESC LIMIT 1",
            ("tool:" + key,)).fetchone()
        if hit:
            return hit[0], json.loads(hit[1])
        return None, {}

    def update_tool(self, key, tool, category, title, server, inputs):
        rowid, row = self._tool(key)
        row.update(tool=tool, category=category, title=title, server=server, input=inputs)
        self.db.execute("UPDATE events SET body=? WHERE rowid=?",
                        (_encode({k: v for k, v in row.items() if v is not None}), rowid))

    def replace_result(self, result):
        self.db.execute(
            "UPDATE events SET body=? WHERE rowid=(SELECT max(rowid) FROM events "
            "WHERE key=? AND kind='tool_result')",
            (_encode(result.model_dump(exclude_none=True)), "tool:" + result.tool_use_id))

    def message(self, key):
        _, row = self._tool(key)
        if row.get("tool", "").rsplit(".", 1)[-1] in {"send_message", "send_input", "sendInput"}:
            inputs = row.get("input")
            return inputs.get("message") if isinstance(inputs, dict) else None

    def groups(self, root_sid, ancestors, max_bytes):
        from cc_remote.wrapper.codex_agents import _public_detail
        from cc_remote.wrapper.machine import _bound_turn_detail_group, _coalesce_turn_detail_group

        step = 0
        for key, size in self.db.execute(
                "SELECT key,sum(length(body)) FROM events GROUP BY key ORDER BY min(rowid)"):
            if size > _MAX_GROUP_INPUT:
                raise ValueError(_LIMIT_ERROR)
            rows = [json.loads(body) for body, in self.db.execute(
                "SELECT body FROM events WHERE key=? ORDER BY rowid", (key,))]
            parent = key.startswith("tool:") and self.db.execute(
                "SELECT 1 FROM parents WHERE key=?", (key,)).fetchone()
            rows = _public_detail(rows, root_sid, ancestors, self.message,
                                  {key[5:]} if parent else set())
            if not rows:
                continue
            rows = _bound_turn_detail_group(_coalesce_turn_detail_group(rows), max_bytes)
            for row in rows:
                if row["type"] == "tool_use":
                    step += 1
                    row["agent_step"] = step
            yield rows


class AgentIndex:
    def __init__(self, snapshot, parent_stamp, token, status):
        self.latest = False
        self.bounds_key = None
        self.boundaries = []
        self.snapshot = snapshot
        self.parent_stamp = parent_stamp
        self.token = token
        self.status = status
        self.offsets = array("Q", [0])
        self.sizes = array("I")
        self.file = tempfile.TemporaryFile()

    def build(self, translate, root_sid, ancestors, max_bytes):
        try:
            with closing(sqlite3.connect("")) as db:
                self._pack(db, translate, root_sid, ancestors, max_bytes)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_FULL:
                raise
            raise ValueError(f"{_LIMIT_ERROR}或磁盘空间不足") from exc
        except OSError as exc:
            if exc.errno != errno.ENOSPC:
                raise
            raise ValueError("磁盘空间不足，无法建立协作代理索引") from exc

    def _pack(self, db, translate, root_sid, ancestors, max_bytes):
        staging = _Staging(db)
        translate(staging)
        for rows in staging.groups(root_sid, ancestors, max_bytes):
            data = _encode(rows)
            end = self.offsets[-1] + len(data) + 1
            if end > _MAX_PACKED or len(self.sizes) >= _MAX_GROUPS:
                raise ValueError(_LIMIT_ERROR)
            self.file.write(data)
            self.file.write(b"\n")
            self.offsets.append(end)
            # Same wire accounting as _turn_detail_page: sum of row bytes.
            self.sizes.append(len(data) - len(rows) - 1)
        self.file.flush()

    def page(self, before, limit, max_bytes):
        from cc_remote.wrapper.machine import _detail_boundaries, _detail_bounds
        if self.bounds_key != (limit, max_bytes):
            self.boundaries = _detail_boundaries(self.sizes, limit, max_bytes)
            self.bounds_key = (limit, max_bytes)
        start, end, newer = _detail_bounds(self.boundaries, before)
        self.file.seek(self.offsets[start])
        rows = []
        for _ in range(start, end):
            rows.extend(json.loads(self.file.readline()))
        return rows, bool(start), str(start) if start else None, newer is not None, newer


class AgentIndexCache:
    """Borrow exclusively. Scheduler cancellation can outlive the requesting client."""

    def __init__(self):
        self._entries = OrderedDict()
        self._targets = OrderedDict()
        self._lock = threading.Lock()
        self._closed = False

    def targets(self, path, run_id, lookup):
        from cc_remote.wrapper.rollout_io import rollout_disk_stamp
        stamp = rollout_disk_stamp(path)
        key = (stamp, run_id)
        with self._lock:
            if key in self._targets:
                self._targets.move_to_end(key)
                return self._targets[key]
        targets = lookup(path, run_id)
        if (isinstance(targets, list) and 0 < len(targets) <= 32
                and all(isinstance(target, str) and len(target) <= 128 for target in targets)
                and stamp == rollout_disk_stamp(path)):
            with self._lock:
                if not self._closed:
                    self._targets[key] = targets
                    while len(self._targets) > 64:
                        self._targets.popitem(last=False)
        return targets

    def take(self, key):
        with self._lock:
            return self._entries.pop(key, None)

    def put(self, key, entry):
        with self._lock:
            if self._closed:
                entry.file.close()
                return
            previous = self._entries.pop(key, None)
            if previous:
                previous.file.close()
            self._entries[key] = entry
            while len(self._entries) > 2:
                self._entries.popitem(last=False)[1].file.close()

    def close(self):
        with self._lock:
            self._closed = True
            for entry in self._entries.values():
                entry.file.close()
            self._entries.clear()
            self._targets.clear()
