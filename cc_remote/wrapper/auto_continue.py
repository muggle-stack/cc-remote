"""Resume Claude and Codex turns interrupted by their five-hour quotas."""

from __future__ import annotations

import asyncio
import json
import os
import time
import weakref
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING
from uuid import uuid4

from claude_agent_sdk.types import (
    AssistantMessage,
    ResultMessage,
    ServerToolUseBlock,
    TextBlock,
    ThinkingBlock,
    ToolUseBlock,
)
from pydantic import PrivateAttr

from cc_remote.log import logger
from cc_remote.protocol import (
    ERR_BUSY,
    ERR_INTERNAL,
    ERR_NOT_RUNNING,
    ERR_PROTOCOL,
    ERR_QUEUE_FULL,
    Error,
    Query,
    RateLimitUpdate,
)
from cc_remote.wrapper.claude_broker_history import ClaudeCliTurnCursor
from cc_remote.wrapper.claude_rate_limits import ClaudeRateLimitStoreError

if TYPE_CHECKING:
    from cc_remote.protocol import SetAutoContinue
    from cc_remote.wrapper.machine import WrapperMachine
    from cc_remote.wrapper.session_ctx import SessionContext

log = logger("cc_remote.wrapper.auto_continue")
_WINDOW = "five_hour"
_RECHECK_SECONDS = 30
_CODEX_WINDOW_MINUTES = 300
_QUOTA_ERROR_PREFIXES = (
    "you've hit your limit", "you've hit your usage limit",
    "claude usage limit", "usage limit reached", "rate limit reached",
)


@dataclass
class ClaudeQuotaTurn:
    """Quota and progress evidence from one Claude response stream."""

    background_id: str | None = None
    progress: bool = False
    rejection: RateLimitUpdate | None = None

    def note_message(self, message: object) -> None:
        if (not isinstance(message, AssistantMessage) or message.parent_tool_use_id
                or message.error or self.rejection is not None):
            return
        self.progress |= any(
            isinstance(block, (ToolUseBlock, ServerToolUseBlock))
            or (isinstance(block, ThinkingBlock) and bool(block.thinking.strip()))
            or (isinstance(block, TextBlock) and bool(block.text.strip())
                and not block.text.strip().casefold().startswith(_QUOTA_ERROR_PREFIXES))
            for block in message.content
        )

    def note_rejection(self, update: RateLimitUpdate) -> None:
        if update.reached_type == _WINDOW:
            self.rejection = update


@dataclass(frozen=True)
class Reservation:
    native_id: str
    cwd: str
    space: str
    work_id: str | None
    resets_at: int | None
    daemon_epoch: str | None = None
    retry_at: int | None = None
    claude_history: ClaudeCliTurnCursor | None = None
    codex_interrupted_turn_id: str | None = None


_CodexRolloutRevision = tuple[str, int, int, int, int, int]


def _codex_rollout_revision(path: str | None) -> _CodexRolloutRevision | None:
    if path is None:
        return None
    if path.endswith(".jsonl.zst"):
        live_path = path.removesuffix(".zst")
        if os.path.isfile(live_path):
            path = live_path
    stat = os.stat(path)
    return path, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _codex_history_version(sdk: object) -> tuple[int | None, int | None]:
    return getattr(sdk, "_generation", None), getattr(sdk, "turn_history_revision", None)


@dataclass(frozen=True)
class _CodexSubmissionCheck:
    # Editing a queued prompt deep-copies its metadata. Keep the live handle
    # (and its running tasks) outside that copy while still checking identity.
    sdk_ref: weakref.ReferenceType[object]
    history_version: tuple[int | None, int | None]
    watched_path: str | None
    rollout_revision: _CodexRolloutRevision | None


class ContinuationCancelled(RuntimeError):
    """The wrapper cancelled a continuation before its native write."""


