"""Passive, context-local idle measurement. No references to native processes."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from time import monotonic

from cc_remote.protocol import EMPTY_VIEW_SID
from cc_remote.wrapper.resource_profiles import RESOURCE_PROFILES

# Web and terminal clients send heartbeats every 20 s. A new viewer of a
# different session must never cancel another client's lease.
_VIEW_SECONDS = 90
_MAX_SAMPLE_GAP = 135
_ACTIVITY_COMMANDS = frozenset({
    "query", "steer", "interrupt", "set_model", "set_effort", "set_perm",
    "set_auto_compact", "set_goal", "clear_goal", "compact_session",
    "answer_question", "open_btw", "rollback_session", "acknowledge_completion",
    "dismiss_goal", "dismiss_claude_plan", "takeover", "set_collaboration_mode",
    "set_web_search", "set_service_tier", "set_permission_profile", "start_review",
    "cancel_queued_query", "update_queued_query", "archive_session", "delete_session",
    "set_codex_context", "reorder_queued_queries", "stop_background_agent",
    "fork_session", "fork_session_worktree",
})


@dataclass(slots=True)
class IdleClock:
    """Owned by a resident context, discarded with it, never persisted."""

    viewed_until: float = 0
    since: float | None = None
    verified_at: float | None = None
    generation: int = 0
    binding: IdleBinding | None = None
    paused_at: float | None = None
    credit: float = 0

    def reset(self) -> None:
        self.since = None
        self.verified_at = None
        self.paused_at = None
        self.credit = 0
        self.generation += 1

    def pause(self, now: float) -> None:
        # Credit ends at the last completed sample, not at disconnect.
        if self.verified_at is not None and self.since is not None:
            self.paused_at = self.verified_at
            self.credit = self.verified_at - self.since
        self.since = self.verified_at = None
        self.generation += 1
        if self.paused_at is None or not 0 <= now - self.paused_at <= _MAX_SAMPLE_GAP:
            self.reset()

    def renew_view(self) -> None:
        self.reset()
        self.viewed_until = monotonic() + _VIEW_SECONDS


@dataclass(frozen=True, slots=True)
class IdleBinding:
    """Changing any component invalidates a previous observation window."""

    kind: str
    identity: object
    source: tuple


class IdleObserver:
    engine: str
    native_commands: frozenset[str] = frozenset()

    def __init__(self):
        self.unknown_view_until = 0
        self.last_sample = None
        self.reconnecting_until = 0

    def reconnect(self, machine):
        now = monotonic()
        self.last_sample = None
        self.reconnecting_until = now + _VIEW_SECONDS
        for ctx in machine.sessions.values():
            if ctx.engine == self.engine:
                ctx.idle_clock.pause(now)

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
        if not view and cmd.type not in _ACTIVITY_COMMANDS and cmd.type not in self.native_commands:
            return
        # Sampling must not change alias LRU order or the command target.
        alias = machine._session_aliases.get(sid)
        ctx = machine.sessions.get(alias["session_id"] if alias else sid or machine.focused_sid)
        if ctx is not None and ctx.engine == self.engine:
            if view:
                ctx.idle_clock.renew_view()
            else:
                ctx.idle_clock.reset()

    def _binding(self, machine, sid, ctx, now) -> IdleBinding | str:
        return self.common_blocker(machine, sid, ctx, now) or self.binding(machine, sid, ctx, now)

    def resumable(self, sid, ctx) -> bool:
        return bool(ctx.session_id and not sid.startswith("tmp-"))

    def common_blocker(self, machine, sid, ctx, now) -> str | None:
        if ctx.btw or ctx.space != "code":
            return "other_owner"
        if not self.resumable(sid, ctx) or ctx.key != sid or not ctx.cwd:
            return "not_resumable"
        if ctx.idle_clock.viewed_until > now:
            return "viewed"
        if not getattr(machine.transport, "connected", True):
            return "disconnected"
        if ctx.pending_asks or ctx.pending_model_ask_id or ctx.ask_lock.locked():
            return "question"
        if ctx.queued_queries or ctx.queued_query_starting_msg_id or ctx.queued_query_lock.locked():
            return "queued"
        if ctx.state != "idle" or ctx.transient_turn_attachment_dir:
            return "active"
        if self.unknown_view_until > now:
            return "unknown_view"
        return None

    def observed_for(self, clock: IdleClock, seconds: int | None) -> bool:
        # Only a completed sampling interval counts. A delayed worker must
        # never turn yesterday's last successful sample into a fresh decision.
        return bool(seconds and self.last_sample is not None and clock.since is not None
                    and self.last_sample >= self.reconnecting_until
                    and clock.verified_at == self.last_sample
                    and 0 <= monotonic() - self.last_sample <= _MAX_SAMPLE_GAP
                    and self.last_sample - clock.since >= seconds)

    def binding(self, machine, sid, ctx, now) -> IdleBinding | str:
        raise NotImplementedError

    async def pending(self, machine, bindings) -> dict[str, str]:
        raise NotImplementedError

    async def sample(self, machine):
        now = monotonic()
        gap = self.last_sample is None or now - self.last_sample > _MAX_SAMPLE_GAP
        self.last_sample = now
        blocked = Counter()
        probes = {}
        for sid, ctx in list(machine.sessions.items()):
            if ctx.engine != self.engine:
                continue
            clock = ctx.idle_clock
            binding = self._binding(machine, sid, ctx, now)
            if isinstance(binding, str):
                if binding == "disconnected":
                    clock.pause(now)
                else:
                    clock.reset()
                blocked[binding] += 1
                continue
            clock.verified_at = None
            if clock.paused_at is not None and binding == clock.binding and (
                    0 <= now - clock.paused_at <= _MAX_SAMPLE_GAP):
                # Reapply only if the native identity and metadata revalidate.
                clock.since = now - clock.credit
                clock.paused_at = None
                clock.credit = 0
            elif gap or binding != clock.binding or clock.paused_at is not None:
                clock.reset()
                clock.binding = binding
            probes[sid] = (ctx, clock.generation, binding)
        if probes:
            bindings = {sid: binding for sid, (_, _, binding) in probes.items()}
            try:
                pending = await self.pending(machine, bindings)
            except Exception:
                pending = dict.fromkeys(probes, "unverified")

        # The metadata read ran off-loop. Never carry idle time through a
        # command, context replacement, ownership change or interrupted sample.
        observing = Counter()
        windows = {name: Counter() for name, p in RESOURCE_PROFILES.items() if p.observe_idle_seconds}
        end = monotonic()
        for sid, (ctx, generation, binding) in probes.items():
            clock = ctx.idle_clock
            if (machine.sessions.get(sid) is not ctx or generation != clock.generation
                    or self.last_sample != now or end - now > _MAX_SAMPLE_GAP
                    or self._binding(machine, sid, ctx, end) != binding):
                reason = "changed"
            else:
                reason = pending.get(sid)
            if reason:
                clock.reset()
                blocked[reason] += 1
                continue
            if clock.since is None:
                clock.since = now
            clock.verified_at = now
            observing[binding.kind] += 1
            for name, counts in windows.items():
                if self.observed_for(clock, RESOURCE_PROFILES[name].observe_idle_seconds):
                    counts[binding.kind] += 1
        return {"observe_only": True, "blocked": dict(blocked), "observing": dict(observing),
                "candidates": {name: dict(counts) for name, counts in windows.items()}}
