"""Observe the Wrapper's Codex Code subscriptions without touching the daemon."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import ExitStack, closing
from pathlib import Path
import sqlite3

from cc_remote.session_messages import reference
from cc_remote.wrapper.codex_sessions import _state_db_path
from cc_remote.wrapper.idle_observation import IdleBinding, IdleObserver
from cc_remote.wrapper.process_scan import ProcessIdentity

# Tasks and owners normally refresh every 1.5 s. Empty agent scans back off to 15 s.
_MAX_AGE = 30


def _fresh(stamp, now):
    return stamp is not None and 0 <= now - stamp <= _MAX_AGE


def record_codex_activity(
    ctx, scope: tuple[str, str], *, checked: float, now: float,
    tasks_ok: bool, agent_checks: dict[str, str | None] | None,
) -> None:
    """Publish scan evidence under the same lock as background membership."""
    same = ctx.codex_background_scope == scope
    # A gap can open and close between minute samples. Check the old stamps
    # before replacing them, including on the first successful poll after a gap.
    continuous = (same and _fresh(ctx.codex_tasks_checked, now)
                  and _fresh(ctx.codex_agents_checked, now))
    ctx.codex_tasks_checked = checked if tasks_ok else None
    # No admission (or normal backoff) provides no new evidence. Never renew
    # an old timestamp or carry it to a different account or thread.
    if agent_checks is not None:
        ctx.codex_agent_scan_error = agent_checks.get(scope[1], "agent_catalog_unavailable")
        ctx.codex_agents_checked = checked if ctx.codex_agent_scan_error is None else None
    elif not same:
        ctx.codex_agent_scan_error = None
        ctx.codex_agents_checked = None
    if (not continuous or not _fresh(ctx.codex_tasks_checked, now)
            or not _fresh(ctx.codex_agents_checked, now)):
        ctx.idle_clock.reset()


def _read_only(stack, path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("missing native metadata")
    db = stack.enter_context(closing(sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=0.15)))
    db.execute("PRAGMA trusted_schema=OFF")
    # Expected lookups use primary keys or a thread index. Never fall back
    # to an unbounded table scan on an unfamiliar schema.
    db.set_progress_handler(lambda: 1, 100_000)
    return db


def _account_blockers(home, entries):
    """Check only indexed metadata. No turn content, queue payload or goal text."""
    state = _state_db_path(home)
    if not state:
        raise ValueError("unknown Codex catalog")
    root = Path(state).parent
    for kind in ("goals", "queue"):
        if any(p.stem[len(kind) + 1:].isdigit() and p.name != f"{kind}_1.sqlite"
               for p in root.glob(f"{kind}_*.sqlite")):
            raise ValueError("unknown native metadata version")
    with ExitStack() as stack:
        threads = _read_only(stack, Path(state))
        goals = _read_only(stack, root / "goals_1.sqlite")
        queue = _read_only(stack, root / "queue_1.sqlite")
        blocked = {}
        for sid, (native, path, cwd) in entries.items():
            row = threads.execute(
                "SELECT rollout_path, cwd, archived FROM threads WHERE id = ?", (native,)).fetchone()
            if row != (path, cwd, 0):
                blocked[sid] = "not_resumable"
            elif goals.execute(
                "SELECT 1 FROM thread_goals WHERE thread_id = ? AND status IS NOT 'complete'",
                (native,),
            ).fetchone() or goals.execute(
                "SELECT 1 FROM thread_goal_continuation_deferrals WHERE thread_id = ?",
                (native,),
            ).fetchone():
                blocked[sid] = "goal"
            elif queue.execute(
                "SELECT 1 FROM queued_items WHERE thread_id = ? LIMIT 1", (native,),
            ).fetchone():
                blocked[sid] = "queued"
        return blocked


def _pending_metadata(presentation, messages, leases, bindings):
    pending = messages.store.unsettled_participants() if messages else set()
    owned = {lease.session_id for lease in leases.list()}
    blocked = {}
    accounts = defaultdict(dict)
    for sid, binding in bindings.items():
        if sid in owned:
            blocked[sid] = "turn_lease"
        elif presentation.completion_unread("codex", sid):
            blocked[sid] = "unread"
        elif pending and reference("codex", sid) in pending:
            blocked[sid] = "message"
        else:
            home, native, path, cwd = binding.source
            accounts[home][sid] = (native, path, cwd)
    for home, entries in accounts.items():
        try:
            blocked.update(_account_blockers(home, entries))
        except (OSError, sqlite3.Error, ValueError):
            # A missing or incompatible catalog affects this account only.
            blocked.update(dict.fromkeys(entries, "metadata_unavailable"))
    return blocked


def uncontested(machine, ctx, watch, server):
    # A local-only listener may look private to the process scanner. Only
    # exclude the bound server's exact PID and start time from this check.
    # Never modify the writer checks used by actual commands.
    if (isinstance(server, ProcessIdentity)
            and watch.get("private_holders") == {server}):
        watch = dict(watch, private_holders=set())
    return machine._shared_chat_uncontested(ctx, watch)


class CodexIdleObserver(IdleObserver):
    engine = "codex"

    def binding(self, machine, sid, ctx, now, *, guarded=False):
        if ctx.codex_sleep is not None:
            return "resubscribe_required"
        if ctx.work_id or not machine._codex_shared_live(ctx):
            return "other_owner"
        sdk = ctx.sdk
        if reason := sdk.idle_observation_blocker:
            return reason
        if ctx.codex_goal_mutation:
            return "goal"
        if (ctx.active_msg_id or ctx.codex_owned_turn_id or ctx.codex_recovered_turn_id
                or ctx.codex_spontaneous_turn_id or ctx.codex_spontaneous_next_id
                or (ctx.codex_spontaneous_task and not ctx.codex_spontaneous_task.done())
                or ctx.codex_turn_start_reconciling or ctx.codex_deferred_turn_start_id):
            return "active"
        if (not machine._session_idle(sid, ctx, query_owned=guarded) or ctx.codex_account_handoff
                or ctx.steer_lock.locked() or ctx.launch_lock.locked() or ctx.emit_lock.locked()
                or ctx.codex_status_lock.locked()
                or (not guarded and ctx.codex_daemon_generation_lock.locked())
                or ctx.permission_profile_lock.locked() or ctx.codex_uncertain_steer
                or ctx.codex_steer_attachment_dirs or not ctx.codex_steer_gate.is_set()):
            return "operation"
        try:
            profile = machine._codex_profile_for_ctx(ctx)
            if (machine._codex_wire_sid(profile, ctx.session_id) != sid
                    or sdk.bound_codex_home != str(profile.home)):
                return "ownership"
        except (RuntimeError, ValueError):
            return "unverified"
        watch = machine._watch.get(sid)
        server = sdk.bound_daemon_identity
        if (not watch or not watch.get("file_available") or not watch.get("path")
                or watch.get("partial") or not watch.get("scan_complete")
                or not _fresh(watch.get("idle_checked_at"), now)
                or watch.get("native_session_id") != ctx.session_id
                or watch.get("codex_profile_id") != profile.id
                or ctx.needs_reload or ctx.write_state != "writable" or ctx.terminal_attached
                or watch.get("holders") or watch.get("external") or watch.get("pending_wrapper_turns")
                or not uncontested(machine, ctx, watch, server)):
            return "ownership"
        if (ctx.codex_background_scope != (str(profile.home), ctx.session_id)
                or ctx.codex_background_processes is None):
            return "activity_unverified"
        if not _fresh(ctx.codex_tasks_checked, now):
            return "task_snapshot_unavailable"
        if ctx.codex_agent_scan_error:
            return ctx.codex_agent_scan_error
        if ctx.codex_agents_checked is None:
            return "agent_scan_unverified"
        if not _fresh(ctx.codex_agents_checked, now):
            return "agent_scan_stale"
        # Keep hidden accepted receipts until their exact delivery turn closes.
        if ctx.codex_background_processes:
            return "background"
        identity = (sdk.idle_activity, server, watch.get("file_id"), watch.get("file_times"),
                    watch.get("size"), machine._codex_profile_revision)
        return IdleBinding("shared", identity, (profile.home, ctx.session_id, watch["path"], ctx.cwd))

    async def pending(self, machine, bindings):
        return await asyncio.to_thread(
            _pending_metadata, machine._session_presentation, machine._session_messages,
            machine._codex_turn_leases, bindings)