class ContinuationQuery(Query):
    """Wrapper-owned queue entry tied to a quota-interrupted conversation."""

    _reservation: tuple[tuple[str, str, str], Reservation] | None = PrivateAttr(default=None)
    _codex_submission_check: _CodexSubmissionCheck | None = PrivateAttr(default=None)
    _cancelled: bool = PrivateAttr(default=False)
    _submitting: bool = PrivateAttr(default=False)

    @property
    def cancelled_before_submit(self) -> bool:
        return self._cancelled and not self._submitting

    def cancel(self) -> bool:
        """Cancel future writes and report whether the queue entry can be removed now."""
        self._cancelled = True
        return self.cancelled_before_submit

    def begin_submission(self) -> None:
        if self._cancelled:
            raise ContinuationCancelled()
        self._submitting = True

    def release_unsubmitted_attempt(self) -> None:
        # The engine proved this attempt never reached native input. A prior
        # cancellation still applies to all retries of the same queue entry.
        self._submitting = False


def codex_quota_window(limits: Sequence[dict]) -> tuple[dict, dict] | None:
    """Use the account-wide 300-minute window, regardless of its slot."""
    account = next((bucket for bucket in limits if bucket.get("limit_id") == "codex"), None)
    if account is None:
        # Older app-servers can omit the ID on the default rateLimits bucket.
        legacy = [bucket for bucket in limits if bucket.get("limit_id") is None]
        if len(legacy) != 1:
            return None
        account = legacy[0]
    windows = [window for window in (account.get("primary"), account.get("secondary"))
               if isinstance(window, dict) and window.get("window_duration_mins") == _CODEX_WINDOW_MINUTES]
    return (account, windows[0]) if len(windows) == 1 else None


def _codex_other_window_blocked(account: dict, short: dict) -> bool:
    return any(
        window is not short and isinstance(window, dict) and (window.get("used_percent") or 0) >= 100
        for window in (account.get("primary"), account.get("secondary"))
    )


def _codex_five_hour_rejection(limits: Sequence[dict], now: int) -> dict | None:
    pair = codex_quota_window(limits)
    if pair is None:
        return None
    account, short = pair
    if (account.get("rate_limit_reached_type") not in (None, "", "rate_limit_reached", "rateLimitReached")
            or (short.get("used_percent") or 0) < 100
            or (short.get("resets_at") is not None and short["resets_at"] <= now)
            or _codex_other_window_blocked(account, short)):
        return None
    return short


def _codex_capacity_available(limits: Sequence[dict]) -> bool:
    pair = codex_quota_window(limits)
    if pair is None:
        return False
    account, short = pair
    used = short.get("used_percent")
    return (
        not account.get("rate_limit_reached_type")
        and used is not None and used < 100
        and not _codex_other_window_blocked(account, short)
    )


def _read_enabled(path: Path) -> bool:
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        log.warning("Auto-continue preference unavailable", file=path.name)
        return False
    return isinstance(settings, dict) and settings.get("enabled") is True


