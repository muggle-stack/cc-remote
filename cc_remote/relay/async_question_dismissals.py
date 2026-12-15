"""Durable account-owned dismissals for Codex's non-blocking questions."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import Annotated
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from cc_remote.protocol import Space, WireId
from cc_remote.relay.auth import SessionClaims

_NO_STORE = {"Cache-Control": "no-store"}
_ACCOUNT_HEADER = "X-CC-Remote-Question-Account"


class QuestionScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    machine_id: WireId
    session_id: WireId
    space: Space


class QuestionRef(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    message_id: WireId
    index: Annotated[int, Field(ge=0, lt=16)]


class AsyncQuestionDismissals:
    def __init__(self, path: Path):
        self.path = path
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        os.chmod(path, 0o600)
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS async_question_dismissals (
                    owner TEXT NOT NULL,
                    machine TEXT NOT NULL,
                    space TEXT NOT NULL,
                    sid TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    question_index INTEGER NOT NULL,
                    PRIMARY KEY (owner, machine, space, sid, message_id, question_index)
                ) WITHOUT ROWID
            """)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5)

    def list(self, owner: str, scope: QuestionScope) -> list[tuple[str, int]]:
        with closing(self._connect()) as db:
            return db.execute("""
                SELECT message_id, question_index FROM async_question_dismissals
                WHERE owner=? AND machine=? AND space=? AND sid=?
            """, (owner, scope.machine_id, scope.space, scope.session_id)).fetchall()

    def dismiss(self, owner: str, scope: QuestionScope, question: QuestionRef) -> None:
        with closing(self._connect()) as db, db:
            db.execute("""
                INSERT OR IGNORE INTO async_question_dismissals
                VALUES (?, ?, ?, ?, ?, ?)
            """, (owner, scope.machine_id, scope.space, scope.session_id,
                  question.message_id, question.index))


def async_question_dismissals_router(
    store: AsyncQuestionDismissals,
    active_claims: Callable[[Request], Awaitable[SessionClaims | None]],
    origin_allowed: Callable[[Request], bool],
    allows_machine: Callable[[SessionClaims, str], Awaitable[bool]],
    read_json: Callable[[Request, int], Awaitable[object]],
) -> APIRouter:
    router = APIRouter(prefix="/api/async-question-dismissals")

    async def owner_for(req: Request, scope: QuestionScope) -> str:
        if not origin_allowed(req):
            raise HTTPException(403, "origin_rejected", headers=_NO_STORE)
        claims = await active_claims(req)
        if claims is None:
            raise HTTPException(401, "unauthorized", headers=_NO_STORE)
        # A tab rendered for one account can't save using another tab's new cookie.
        try:
            expected = json.loads(unquote(req.headers.get(_ACCOUNT_HEADER, "")))
        except ValueError:
            raise HTTPException(409, "account_changed", headers=_NO_STORE) from None
        if expected != claims.subject:
            raise HTTPException(409, "account_changed", headers=_NO_STORE)
        if not await allows_machine(claims, scope.machine_id):
            raise HTTPException(403, "device_unavailable", headers=_NO_STORE)
        return json.dumps(claims.subject)

    @router.get("")
    async def list_dismissed(req: Request, scope: Annotated[QuestionScope, Query()]) -> JSONResponse:
        owner = await owner_for(req, scope)
        dismissed = await asyncio.to_thread(store.list, owner, scope)
        return JSONResponse({"dismissed": dismissed}, headers=_NO_STORE)

    @router.put("", status_code=204)
    async def dismiss(req: Request, scope: Annotated[QuestionScope, Query()]) -> Response:
        owner = await owner_for(req, scope)
        try:
            question = QuestionRef.model_validate(await asyncio.wait_for(read_json(req, 2048), timeout=5))
        except (ValueError, TimeoutError):
            raise HTTPException(400, "invalid_question_reference", headers=_NO_STORE) from None
        await asyncio.to_thread(store.dismiss, owner, scope, question)
        return Response(status_code=204, headers=_NO_STORE)

    return router
