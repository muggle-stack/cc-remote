"""Passive Claude residency measurements. No native lifecycle operations."""
from __future__ import annotations

import asyncio
import os

from cc_remote.claude_service.client import worker_busy_for_upgrade
from cc_remote.session_messages import reference
from cc_remote.wrapper.claude_service import _list_sessions
from cc_remote.wrapper.idle_observation import IdleBinding, IdleObserver
from cc_remote.wrapper.sdk import SdkHandle


def _empty_code_slot(ctx):
    return (ctx.engine == "claude" and ctx.space == "code" and ctx.work_id is None
            and not ctx.btw and ctx.session_id is None and (ctx.key or "").startswith("tmp-")
            and isinstance(ctx.sdk, SdkHandle) and ctx.write_state == "writable"
            and not ctx.needs_reload)


def is_prewarm(ctx):
    return _empty_code_slot(ctx) and ctx.sdk.bootstrap_prewarm is True


def owns_idle_target(machine, sid, ctx):
    if ctx.session_id is None:
        return is_prewarm(ctx) and sid == ctx.key and sid not in machine._watch
    return owns_transcript(machine, sid, ctx)


def recovered_prewarm(machine, profile, cwd):
    """Reuse a pristine service attachment only for an implicit startup fallback."""
    directory = os.path.realpath(cwd)
    legacy = None
    for sid, ctx in machine.sessions.items():
        if (not _empty_code_slot(ctx) or sid != ctx.key or ctx.claude_profile_id != profile.id
                or os.path.realpath(ctx.cwd) != directory or ctx.claude_sleep is not None
                or ctx.sdk.bootstrap_prewarm is False or not ctx.sdk.service_metadata
                or ctx.sdk.service_metadata.get("profile_root") != str(profile.config_dir)
                or _local_blocker(machine, sid, ctx)):
            continue
        client = ctx.sdk.client
        state = client.description
        # A restart can arrive halfway through the first MCP handshake.
        # Focus may use this worker. Actual release still requires zero callbacks.
        if state.get("callbacks_pending") and state.get("initialization_only") is True:
            state = {**state, "callbacks_pending": False}
        if (not state.get("attached") or state.get("head") != 0 or client.last_seq != 0
                or client.id != ctx.sdk.service_metadata.get("service_id") or sid in machine._watch
                or state.get("failure") or worker_busy_for_upgrade(state)):
            continue
        if ctx.sdk.bootstrap_prewarm is True:
            return ctx
        if ctx.sdk.bootstrap_prewarm is None:
            legacy = ctx
    return legacy


def _local_blocker(machine, sid, ctx, *, guarded=False):
    sdk = ctx.sdk
    if getattr(sdk, "is_claude_broker", False):
        return "other_owner"
    if ctx.claude_write_active:
        return "active"
    if getattr(sdk, "process_work_pending", False) is True:
        return "native_work"
    if machine._claude_has_background_work(ctx) or machine._claude_autonomous_followup_pending(ctx):
        return "background"
    if getattr(sdk, "goal", None):
        return "goal"
    if (not machine._session_idle(sid, ctx, query_owned=guarded) or ctx.steer_lock.locked()
            or ctx.launch_lock.locked() or ctx.emit_lock.locked()
            or (ctx.claude_autonomous_interrupt_task and not ctx.claude_autonomous_interrupt_task.done())
            or sid in machine._claude_plan_refreshes):
        return "operation"
    if getattr(sdk, "idle_stream_pending" if guarded else "idle_observation_blocked", True):
        return "sdk_busy"
    return None


def owns_transcript(machine, sid, ctx, *, reloading=False):
    watch = machine._watch.get(sid)
    return bool(watch and watch.get("engine") == "claude" and watch.get("file_available")
                and watch.get("path") and watch.get("file_id") is not None
                and watch.get("scan_complete") and not watch.get("external") and not watch.get("holders")
                and not watch.get("takeover_pending") and not watch.get("broker_active")
                and ctx.write_state == "writable" and (reloading or not ctx.needs_reload)
                and watch.get("native_session_id") == ctx.session_id and watch.get("cwd") == ctx.cwd)


def _pending_metadata(plans, messages, presentation, keys):
    """One worker pass. Never open a transcript or run a recovery projection."""
    if plans is None or presentation is None:
        return dict.fromkeys(keys, "unverified")
    blocked = {}
    unfinished = plans.unfinished_sessions(keys)
    pending = messages.store.unsettled_participants() if messages else set()
    for sid in keys:
        if presentation.completion_unread("claude", sid):
            blocked[sid] = "unread"
        elif pending and reference("claude", sid) in pending:
            blocked[sid] = "message"
        elif sid in unfinished:
            blocked[sid] = "plan"
    return blocked


async def _service_ready(socket):
    """Read the independent service's own backlog without attaching a controller."""
    try:
        async with asyncio.timeout(3):
            workers = await _list_sessions(socket, activity_only=True)
            ready = set()
            for worker in workers:
                # An older service ignores the projection and sends its full list.
                if "idle" in worker:
                    quiet = worker["idle"] is True
                else:
                    quiet = (not worker["failure"] and "callbacks_pending" in worker
                             and "pending_steers" in worker and not worker_busy_for_upgrade(worker))
                if quiet:
                    ready.add(worker["id"])
            return ready
    except Exception:
        # An old service, lost lease or malformed inventory is not proof of idle.
        return set()


def resume_target(ctx, watch):
    """The native identity must survive both the observation and a cold start."""
    sdk = ctx.sdk
    service = sdk.service_metadata
    return (ctx.key, ctx.session_id, ctx.cwd, ctx.space, ctx.work_id, ctx.claude_profile_id, sdk.claude_config_dir,
            watch.get("path"), watch.get("file_id"),
            sdk.isolate_account_env, sdk.service_socket_override or sdk.cfg.claude_service_socket,
            None if service is None else (service.get("profile_id"), service.get("profile_root")))


class ClaudeIdleObserver(IdleObserver):
    engine = "claude"

    def resumable(self, sid, ctx):
        return super().resumable(sid, ctx) or is_prewarm(ctx)

    def binding(self, machine, sid, ctx, now, *, guarded=False):
        reason = _local_blocker(machine, sid, ctx, guarded=guarded)
        if reason:
            return reason
        if not owns_idle_target(machine, sid, ctx):
            return "ownership"
        identity = (ctx.sdk.client_generation, resume_target(ctx, machine._watch.get(sid, {})))
        metadata = ctx.sdk.service_metadata
        if metadata is None:
            return IdleBinding("direct", identity, ())
        if ctx.session_id is None and ctx.sdk.client.description.get("prewarm_idle_close") is not True:
            return "unsupported_service"
        socket = ctx.sdk.service_socket_override or machine.cfg.claude_service_socket
        worker = metadata.get("service_id")
        if not socket or not worker:
            return "unverified"
        return IdleBinding("service", identity, (socket, worker))

    async def pending(self, machine, bindings):
        pending = await asyncio.to_thread(
            _pending_metadata, machine._claude_plans, machine._session_messages,
            machine._session_presentation, tuple(bindings))
        sockets = {b.source[0] for b in bindings.values() if b.kind == "service"}
        ready = {socket: await _service_ready(socket) for socket in sockets}
        for sid, binding in bindings.items():
            if binding.kind == "service":
                socket, worker = binding.source
                if worker not in ready[socket]:
                    pending.setdefault(sid, "service_unconfirmed")
        return pending
