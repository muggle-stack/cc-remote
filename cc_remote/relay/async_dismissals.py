"""Account-owned dismissals for Codex questions and terminal task alerts."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import closing
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import unquote

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from cc_remote.protocol import MAX_BACKGROUND_PROCESS_ITEMS, MAX_SAFE_WIRE_INTEGER, Space, WireId
from cc_remote.relay.auth import SessionClaims

_NO_STORE = {"Cache-Control": "no-store"}
_ACCOUNT_HEADER = "X-CC-Remote-Question-Account"
_TASK_ACCOUNT_HEADER = "X-CC-Remote-Task-Account"
_TASK_REVIEW_LIMIT = 256


class DismissalScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    machine_id: WireId
    session_id: WireId
    space: Space


class QuestionRef(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    message_id: WireId
    index: Annotated[int, Field(ge=0, lt=16)]


class TaskReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    item_id: str = Field(pattern=r"^async-task:[A-Za-z0-9][A-Za-z0-9._:@-]*$", max_length=128)
    status: Literal["succeeded", "failed", "cancelled", "interrupted", "declined"]
    started_ms: int | None = Field(ge=0, le=MAX_SAFE_WIRE_INTEGER)
    turn_id: WireId | None


class TaskReviews(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    reviewed: list[TaskReview] = Field(max_length=MAX_BACKGROUND_PROCESS_ITEMS)


class AsyncDismissals:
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
            db.execute("""
                CREATE TABLE IF NOT EXISTS task_alert_reviews (
                    id INTEGER PRIMARY KEY,
                    owner TEXT NOT NULL, machine TEXT NOT NULL,
                    space TEXT NOT NULL, sid TEXT NOT NULL, ref TEXT NOT NULL,
                    UNIQUE (owner, machine, space, sid, ref)
                )
            """)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=5)

    def list(self, owner: str, scope: DismissalScope) -> list[tuple[str, int]]:
        with closing(self._connect()) as db:
            return db.execute("""
                SELECT message_id, question_index FROM async_question_dismissals
                WHERE owner=? AND machine=? AND space=? AND sid=?
            """, (owner, scope.machine_id, scope.space, scope.session_id)).fetchall()

    def dismiss(self, owner: str, scope: DismissalScope, question: QuestionRef) -> None:
        with closing(self._connect()) as db, db:
            db.execute("""
                INSERT OR IGNORE INTO async_question_dismissals
                VALUES (?, ?, ?, ?, ?, ?)
            """, (owner, scope.machine_id, scope.space, scope.session_id,
                  question.message_id, question.index))

    def sync_reviews(self, owner: str, scope: DismissalScope, batch: TaskReviews) -> list[dict]:
        # Merge, never replace. Two browsers may have seen disjoint outcomes.
        # Canonical JSON keeps absent timestamps/callbacks equal for uniqueness.
        key = (owner, scope.machine_id, scope.space, scope.session_id)
        with closing(self._connect()) as db, db:
            if batch.reviewed:
                db.executemany("""
                    INSERT OR IGNORE INTO task_alert_reviews (owner, machine, space, sid, ref)
                    VALUES (?, ?, ?, ?, ?)
                """, ((*key, ref.model_dump_json()) for ref in batch.reviewed))
                db.execute("""
                    DELETE FROM task_alert_reviews WHERE id IN (
                        SELECT id FROM task_alert_reviews
                        WHERE owner=? AND machine=? AND space=? AND sid=?
                        ORDER BY id DESC LIMIT -1 OFFSET ?
                    )
                """, (*key, _TASK_REVIEW_LIMIT))
            return [json.loads(row[0]) for row in db.execute("""
                SELECT ref FROM task_alert_reviews
                WHERE owner=? AND machine=? AND space=? AND sid=? ORDER BY id
            """, key)]


def async_dismissals_router(
    store: AsyncDismissals,
    active_claims: Callable[[Request], Awaitable[SessionClaims | None]],
    origin_allowed: Callable[[Request], bool],
    allows_machine: Callable[[SessionClaims, str], Awaitable[bool]],
    read_json: Callable[[Request, int], Awaitable[object]],
) -> APIRouter:
    router = APIRouter(prefix="/api")

    async def owner_for(req: Request, scope: DismissalScope, header: str = _ACCOUNT_HEADER) -> str:
        if not origin_allowed(req):
            raise HTTPException(403, "origin_rejected", headers=_NO_STORE)
        claims = await active_claims(req)
        if claims is None:
            raise HTTPException(401, "unauthorized", headers=_NO_STORE)
        # A tab rendered for one account can't save using another tab's new cookie.
        try:
            expected = json.loads(unquote(req.headers.get(header, "")))
        except ValueError:
            raise HTTPException(409, "account_changed", headers=_NO_STORE) from None
        if expected != claims.subject:
            raise HTTPException(409, "account_changed", headers=_NO_STORE)
        if not await allows_machine(claims, scope.machine_id):
            raise HTTPException(403, "device_unavailable", headers=_NO_STORE)
        return json.dumps(claims.subject)

    @router.get("/async-question-dismissals")
    async def list_dismissed(req: Request, scope: Annotated[DismissalScope, Query()]) -> JSONResponse:
        owner = await owner_for(req, scope)
        dismissed = await asyncio.to_thread(store.list, owner, scope)
        return JSONResponse({"dismissed": dismissed}, headers=_NO_STORE)

    @router.put("/async-question-dismissals", status_code=204)
    async def dismiss(req: Request, scope: Annotated[DismissalScope, Query()]) -> Response:
        owner = await owner_for(req, scope)
        try:
            question = QuestionRef.model_validate(await asyncio.wait_for(read_json(req, 2048), timeout=5))
        except (ValueError, TimeoutError):
            raise HTTPException(400, "invalid_question_reference", headers=_NO_STORE) from None
        await asyncio.to_thread(store.dismiss, owner, scope, question)
        return Response(status_code=204, headers=_NO_STORE)

    @router.post("/task-alert-reviews")
    async def sync_reviews(req: Request, scope: Annotated[DismissalScope, Query()]) -> JSONResponse:
        owner = await owner_for(req, scope, _TASK_ACCOUNT_HEADER)
        try:
            batch = TaskReviews.model_validate(await asyncio.wait_for(read_json(req, 32 * 1024), timeout=5))
        except (ValueError, TimeoutError):
            raise HTTPException(400, "invalid_task_reviews", headers=_NO_STORE) from None
        reviewed = await asyncio.to_thread(store.sync_reviews, owner, scope, batch)
        return JSONResponse({"reviewed": reviewed}, headers=_NO_STORE)

    return router
