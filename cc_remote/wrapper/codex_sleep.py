"""Explicit, isolated Code subscription exercise. No timer or command initiates sleep."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import sqlite3

from cc_remote.wrapper import idle_observation
from cc_remote.wrapper.codex_daemon import CodexServerIdentity
from cc_remote.wrapper.codex_handle import CodexHandle
from cc_remote.wrapper.codex_idle import _account_blockers, uncontested
from cc_remote.wrapper.idle_observation import IdleBinding


@dataclass(frozen=True, slots=True)
class CodexSleep:
    # Set *before* sending unsubscribe. A cancelled RPC can still have taken
    # effect. Only a new native subscription proves that input is routable.
    sdk: CodexHandle
    source: tuple
    file_id: tuple
    profile_revision: int
    server: CodexServerIdentity

    def matches(self, machine, ctx, sid):
        home, native, path, cwd = self.source
        watch = machine._watch.get(sid)
        if (machine.sessions.get(sid) is not ctx or ctx.key != sid
                or ctx.codex_sleep is not self or ctx.sdk is not self.sdk
                or ctx.engine != "codex" or ctx.space != "code" or ctx.btw or ctx.work_id
                or ctx.session_id != native or self.sdk.thread_id != native
                or ctx.cwd != cwd or self.sdk.cwd != cwd or not self.sdk.shared_daemon_affinity
                or self.sdk.codex_home not in (None, str(home))
                or self.sdk.bound_codex_home not in (None, str(home))
                or machine._codex_profile_revision != self.profile_revision
                or machine._ui_updates.guarded() or not watch
                or watch.get("path") != path or watch.get("file_id") != self.file_id
                or watch.get("native_session_id") != native
                or not watch.get("file_available") or watch.get("packed_disk")):
            return False
        profile = machine._codex_profile_for_ctx(ctx)
        return (profile.home == home and watch.get("codex_profile_id") == profile.id
                and machine._codex_wire_sid(profile, native) == sid)

    async def _account_blocker(self, sid: str) -> str | None:
        home, native, path, cwd = self.source
        blocked = await asyncio.to_thread(_account_blockers, home, {sid: (native, path, cwd)})
        return blocked.get(sid)

    async def clear_goal_error(self, machine, ctx) -> str:
        # Only diagnose a failed clear. A late observation must never authorize
        # a mutation or disclose state for a replaced session or account.
        sid = ctx.key
        try:
            if (self.matches(machine, ctx, sid) and await self._account_blocker(sid) == "goal"
                    and self.matches(machine, ctx, sid)):
                return "此会话仍有未结束的 Goal。请在原 Codex 客户端完成或清除它。"
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            pass
        return "Codex 会话未能安全唤醒，未清除 Goal"

    async def resume(self, machine, ctx):
        """Called under the generation lock, never submit or retry a turn here."""
        sid, sdk = ctx.key, self.sdk
        home, native, _, cwd = self.source

        def safe():
            return (self.matches(machine, ctx, sid) and ctx.state == "idle"
                    and not ctx.codex_owned_turn_id and not ctx.codex_spontaneous_turn_id
                    and not sdk.turn_active and not sdk.turn_attribution_pending
                    and not ctx.pending_asks and not ctx.codex_account_handoff
                    and not ctx.codex_goal_mutation and not ctx.active_msg_id)

        def owns():
            watch = machine._watch.get(sid)
            if (not safe() or not watch.get("scan_complete") or watch.get("partial")
                    or watch.get("pending_wrapper_turns")):
                return False
            server = sdk.bound_daemon_identity
            # force_reconnect drops the old proxy before it opens the new
            # one. After a failed open, exclude the old server from the scan
            # only if the account manager still confirms that exact process.
            if (server is None and watch.get("private_holders")
                    and sdk.daemon_manager.current_process_identity() == self.server):
                server = self.server
            return uncontested(machine, ctx, watch, server)

        async def verify():
            return (owns() and sdk.bound_codex_home == str(home)
                    and not await machine._prime_codex_ownership(sid) and owns()
                    and sdk.bound_codex_home == str(home))

        try:
            if (not safe() or await machine._prime_codex_ownership(sid) or not owns()
                    or await self._account_blocker(sid) or not owns()):
                return False
            # Always replace the old proxy, even if a different client kept the
            # thread loaded. thread/read and an open socket prove no subscription.
            if not await sdk.resume_idle_thread(native, cwd, verify=verify):
                return False
        except Exception:
            return False
        ctx.codex_sleep = None
        ctx.idle_clock.reset()
        return True


async def try_sleep(machine, sid: str) -> bool:
    """Drop only this Wrapper's subscription after a fresh, uninterrupted window."""
    ctx = machine.sessions.get(sid)
    if (ctx is None or ctx.engine != "codex" or ctx.codex_sleep is not None
            or not isinstance(ctx.sdk, CodexHandle)):
        return False
    watch = machine._watch.get(sid)
    if (not machine._codex_watch_source_identity(watch) or watch.get("packed_disk")
            or not watch.get("file_times")):
        return False
    sdk, clock = ctx.sdk, ctx.idle_clock
    observer, budget = machine._codex_idle, machine._resource_budget
    sample, binding, generation = observer.last_sample, clock.binding, clock.generation

    def eligible(*, guarded=False):
        if (not isinstance(binding, IdleBinding) or clock.generation != generation
                or clock.binding != binding or observer.last_sample != sample
                or machine._resource_budget is not budget or machine.sessions.get(sid) is not ctx
                or ctx.sdk is not sdk or machine._watch.get(sid) is not watch
                or machine._ui_updates.guarded() or sdk.cwd != ctx.cwd
                or sdk.codex_home not in (None, sdk.bound_codex_home)
                or sdk.context_settings.needs_apply or sdk.context_settings.lock.locked()
                or not observer.observed_for(clock, budget.observe_idle_seconds)
                or not sdk.daemon_process_generation_current):
            return False
        now = idle_observation.monotonic()
        return (not observer.common_blocker(machine, sid, ctx, now)
                and observer.binding(machine, sid, ctx, now, guarded=guarded) == binding)

    if not eligible():
        return False
    try:
        # A contended background scan may preserve old evidence for observation.
        # An actual transition requires both snapshots to have advanced.
        started = idle_observation.monotonic()
        await machine._refresh_codex_background_processes([ctx])
        if (not eligible() or ctx.codex_tasks_checked < started or ctx.codex_agents_checked < started
                or await machine._prime_codex_ownership(sid) or not eligible()):
            return False
        state, latest = await asyncio.wait_for(sdk.read_shared_thread_activity(ctx.session_id), 2)
        if (state != "idle" or (latest and latest["status"] == "inProgress") or not eligible()
                or await observer.pending(machine, {sid: binding}) or not eligible()):
            return False
        # The normal query takes these locks in the same order. No lock is
        # held over the catalog, holder scans or activity round trips above.
        async with ctx.query_lock, ctx.codex_daemon_generation_lock:
            if not eligible(guarded=True):
                return False
            sleep = CodexSleep(
                sdk, binding.source, watch["file_id"], machine._codex_profile_revision,
                sdk.bound_daemon_identity,
            )
            activity = sdk.idle_activity
            ctx.codex_sleep = sleep
            async with asyncio.timeout(2):
                detached = await sdk.unsubscribe_idle_thread(ctx.session_id)
            return (detached and clock.generation == generation and sdk.idle_activity is activity
                    and sleep.matches(machine, ctx, sid))
    except Exception:
        return False
    finally:
        if clock.generation == generation:
            clock.reset()
