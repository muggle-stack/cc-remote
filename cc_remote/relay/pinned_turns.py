"""Account-owned Q&A snapshots, independent of Wrapper history retention."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import Annotated
from urllib.parse import unquote
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from cc_remote.protocol import Engine, Space
from cc_remote.relay.auth import SessionClaims

_PAGE_SIZE = 32
_PAGE_BYTES = 2 * 1024 * 1024
_NO_STORE = {"Cache-Control": "no-store"}
_ACCOUNT_HEADER = "X-CC-Remote-Pin-Account"
_PIN_ID = r"^[a-f0-9]{32}$"
_Id = Annotated[str, Field(min_length=1, max_length=1024, pattern=r"^[^\x00]+$")]


class _PinModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PinSource(_PinModel):
    machine_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")]
    engine: Engine
    space: Space
    session_id: _Id
    title: Annotated[str, Field(max_length=512)] = ""

    def scope(self) -> tuple[str, str, str, str]:
        return self.machine_id, self.engine, self.space, self.session_id

    @model_validator(mode="after")
    def validate_space(self) -> PinSource:
        if self.space == "work" and self.engine in {"dsh", "antigravity"}:
            raise ValueError("invalid pin source space")
        return self


class PinSnapshot(_PinModel):
    key: _Id
    ids: Annotated[list[_Id], Field(min_length=1, max_length=64)]
    prompt: str
    reply: str
    done: bool
    promptTruncated: bool
    answerTruncated: bool


class SavePin(_PinModel):
    source: PinSource
    snapshot: PinSnapshot
    importing: bool = False


def _aliases(*ids: str) -> list[str]:
    return list(dict.fromkeys(ids))[:64]


def _merge_snapshot(prior: PinSnapshot, incoming: PinSnapshot, *, importing: bool = False) -> PinSnapshot:
    keep_prompt = not incoming.prompt or ((importing or incoming.promptTruncated) and not prior.promptTruncated)
    keep_reply = bool(prior.reply) and (
        not incoming.reply or (prior.done and not incoming.done)
        or ((importing or incoming.answerTruncated) and not prior.answerTruncated and prior.done)
    )
    return PinSnapshot(
        key=prior.key,
        ids=_aliases(prior.key, *prior.ids, incoming.key, *incoming.ids),
        prompt=prior.prompt if keep_prompt else incoming.prompt,
        reply=prior.reply if keep_reply else incoming.reply,
        done=prior.done or incoming.done,
        promptTruncated=prior.promptTruncated if keep_prompt else incoming.promptTruncated,
        answerTruncated=prior.answerTruncated if keep_reply else incoming.answerTruncated,
    )


class PinnedTurnStore:
    def __init__(self, path: Path):
        self.path = path
        # Pin text lives in a separate private DB next to the device registry.
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS pinned_turns (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, machine TEXT NOT NULL,
                    engine TEXT NOT NULL, space TEXT NOT NULL, sid TEXT NOT NULL,
                    title TEXT NOT NULL, saved_at INTEGER NOT NULL,
                    ids TEXT NOT NULL, snapshot TEXT
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS pinned_turns_owner_scope
                ON pinned_turns(owner, machine, engine, space, sid)
            """)
            db.execute("CREATE INDEX IF NOT EXISTS pinned_turns_owner_id ON pinned_turns(owner, id)")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _result(pin_id: str, source: PinSource, snapshot: PinSnapshot, saved_at: int) -> dict:
        return {**snapshot.model_dump(), "id": pin_id, "source": source.model_dump(), "saved_at": saved_at}

    def list(self, owner: str, after: str) -> dict:
        with closing(self._connect()) as db:
            cursor = db.execute("""
                SELECT *, length(CAST(snapshot AS BLOB)) AS snapshot_bytes FROM pinned_turns
                WHERE owner=? AND id>? AND snapshot IS NOT NULL
                ORDER BY id LIMIT ?
            """, (owner, after, _PAGE_SIZE + 1))
            rows = []
            size = 0
            next_cursor = None
            for row in cursor:
                if rows and (len(rows) == _PAGE_SIZE or size + row["snapshot_bytes"] > _PAGE_BYTES):
                    next_cursor = rows[-1]["id"]
                    break
                rows.append(row)
                size += row["snapshot_bytes"]
        return {
            "pins": [self._result(
                row["id"], PinSource(machine_id=row["machine"], engine=row["engine"],
                                     space=row["space"], session_id=row["sid"], title=row["title"]),
                PinSnapshot.model_validate_json(row["snapshot"]), row["saved_at"],
            ) for row in rows],
            "next": next_cursor,
        }

    def save(self, owner: str, save: SavePin) -> dict | None:
        source, snapshot = save.source, save.snapshot
        incoming_ids = _aliases(snapshot.key, *snapshot.ids)
        incoming = set(incoming_ids)
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            matches = [row for row in db.execute("""
                SELECT * FROM pinned_turns WHERE owner=? AND machine=? AND engine=? AND space=? AND sid=?
                ORDER BY saved_at DESC
            """, (owner, *source.scope())) if incoming.intersection(json.loads(row["ids"]))]
            active = next((row for row in matches if row["snapshot"] is not None), None)
            tombstone = next((row for row in matches if row["snapshot"] is None), None)
            if save.importing and tombstone is not None and active is None:
                return None
            if active is not None:
                snapshot = _merge_snapshot(PinSnapshot.model_validate_json(active["snapshot"]), snapshot,
                                           importing=save.importing)
                # An old browser may import a saved snapshot with no session title.
                source = source.model_copy(update={"title": source.title or active["title"]})
                db.execute("UPDATE pinned_turns SET title=?, ids=?, snapshot=? WHERE id=?",
                           (source.title, json.dumps(snapshot.ids), snapshot.model_dump_json(), active["id"]))
                return self._result(active["id"], source, snapshot, active["saved_at"])

            pin_id, saved_at = uuid4().hex, time.time_ns() // 1_000_000
            if tombstone is not None:
                # A deliberate re-pin gets a fresh id so a delayed delete or
                # refresh from the previous incarnation cannot alter it.
                incoming_ids = _aliases(*json.loads(tombstone["ids"]), *incoming_ids)
                db.execute("DELETE FROM pinned_turns WHERE id=?", (tombstone["id"],))
            snapshot = snapshot.model_copy(update={"ids": incoming_ids})
            db.execute("INSERT INTO pinned_turns VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (pin_id, owner, *source.scope(), source.title, saved_at,
                        json.dumps(incoming_ids), snapshot.model_dump_json()))
            return self._result(pin_id, source, snapshot, saved_at)

    def refresh(self, owner: str, pin_id: str, snapshot: PinSnapshot) -> dict | None:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM pinned_turns WHERE owner=? AND id=? AND snapshot IS NOT NULL",
                             (owner, pin_id)).fetchone()
            if row is None or not set([snapshot.key, *snapshot.ids]).intersection(json.loads(row["ids"])):
                return None
            merged = _merge_snapshot(PinSnapshot.model_validate_json(row["snapshot"]), snapshot)
            db.execute("UPDATE pinned_turns SET ids=?, snapshot=? WHERE id=?",
                       (json.dumps(merged.ids), merged.model_dump_json(), pin_id))
        source = PinSource(machine_id=row["machine"], engine=row["engine"], space=row["space"],
                           session_id=row["sid"], title=row["title"])
        return self._result(pin_id, source, merged, row["saved_at"])

    def remove(self, owner: str, pin_id: str) -> None:
        # Keep only the source/aliases to prevent a stale local migration from
        # restoring an explicitly removed pin. The saved Q&A is deleted here.
        with closing(self._connect()) as db, db:
            db.execute("UPDATE pinned_turns SET snapshot=NULL, title='' WHERE owner=? AND id=?",
                       (owner, pin_id))