def _write_enabled(path: Path, enabled: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump({"enabled": enabled}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class QuotaAutoContinue:
    """Persist the account preference. Pending messages belong to this process."""

    def __init__(self, machine: WrapperMachine, profile_dirs: dict[str, Path],
                 codex_dirs: dict[str, Path] | None = None) -> None:
        self._machine = machine
        self._paths = {
            (engine, profile_id): directory / f"{engine}-auto-continue.json"
            for engine, directories in (("claude", profile_dirs), ("codex", codex_dirs or {}))
            for profile_id, directory in directories.items()
        }
        self._enabled = {
            account for account, path in self._paths.items() if _read_enabled(path)
        }
        self._pending: dict[tuple[str, str, str], Reservation] = {}
        self._lock = asyncio.Lock()

    def enabled(self, profile_id: str, engine: str = "claude") -> bool:
        return (engine, profile_id) in self._enabled

    @staticmethod
    def supports_runtime(ctx: SessionContext) -> bool:
        return ctx.engine == "codex" or (
            ctx.engine == "claude" and not getattr(ctx.sdk, "is_claude_broker", False)
        )

    def _account(self, ctx: SessionContext) -> tuple[str, str]:
        machine = self._machine
        profile = (machine._codex_profile_for_ctx(ctx) if ctx.engine == "codex"
                   else machine._claude_profile_for_ctx(ctx))
        return ctx.engine, profile.id

    async def handle_set(self, cmd: SetAutoContinue):
        machine = self._machine
        ctx = machine._ctx_for(cmd.sid)
        if ctx is None:
            return await machine._missing_session_error(cmd, "切换自动继续")
        if not self.supports_runtime(ctx):
            message = ("Claude 终端接管会话暂不支持自动继续" if ctx.engine == "claude"
                       else "自动继续仅适用于 Claude 和 Codex 账户")
            error = Error(code=ERR_PROTOCOL, message=message,
                          request_id=cmd.cmd_id, to=cmd.client_id)
            await machine._emit(ctx, error)
            return error
        account = self._account(ctx)
        cancelled: list[tuple[SessionContext, str]] = []
        try:
            async with self._lock:
                await asyncio.to_thread(_write_enabled, self._paths[account], cmd.enabled)
                if cmd.enabled:
                    self._enabled.add(account)
                else:
                    self._enabled.discard(account)
                    self._pending = {
                        key: item for key, item in self._pending.items() if key[:2] != account
                    }
                    for session in machine.sessions.values():
                        if session.engine != account[0]:
                            continue
                        queued = self.queued_continuation(session)
                        if queued is not None and self._account(session) == account and queued.cancel():
                            cancelled.append((session, queued.msg_id))
        except OSError:
            log.exception("Auto-continue preference could not be saved", engine=ctx.engine)
            error = Error(code=ERR_INTERNAL, message="自动继续开关保存失败，请重试",
                          request_id=cmd.cmd_id, to=cmd.client_id)
            await machine._emit(ctx, error)
            return error
        for session, msg_id in cancelled:
            await machine._cancel_queued_query(session, msg_id)
        return await machine._handle_get_status(cmd)

    async def settle(self, ctx: SessionContext, result: ResultMessage, turn: ClaudeQuotaTurn) -> None:
        if not result.is_error:
            if turn.background_id is None:
                await self.discard_reservation(ctx)
            return
        rejection = turn.rejection
        if (not turn.progress or rejection is None or ctx.btw or not ctx.session_id
                or not ctx.cwd or ctx.interrupt_event.is_set()):
            return
        detail = " ".join((result.result or "", *(result.errors or ()))).casefold()
        if result.api_error_status != 429 and not (
            "hit your limit" in detail or "usage limit" in detail
        ):
            return
        machine = self._machine
        profile = machine._claude_profile_for_ctx(ctx)
        profile_id = profile.id
        key = ("claude", profile_id, ctx.key)
        async with self._lock:
            # An autonomous continuation cannot supersede an existing task.
            if (not ctx.interrupt_event.is_set() and self.enabled(profile_id)
                    and (turn.background_id is None or key not in self._pending)):
                path = machine._claude_transcript_path(profile, ctx.session_id, directory=ctx.cwd)
                self._pending[key] = Reservation(
                    ctx.session_id, str(ctx.cwd), ctx.space, ctx.work_id,
                    rejection.primary.resets_at if rejection.primary is not None else None,
                    claude_history=ClaudeCliTurnCursor.at_end(path) if path else None,
                )

    async def discard_reservation(self, ctx: SessionContext) -> None:
        """Retire a waiting or queued continuation for this session."""
        if ctx.engine not in {"claude", "codex"}:
            return
        if self._pending:
            key = (*self._account(ctx), ctx.key)
            if key in self._pending:
                async with self._lock:
                    self._pending.pop(key, None)
        await self._cancel_queued_continuation(ctx)

    @staticmethod
    def queued_continuation(ctx: SessionContext) -> ContinuationQuery | None:
        return next((query for query in ctx.queued_queries
                     if isinstance(query, ContinuationQuery)), None)

    async def _cancel_queued_continuation(self, ctx: SessionContext) -> None:
        queued = self.queued_continuation(ctx)
        if queued is not None and queued.cancel():
            await self._machine._cancel_queued_query(ctx, queued.msg_id)

    def _claude_history_allows_queue(self, key: tuple[str, str, str], item: Reservation) -> bool:
        if item.claude_history is None:
            return True
        superseded = item.claude_history.superseded()
        if superseded is True:
            del self._pending[key]
        return superseded is False

    async def observe_claude_transcript(self, ctx: SessionContext) -> None:
        if not self._pending and not ctx.queued_queries:
            return
        key = (*self._account(ctx), ctx.key)
        queued = self.queued_continuation(ctx)
        if key not in self._pending and queued is None:
            return
        async with self._lock:
            item = self._pending.get(key)
            if item is not None:
                self._claude_history_allows_queue(key, item)
            queued = self.queued_continuation(ctx)
            if queued is not None:
                self.validate_queued_continuation(ctx, queued)
        if queued is not None and queued.cancelled_before_submit:
            await self._machine._cancel_queued_query(ctx, queued.msg_id)

    async def discard_sessions(self, engine: str, sids: Sequence[str]) -> None:
        """Retire continuations when sessions are archived or deleted."""
        targets = set(sids)
        async with self._lock:
            for key in tuple(self._pending):
                if key[0] == engine and key[2] in targets:
                    del self._pending[key]
        for sid in targets:
            ctx = self._machine._ctx_for(sid)
            if ctx is not None and ctx.engine == engine:
                await self._cancel_queued_continuation(ctx)

    async def settle_codex(self, ctx: SessionContext, interrupted_turn_id: str | None) -> None:
        """Bind an authoritative native turn stop to the account's short window."""
        _, profile_id = self._account(ctx)
        if (not self.enabled(profile_id, "codex") or ctx.btw or not ctx.session_id
                or not ctx.cwd or not interrupted_turn_id or ctx.interrupt_event.is_set()):
            return
        sdk = ctx.sdk
        epoch = ctx.codex_daemon_epoch
        now = int(time.time())
        window = _codex_five_hour_rejection(sdk.cached_rate_limits(), now)
        if window is None:
            try:
                limits = await asyncio.wait_for(sdk.get_rate_limits(), timeout=5)
            except (OSError, RuntimeError):
                log.debug("Codex quota could not be confirmed at turn end", key=ctx.key)
                return
            window = _codex_five_hour_rejection(limits, now)
        if window is None:
            return
        async with self._lock:
            if (not ctx.interrupt_event.is_set() and ctx.sdk is sdk
                    and ctx.codex_daemon_epoch == epoch and self.enabled(profile_id, "codex")):
                self._pending[("codex", profile_id, ctx.key)] = Reservation(
                    ctx.session_id, str(ctx.cwd), ctx.space, ctx.work_id,
                    window.get("resets_at"), daemon_epoch=epoch,
                    codex_interrupted_turn_id=interrupted_turn_id,
                )

    async def wake_codex_after_reset(
        self, profile_id: str, daemon_epoch: str | None, limits: Sequence[dict],
    ) -> None:
        """Recheck this account's reservations after confirmed credit recovery."""
        if not _codex_capacity_available(limits):
            return
        async with self._lock:
            for key, item in self._pending.items():
                if (key[:2] == ("codex", profile_id) and item.daemon_epoch == daemon_epoch
                        and (item.resets_at is not None or item.retry_at is not None)):
                    self._pending[key] = replace(item, resets_at=None, retry_at=None)

    async def fire_due(self) -> None:
        now = int(time.time())
        for key, item in tuple(self._pending.items()):
            if (item.resets_at is not None and item.resets_at > now
                    or item.retry_at is not None and item.retry_at > now):
                continue
            try:
                if self._machine._ui_updates.guarded():
                    return
                lifecycle = self._machine._conversation_tree_mutation_lock(key[0], key[2])
                if lifecycle.locked():
                    continue
                async with lifecycle:
                    if key[0] == "codex":
                        await self._fire_codex(key, item)
                    else:
                        await self._fire_claude(key, item)
            except Exception:
                log.exception("quota auto-continue dispatch failed", key=key[2])

    async def _fire_claude(self, key: tuple[str, str, str], item: Reservation) -> None:
        _, profile_id, sid = key
        machine = self._machine
        async with self._lock:
            if self._pending.get(key) is not item or not self._claude_history_allows_queue(key, item):
                return
        rate_store = machine._claude_rate_limit_stores.get(profile_id)
        if rate_store is None:
            return
        async with machine._claude_rate_limit_lock:
            try:
                updates = await asyncio.to_thread(rate_store.snapshot)
            except ClaudeRateLimitStoreError:
                return
            account = next((update for update in updates if update.limit_id == "claude"), None)
            exhausted = account is not None and rate_store.account_windows_exhausted(account)
        primary = account.primary if account is not None else None
        if account is not None and account.reached_type:
            if account.reached_type == _WINDOW and primary is not None and primary.resets_at:
                async with self._lock:
                    if self._pending.get(key) is item:
                        self._pending[key] = replace(item, resets_at=primary.resets_at)
            return
        if exhausted:
            # Unified observations can have a full weekly companion without
            # its own rejection marker. Keep the original five-hour reservation.
            return
        # An expired native reset is sufficient. With no reset timestamp,
        # require a fresh quota observation showing available capacity.
        if item.resets_at is None and (
            primary is None or primary.used_percent is None
        ):
            return
        if self._pending.get(key) is not item:
            return
        # A native archive, or a Claude turn that hit quota after an archive,
        # may not have passed through the normal reservation cleanup.
        if await machine._native_session_archived_state("claude", sid) is True:
            await self.discard_sessions("claude", (sid,))
            return
        if self._pending.get(key) is not item:
            return
        ctx = machine._ctx_for(sid)
        if ctx is None or sid in machine._cold_session_resumes:
            if machine._ui_updates.guarded():
                return
            ctx = await machine._resume_cold_session(
                sid,
                resume_id=item.native_id, cwd=item.cwd, engine="claude",
                claude_profile_id=profile_id, space=item.space, work_id=item.work_id,
            )
        if ctx is None:
            # The pool or service may be temporarily unavailable after reset.
            await self._reschedule(key, item)
            return
        if ctx.query_lock.locked():
            return
        # Rollback and dispatch share the query lock until the queue owns the input.
        async with ctx.query_lock, self._lock:
            if self._pending.get(key) is not item or not self._claude_history_allows_queue(key, item):
                return
            if not self._same_claude_session(ctx, key, item):
                del self._pending[key]
                log.warning("Claude auto-continue session is unavailable", key=sid)
                return
            if ctx.state != "idle" or ctx.interrupt_event.is_set() or ctx.queued_queries:
                return
            if machine._ctx_for(sid) is not ctx:
                self._retry_locked(key, item)
                return
            await self._queue_locked(key, item, ctx)

    async def _fire_codex(self, key: tuple[str, str, str], item: Reservation) -> None:
        _, profile_id, sid = key
        machine = self._machine
        if self._pending.get(key) is not item:
            return
        archived = await machine._native_session_archived_state("codex", sid)
        if archived is True:
            await self.discard_sessions("codex", (sid,))
            return
        if archived is None:
            await self._reschedule(key, item)
            return
        if self._pending.get(key) is not item:
            return
        ctx = machine._ctx_for(sid)
        if ctx is None or sid in machine._cold_session_resumes:
            if machine._ui_updates.guarded():
                return
            ctx = await machine._resume_cold_session(
                sid,
                resume_id=item.native_id, cwd=item.cwd, engine="codex",
                codex_profile_id=profile_id, space=item.space, work_id=item.work_id,
            )
        if ctx is None:
            await self._reschedule(key, item)
            return
        if not self._same_codex_account(ctx, key, item):
            async with self._lock:
                if self._pending.get(key) is item:
                    self._pending.pop(key)
            return
        if ctx.state != "idle" or ctx.queued_queries:
            await self._reschedule(key, item)
            return

        sdk = ctx.sdk
        history_version = _codex_history_version(sdk)
        try:
            limits = await asyncio.wait_for(sdk.get_rate_limits(), timeout=5)
            if not _codex_capacity_available(limits):
                rejected = _codex_five_hour_rejection(limits, int(time.time()))
                await self._reschedule(key, item, rejected.get("resets_at") if rejected else None)
                return
            superseded = await asyncio.wait_for(
                sdk.quota_continuation_superseded(item.codex_interrupted_turn_id), timeout=5,
            )
        except (OSError, RuntimeError):
            await self._reschedule(key, item)
            return

        if ctx.query_lock.locked():
            return
        async with ctx.query_lock, self._lock:
            if self._pending.get(key) is not item:
                return
            if (machine._ctx_for(sid) is not ctx or ctx.sdk is not sdk
                    or not self._same_codex_account(ctx, key, item)):
                self._pending.pop(key)
                return
            if superseded is None or history_version != _codex_history_version(sdk):
                self._retry_locked(key, item)
                return
            if superseded:
                self._pending.pop(key)
                return
            if ctx.state != "idle" or ctx.interrupt_event.is_set() or ctx.queued_queries:
                return
            archived = self._codex_archive_state_now(ctx, item.native_id)
            if archived is True:
                self._pending.pop(key)
                return
            if archived is None:
                self._retry_locked(key, item)
                return
            await self._queue_locked(key, item, ctx)

    def _codex_archive_state_now(self, ctx: SessionContext, native_id: str) -> bool | None:
        # Never wait on a SQLite lock while holding the native write lock.
        machine = self._machine
        states = machine._read_codex_exact_archive_states(
            machine._codex_profile_for_ctx(ctx), (native_id,), timeout=0.0,
        )
        return states.get(native_id) if states is not None else None

    def _same_codex_account(self, ctx: SessionContext, key: tuple[str, str, str],
                            item: Reservation) -> bool:
        if (ctx.engine != "codex" or ctx.session_id != item.native_id
                or self._account(ctx) != key[:2] or ctx.codex_daemon_epoch != item.daemon_epoch):
            return False
        if item.daemon_epoch is None:
            return True
        restart = self._machine._read_codex_restart_state_for_ctx(ctx)
        return restart is None or restart.epoch == item.daemon_epoch

    def _same_claude_session(self, ctx: SessionContext, key: tuple[str, str, str],
                             item: Reservation) -> bool:
        return (
            ctx.engine == "claude"
            and self.supports_runtime(ctx)
            and ctx.session_id == item.native_id
            and self._account(ctx) == key[:2]
        )

    def validate_queued_continuation(self, ctx: SessionContext, query: ContinuationQuery) -> bool:
        """Retire superseded queries and report whether preflight can proceed."""
        if query._reservation is None or query.cancelled_before_submit:
            return True
        key, item = query._reservation
        if key[0] == "codex":
            if not self._same_codex_account(ctx, key, item):
                query.cancel()
        elif not self._same_claude_session(ctx, key, item):
            query.cancel()
        elif item.claude_history is not None and not query._submitting:
            superseded = item.claude_history.superseded()
            if superseded is True:
                query.cancel()
            return superseded is not None
        return True

    async def prepare_codex_submission(self, ctx: SessionContext, query: ContinuationQuery) -> bool:
        """Refresh the queued continuation's native archive and history state."""
        query._codex_submission_check = None
        self.validate_queued_continuation(ctx, query)
        if query._reservation is None or query.cancelled_before_submit:
            return True
        key, item = query._reservation
        archived = await self._machine._native_session_archived_state("codex", key[2])
        if archived is True:
            query.cancel()
            return True
        if archived is None:
            return False
        sdk = ctx.sdk
        history_version = _codex_history_version(sdk)
        watched_path = (self._machine._watch.get(key[2]) or {}).get("path")
        try:
            native_path = await asyncio.to_thread(self._machine._codex_rollout_for_wire, key[2])
            path = native_path or watched_path
            revision = _codex_rollout_revision(path)
            superseded = await asyncio.wait_for(
                sdk.quota_continuation_superseded(item.codex_interrupted_turn_id), timeout=5,
            )
            if (ctx.sdk is not sdk or history_version != _codex_history_version(sdk)
                    or revision != _codex_rollout_revision(path)):
                return False
        except (OSError, RuntimeError, ValueError):
            return False
        if superseded is None:
            return False
        if superseded:
            query.cancel()
        else:
            query._codex_submission_check = _CodexSubmissionCheck(
                weakref.ref(sdk), history_version, watched_path, revision,
            )
        return True

    def begin_submission(self, ctx: SessionContext, query: ContinuationQuery) -> None:
        # Native ownership can change while the launch waits for its writer.
        if not self.validate_queued_continuation(ctx, query):
            raise ContinuationCancelled()
        if (query._reservation is not None and ctx.engine == "codex"
                and not query.cancelled_before_submit):
            check = query._codex_submission_check
            if (check is None or check.sdk_ref() is not ctx.sdk
                    or check.history_version != _codex_history_version(ctx.sdk)):
                raise ContinuationCancelled()
            revision = check.rollout_revision
            path = revision[0] if revision is not None else None
            watched_path = (self._machine._watch.get(ctx.key) or {}).get("path")
            if watched_path not in (check.watched_path, path):
                raise ContinuationCancelled()
            try:
                if _codex_rollout_revision(path) != revision:
                    raise ContinuationCancelled()
            except OSError:
                raise ContinuationCancelled() from None
            _, item = query._reservation
            archived = self._codex_archive_state_now(ctx, item.native_id)
            if archived is True:
                query.cancel()
            if archived is not False:
                raise ContinuationCancelled()
        query.begin_submission()

    async def _reschedule(self, key: tuple[str, str, str], item: Reservation,
                          when: int | None = None) -> None:
        async with self._lock:
            if self._pending.get(key) is item:
                self._retry_locked(key, item, when)

    def _retry_locked(self, key: tuple[str, str, str], item: Reservation,
                      when: int | None = None) -> None:
        self._pending[key] = replace(
            item, retry_at=when if when is not None else int(time.time()) + _RECHECK_SECONDS,
        )

    async def _queue_locked(self, key: tuple[str, str, str], item: Reservation,
                            ctx: SessionContext) -> None:
        """Consume the reservation only after the queue accepts it."""
        # Admission counts the held query_lock until the queue owns the input.
        if self._machine._ui_updates.guarded():
            return
        message_id = f"auto-continue-{uuid4().hex}"
        query = ContinuationQuery(
            sid=ctx.key, prompt="继续", msg_id=message_id, delivery="queue",
            cmd_id=message_id, client_id="auto-continue",
        )
        query._reservation = (key, item)
        result = await self._machine._handle_query(query)
        if isinstance(result, Error):
            if result.code in {ERR_BUSY, ERR_QUEUE_FULL, ERR_NOT_RUNNING}:
                self._retry_locked(key, item)
                return
            log.warning("auto-continue could not be queued", key=ctx.key, code=result.code)
        del self._pending[key]
