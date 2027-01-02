"""Private reading copies of temporary Claude/Codex chats, never resumable sessions."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import stat
import zlib

from cc_remote.protocol import (
    AssistantMsgEnd, AssistantMsgStart, BTW_RECORD_LIMIT, BtwSessionInfo,
    Delta, TurnEnd, TurnResult, UserMsg,
)


# Bound both local storage and the uncompressed, selected-tab replay. Running
# out of room must never silently evict another tab or block a live turn.
MAX_STORED = 32 * 1024 * 1024
MAX_REPLAY = 4 * 1024 * 1024
MAX_EVENTS = 1024
READ_ONLY_REASON = "原侧聊已结束，仅保留对话文字。点 × 可删除记录。"


def _project(user, groups, end):
    # A positive list, independent of the wire schema. Never serialize arbitrary
    # event envelopes, SDK input, raw thinking, tools, pending questions or media.
    names = [file["filename"] for file in user.files or ()]
    prompt = user.prompt
    if user.images:
        prompt += ("\n" if prompt else "") + f"〔图片 × {len(user.images)}〕"
    messages = []
    for events in groups:
        # A repaired Codex command can share an item with AssistantMsgStart.
        # Only message events carry the channel and timestamps we persist.
        group = [e for e in events if isinstance(e, (AssistantMsgStart, Delta, AssistantMsgEnd))]
        if any(e.channel == "thinking" for e in group):
            continue
        deltas = [e for e in group if isinstance(e, Delta)]
        if not deltas:
            continue
        channel = next((e.channel for e in reversed(group) if e.channel != "unknown"), "unknown")
        messages.append([deltas[0].message_id, group[0].ts, group[-1].ts, channel,
                         "".join(e.text for e in deltas)])
    terminal = None if end is None else [
        end.ts, end.result.subtype, end.result.duration_ms, end.result.is_error]
    return [user.msg_id, user.ts, prompt, names, messages, terminal]


def _encode(snapshot):
    truncated, rows = snapshot
    parts = []
    size, events = 2, 0
    for row in reversed(rows):
        turn = _project(*row)
        part = json.dumps(turn, ensure_ascii=False, separators=(",", ":")).encode()
        # Allow room for wire envelopes added during replay.
        count = 2 + 3 * len(turn[4])
        size += len(part) + 1 + count * 320
        events += count
        if size > MAX_REPLAY or events > MAX_EVENTS:
            truncated = True
            break
        parts.append(part)
    if not parts:
        raise ValueError("no complete turn fits the reading copy")
    return zlib.compress(b"[" + b",".join(reversed(parts)) + b"]", 1), truncated


def _decode(blob):
    decoder = zlib.decompressobj()
    data = decoder.decompress(blob, MAX_REPLAY)
    if not decoder.eof or decoder.unused_data:
        raise ValueError("bad reading copy")
    frames = []
    for msg_id, ts, prompt, names, messages, end in json.loads(data):
        frames.append(UserMsg(msg_id=msg_id, ts=ts, prompt=prompt,
                              files=[{"filename": name} for name in names] or None))
        for mid, start, finish, channel, text in messages:
            frames.extend((
                AssistantMsgStart(message_id=mid, ts=start, channel=channel),
                Delta(message_id=mid, ts=finish, channel=channel, text=text),
                AssistantMsgEnd(message_id=mid, ts=finish, channel=channel),
            ))
        if end:
            at, subtype, duration, failed = end
            frames.append(TurnEnd(ts=at, result=TurnResult(
                subtype=subtype, duration_ms=duration, is_error=failed)))
        if len(frames) > MAX_EVENTS:
            raise ValueError("bad reading copy size")
    return frames


class BtwRecords:
    """Only open a database on first use. The catalog never reads any body."""

    def __init__(self, root: Path, machine: str):
        self.path = root / "btw-records" / "history.sqlite3"
        self.machine = machine

    @contextmanager
    def _db(self):
        folder = self.path.parent
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("unsafe side chat directory")
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                raise OSError("unsafe side chat file")
        finally:
            os.close(fd)
        db = sqlite3.connect(self.path, timeout=1)
        try:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("""CREATE TABLE IF NOT EXISTS records (
                machine TEXT NOT NULL, owner TEXT NOT NULL, sid TEXT NOT NULL,
                parent TEXT NOT NULL, engine TEXT NOT NULL, created REAL NOT NULL,
                body BLOB NOT NULL, truncated INTEGER NOT NULL,
                PRIMARY KEY (machine, owner, sid))""")
            with db:
                yield db
        finally:
            db.close()

    async def _run(self, operation, *args):
        # If the caller is cancelled, finish its transaction before it releases
        # the catalog lock. A late write must never undo a user's close.
        task = asyncio.create_task(asyncio.to_thread(operation, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def save(self, ctx):
        history = ctx.btw_history
        if not history or not history.turns:
            return
        # Snapshot on the producer's event loop before yielding to the worker.
        # BtwHistory replaces coalesced chunks rather than mutating old deltas.
        rows = [
            (turn.user, [tuple(group.events.values()) for key, group in turn.items.items()
                         if key.startswith("message:")], turn.end)
            for turn in history.turns.values()
        ]
        await self._run(self._save, ctx.owner_client_id, ctx.key, ctx.parent_sid,
                        ctx.engine, ctx.btw_created_at, (history.truncated, rows))

    def _save(self, owner, sid, parent, engine, created, snapshot):
        body, truncated = _encode(snapshot)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(machine, owner, sid) DO UPDATE SET
                    body=excluded.body, truncated=excluded.truncated, parent=excluded.parent""",
                       (self.machine, owner, sid, parent, engine, created, body, truncated))
            n, size = db.execute("""SELECT sum(machine=? AND owner=?), sum(length(body))
                                   FROM records""", (self.machine, owner)).fetchone()
            if n > BTW_RECORD_LIMIT or size > MAX_STORED:
                raise ValueError("side chat reading copy quota exceeded")

    async def catalog(self, owner):
        if not self.path.exists():
            return []
        return await self._run(self._catalog, owner)

    def _catalog(self, owner):
        with self._db() as db:
            rows = db.execute("""SELECT sid, parent, engine, created FROM records
                                 WHERE machine=? AND owner=? ORDER BY created, sid LIMIT ?""",
                              (self.machine, owner, BTW_RECORD_LIMIT))
            return [BtwSessionInfo(btw_sid=sid, parent_sid=parent, engine=engine,
                                   created_at=created, read_only=True)
                    for sid, parent, engine, created in rows
                    if sid.startswith("btw-") and engine in ("codex", "claude")]

    async def read(self, owner, sid):
        if self.path.exists():
            return await self._run(self._read, owner, sid)

    def _read(self, owner, sid):
        with self._db() as db:
            row = db.execute("""SELECT body, truncated FROM records
                WHERE machine=? AND owner=? AND sid=? AND length(body)<=?""",
                             (self.machine, owner, sid, MAX_STORED)).fetchone()
        if row:
            return _decode(row[0]), bool(row[1])

    async def delete(self, owner, sid):
        if self.path.exists():
            return await self._run(self._delete, owner, sid)

    def _delete(self, owner, sid):
        with self._db() as db:
            row = db.execute("""DELETE FROM records WHERE machine=? AND owner=? AND sid=?
                                RETURNING parent""", (self.machine, owner, sid)).fetchone()
            return row[0] if row else None

    async def reparent(self, old, new):
        if self.path.exists():
            await self._run(self._reparent, old, new)

    def _reparent(self, old, new):
        with self._db() as db:
            db.execute("UPDATE records SET parent=? WHERE machine=? AND parent=?",
                       (new, self.machine, old))
