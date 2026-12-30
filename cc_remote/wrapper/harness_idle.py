"""Observe DSH subscriptions and Gemini ACP sessions without contacting either host."""
from __future__ import annotations

import asyncio

from cc_remote.session_messages import reference
from cc_remote.wrapper.idle_observation import IdleBinding, IdleObserver


def _pending(engine, sids, presentation, messages):
    if presentation is None:
        return dict.fromkeys(sids, "unverified")
    pending = messages.store.unsettled_participants() if messages else set()
    blocked = {}
    for sid in sids:
        if presentation.completion_unread(engine, sid):
            blocked[sid] = "unread"
        elif pending and reference(engine, sid) in pending:
            blocked[sid] = "message"
    return blocked


class _SubscriptionObserver(IdleObserver):
    async def pending(self, machine, bindings):
        messages = machine._session_messages if self.engine == "antigravity" else None
        return await asyncio.to_thread(
            _pending, self.engine, tuple(bindings), machine._session_presentation, messages)


def dsh_activity(router, sid, handle):
    """Local blockers shared by passive measurement and capacity eviction."""
    if hasattr(router, "owner"):
        if router.blocked(sid) or router.active[sid]:
            return "handoff"
        hosts = (router.desktop, router.web)
    else:
        hosts = (router,)
    goal = handle.state.goal
    if goal and (goal.phase in {"active", "blocked"} or goal.activation == "armed"):
        return "goal"
    activation = handle.goal_activation
    if (activation and activation["activation"] == "armed"
            and (not goal or activation["id"] != goal.id or activation["revision"] >= goal.revision)):
        return "goal"
    if handle.state.plan_pending or handle.state.plan_active:
        return "plan"
    for host in hosts:
        features = host.features
        if any(attachment.sid == sid for attachment in features.terminals.attachments.values()):
            return "terminal"
        if any(key[1] == sid and not task.done() for key, task in features.watch.tasks.items()):
            return "watch"
        if (any(row[0] == sid for row in features.inflight.values())
                or any(key in features.downloading and row[0] == sid for key, row in features.exports.items())):
            return "export"
    return None


class DshIdleObserver(_SubscriptionObserver):
    engine = "dsh"
    native_commands = frozenset({"act_dsh_goal", "act_dsh_subagent", "set_dsh_control", "download_dsh"})

    def observe_command(self, machine, cmd):
        super().observe_command(machine, cmd)
        if cmd.type == "act_dsh_subagent":
            target = machine.sessions.get(cmd.target_sid)
            if target is not None and target.engine == self.engine:
                target.idle_clock.reset()

    def binding(self, machine, sid, ctx, now):
        handle = ctx.sdk
        if handle is None:
            return "disconnected"
        router = machine._dsh
        if blocker := dsh_activity(router, sid, handle):
            return blocker
        # Capacity eviction only detaches our local subscription. Observing
        # the lifetime of an Agent requires ownership of that Agent as well.
        if hasattr(router, "owner") and sid in router.foreign:
            return "other_owner"
        runtime = router.owner(sid) if hasattr(router, "owner") else router
        # Both handoff endpoints use the desktop socket transport. Only a
        # confirmed Web claim on this exact host generation is ours.
        if runtime.handoff:
            if runtime is not router.web:
                return "desktop"
            if (not router.initialized or sid not in router.claimed or not router.web_generation
                    or router.web_generation != runtime.client.generation
                    or handle.desktop_generation != router.web_generation):
                return "other_owner"
        elif runtime.desktop_shared:
            return "desktop"
        if (not handle.connected or not handle.state.connected or handle.state.error
                or not handle.ready.is_set() or not handle.watch or handle.watch.done()):
            return "disconnected"
        if (not machine._session_idle(sid, ctx) or handle.projection.running
                or handle.pending_files or handle.pending_images):
            return "active"
        # Even with a private Web owner, this measures a subscription only.
        # Never infer that the entire host can be retired.
        return IdleBinding("subscription", handle.ready, (
            handle.native_id, handle.projection.cursor, handle.goal_epoch,
            router.web_generation if runtime.handoff else None))


def antigravity_activity(runtime, handle):
    if runtime.auth_lock.locked():
        return "authentication"
    if handle.handoff or not handle.input_ready.is_set() or handle.stream_lock.locked():
        return "handoff"
    if handle.subagent_steps or handle.has_running_subagents:
        return "subagent"
    return None


class AntigravityIdleObserver(_SubscriptionObserver):
    engine = "antigravity"
    native_commands = frozenset({"set_antigravity_option"})

    def binding(self, machine, sid, ctx, now):
        handle = ctx.sdk
        if handle is None or not handle.connected or handle.disconnect_published:
            return "disconnected"
        if handle.tools and handle.tools.closed:
            return "disconnected"
        runtime = machine._antigravity
        if blocker := antigravity_activity(runtime, handle):
            return blocker
        if handle.unrestored_controls:
            return "controls"
        if (not machine._session_idle(sid, ctx) or runtime.setup_lock.locked()
                or runtime.controls_lock.locked() or runtime.admission_paused()):
            return "active"
        if handle.tools and handle.tools.computer_server_name:
            return "computer"
        if "close" not in (handle.client.capabilities.get("sessionCapabilities") or {}):
            return "unsupported"
        kind = "browse" if handle.history_params is not None else "interactive"
        return IdleBinding(kind, handle.revision, (handle.native_id, ctx.cwd))