def pinned_turns_router(
    store: PinnedTurnStore,
    active_claims: Callable[[Request], Awaitable[SessionClaims | None]],
    origin_allowed: Callable[[Request], bool],
    allows_machine: Callable[[SessionClaims, str], Awaitable[bool]],
    read_json: Callable[[Request, int], Awaitable[object]],
    max_body_bytes: int,
) -> APIRouter:
    router = APIRouter(prefix="/api/pinned-turns")

    async def authorize(req: Request) -> SessionClaims:
        if not origin_allowed(req):
            raise HTTPException(403, "origin_rejected", headers=_NO_STORE)
        claims = await active_claims(req)
        if claims is None:
            raise HTTPException(401, "unauthorized", headers=_NO_STORE)
        # The cookie is authoritative. A stale tab must never upload its old
        # account's saved Q&A using a newly switched browser cookie.
        try:
            expected = json.loads(unquote(req.headers.get(_ACCOUNT_HEADER, "")))
        except ValueError:
            raise HTTPException(409, "account_changed", headers=_NO_STORE) from None
        if expected != claims.subject:
            raise HTTPException(409, "account_changed", headers=_NO_STORE)
        return claims

    async def body(req: Request, model: type[SavePin] | type[PinSnapshot]):
        try:
            return model.model_validate(await asyncio.wait_for(read_json(req, max_body_bytes), timeout=10))
        except (ValueError, TimeoutError):
            raise HTTPException(400, "invalid_pin", headers=_NO_STORE) from None

    @router.get("")
    async def list_pins(req: Request, after: str = "") -> JSONResponse:
        claims = await authorize(req)
        if after and (len(after) != 32 or any(c not in "0123456789abcdef" for c in after)):
            raise HTTPException(400, "invalid_cursor", headers=_NO_STORE)
        return JSONResponse(await asyncio.to_thread(store.list, json.dumps(claims.subject), after), headers=_NO_STORE)

    @router.post("")
    async def save_pin(req: Request) -> JSONResponse:
        claims = await authorize(req)
        save = await body(req, SavePin)
        if not save.importing and not await allows_machine(claims, save.source.machine_id):
            raise HTTPException(403, "device_unavailable", headers=_NO_STORE)
        pin = await asyncio.to_thread(store.save, json.dumps(claims.subject), save)
        return JSONResponse({"pin": pin}, headers=_NO_STORE)

    @router.patch("/{pin_id}")
    async def refresh_pin(req: Request, pin_id: Annotated[str, Field(pattern=_PIN_ID)]) -> JSONResponse:
        claims = await authorize(req)
        snapshot = await body(req, PinSnapshot)
        pin = await asyncio.to_thread(store.refresh, json.dumps(claims.subject), pin_id, snapshot)
        return JSONResponse({"pin": pin}, headers=_NO_STORE)

    @router.delete("/{pin_id}", status_code=204)
    async def remove_pin(req: Request, pin_id: Annotated[str, Field(pattern=_PIN_ID)]) -> Response:
        claims = await authorize(req)
        await asyncio.to_thread(store.remove, json.dumps(claims.subject), pin_id)
        return Response(status_code=204, headers=_NO_STORE)

    return router
