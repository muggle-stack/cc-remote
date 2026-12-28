"""Passive Claude residency measurements. No native lifecycle operations."""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from time import monotonic

from cc_remote.claude_service.client import worker_busy_for_upgrade
from cc_remote.protocol import EMPTY_VIEW_SID
from cc_remote.session_messages import reference
from cc_remote.wrapper.claude_service import _list_sessions
from cc_remote.wrapper.resource_profiles import RESOURCE_PROFILES

# Web and terminal clients send heartbeats every 20 s. A new viewer of a
# different session must never cancel another client's lease.
_VIEW_SECONDS = 90
_MAX_SAMPLE_GAP = 135


@dataclass(slots=True)
class IdleClock:
    """Owned by a resident context, discarded with it, never persisted."""

    viewed_until: float = 0
    since: float | None = None
    generation: int = 0
    client_generation: int | None = None

    def reset(self) -> None:
        self.since = None
        self.generation += 1

    def renew_view(self) -> None:
        self.reset()
        self.viewed_until = monotonic() + _VIEW_SECONDS


def _local_blocker(machine, sid, ctx, now):
    sdk = ctx.sdk
    if ctx.btw or ctx.space != "code" or getattr(sdk, "is_claude_broker", False):
        return "other_owner"
    if not ctx.session_id or sid.startswith("tmp-") or ctx.key != sid or not ctx.cwd:
        return "not_resumable"
    if ctx.claude_idle.viewed_until > now:
        return "viewed"
    if not getattr(machine.transport, "connected", True):
        return "disconnected"
    if ctx.pending_asks or ctx.pending_model_ask_id or ctx.ask_lock.locked():
        return "question"
    if ctx.queued_queries or ctx.queued_query_starting_msg_id or ctx.queued_query_lock.locked():
        return "queued"
    if ctx.state != "idle" or ctx.claude_write_active or ctx.transient_turn_attachment_dir:
        return "active"
    if machine._claude_has_background_work(ctx) or machine._claude_autonomous_followup_pending(ctx):
        return "background"
    if getattr(sdk, "goal", None):
        return "goal"
    if (not machine._session_idle(sid, ctx) or ctx.steer_lock.locked()
            or ctx.launch_lock.locked() or ctx.emit_lock.locked()
            or (ctx.claude_autonomous_interrupt_task and not ctx.claude_autonomous_interrupt_task.done())
            or sid in machine._claude_plan_refreshes):
        return "operation"
    if getattr(sdk, "idle_observation_blocked", True):
        return "sdk_busy"
    watch = machine._watch.get(sid)
    if (not watch or watch.get("engine") != "claude" or not watch.get("file_available")
            or not watch.get("scan_complete") or watch.get("external") or watch.get("holders")
            or watch.get("takeover_pending") or watch.get("broker_active")
            or ctx.write_state != "writable" or ctx.needs_reload
            or watch.get("native_session_id") != ctx.session_id or watch.get("cwd") != ctx.cwd):
        return "ownership"
    return None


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


class ClaudeIdleObserver:
    def __init__(self):
        self.unknown_view_until = 0
        self.last_sample = None

    def observe_command(self, machine, cmd):
        view = cmd.type in {"hello", "ping", "switch_session"}
        sid = getattr(cmd, "session_id", None) or getattr(cmd, "sid", None)
        if cmd.type in {"hello", "ping"} and sid == EMPTY_VIEW_SID:
            # This client has no view. Do not shorten any other client's lease.
            return
        if view and not sid:
            # An older client does not announce its view. In particular, its
            # list of cached cursors says nothing about which tab is on screen.
            self.unknown_view_until = monotonic() + _VIEW_SECONDS
            return
        if not view and cmd.type not in {
            "query", "steer", "interrupt", "set_model", "set_effort", "set_perm",
            "set_auto_compact", "set_goal", "clear_goal", "compact_session",
            "answer_question", "open_btw", "rollback_session", "acknowledge_completion",
            "dismiss_goal", "dismiss_claude_plan", "takeover",
        }:
            return
        # Sampling must not change alias LRU order or the command target.
        alias = machine._session_aliases.get(sid)
        ctx = machine.sessions.get(alias["session_id"] if alias else sid or machine.focused_sid)
        if ctx is not None and ctx.engine == "claude":
            if view:
                ctx.claude_idle.renew_view()
            else:
                ctx.claude_idle.reset()

    async def sample(self, machine):
        now = monotonic()
        gap = self.last_sample is None or now - self.last_sample > _MAX_SAMPLE_GAP
        self.last_sample = now
        blocked = Counter()
        probes = {}
        services = set()
        for sid, ctx in list(machine.sessions.items()):
            if ctx.engine != "claude":
                continue
            clock = ctx.claude_idle
            reason = _local_blocker(machine, sid, ctx, now)
            if not reason and self.unknown_view_until > now:
                reason = "unknown_view"
            if reason:
                clock.reset()
                blocked[reason] += 1
                continue
            if gap or clock.client_generation != ctx.sdk.client_generation:
                clock.reset()
                clock.client_generation = ctx.sdk.client_generation
            metadata = ctx.sdk.service_metadata
            socket = None
            worker = None
            if metadata is not None:
                socket = ctx.sdk.service_socket_override or machine.cfg.claude_service_socket
                worker = metadata.get("service_id")
                if not socket or not worker:
                    clock.reset()
                    blocked["unverified"] += 1
                    continue
                services.add(socket)
            probes[sid] = (ctx, clock.generation, socket, worker)
        if probes:
            try:
                pending = await asyncio.to_thread(
                    _pending_metadata, machine._claude_plans, machine._session_messages,
                    machine._session_presentation, tuple(probes))
            except Exception:
                pending = dict.fromkeys(probes, "unverified")
            ready = {socket: await _service_ready(socket) for socket in services}

        # Sample both hypothetical windows even on a performance-mode device.
        # This result is aggregate telemetry, never a close list.
        observing = Counter()
        windows = {name: Counter() for name, p in RESOURCE_PROFILES.items() if p.observe_idle_seconds}
        for sid, (ctx, generation, socket, worker) in probes.items():
            clock = ctx.claude_idle
            if (machine.sessions.get(sid) is not ctx
                    or getattr(ctx.sdk, "client_generation", None) != clock.client_generation
                    or generation != clock.generation or self.unknown_view_until > now
                    or self.last_sample != now):
                reason = "changed"
            else:
                reason = _local_blocker(machine, sid, ctx, now) or pending.get(sid)
                if not reason and socket and worker not in ready[socket]:
                    reason = "service_unconfirmed"
            if reason:
                clock.reset()
                blocked[reason] += 1
                continue
            if clock.since is None:
                clock.since = now
            kind = "service" if socket else "direct"
            observing[kind] += 1
            for name, counts in windows.items():
                if now - clock.since >= RESOURCE_PROFILES[name].observe_idle_seconds:
                    counts[kind] += 1
        return {"observe_only": True, "blocked": dict(blocked), "observing": dict(observing),
                "candidates": {name: dict(counts) for name, counts in windows.items()}}
