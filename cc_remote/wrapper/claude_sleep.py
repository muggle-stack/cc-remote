"""Opt-in Claude Code idle transitions, retaining routing and replay state."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from cc_remote.claude_service.client import Connection
from cc_remote.wrapper import idle_observation
from cc_remote.wrapper.claude_idle import is_prewarm, owns_idle_target, owns_transcript, resume_target
from cc_remote.wrapper.idle_observation import IdleBinding
from cc_remote.wrapper.sdk import SdkHandle


@dataclass(slots=True)
class ClaudeSleep:
    target: tuple
    # None fences an in-flight or unconfirmed transition. Never start a
    # second writer after a lost reply or cancellation.
    closed_generation: int | None = None
    # An exact subprocess handle survives SDK teardown. For an independent
    # worker retain the service and worker/open IDs, never its payload.
    process: object | None = None
    worker: tuple[str, str, str | None, str | None] | None = None
    generation: int | None = None
    # Snapshot the identity at close. Receiving a frame can revoke future
    # idle eligibility, but cannot change which opening must be reconciled.
    prewarm_key: str | None = None

    def closing(self, sdk):
        client = sdk.client
        self.generation = sdk.client_generation
        self.process = getattr(getattr(client, "_transport", None), "_process", None)
        self.worker = None
        if sdk.service_metadata is not None and getattr(client, "idle_instance", None):
            self.worker = (client.connection.socket_path, client.idle_instance,
                           client.id, client.idle_open_id if not client.id else None)

    def confirmed(self, sdk):
        self.closed_generation = sdk.client_generation
        self.process = self.worker = self.generation = None
        if self.prewarm_key is not None:
            sdk.bootstrap_prewarm = True


async def reconcile(machine, ctx) -> bool:
    """Under query_lock, verify a lost close reply. Never clear a live writer."""
    sleep, sdk, sid = ctx.claude_sleep, ctx.sdk, ctx.key
    if sleep is None:
        return True
    if not isinstance(sdk, SdkHandle):
        return False
    client, generation = sdk.client, sdk.client_generation
    if sleep.closed_generation is not None:
        return (client is None and sleep.closed_generation == generation
                and resume_target(ctx, machine._watch.get(sid, {})) == sleep.target)

    def unchanged():
        return (ctx.query_lock.locked() and machine.sessions.get(sid) is ctx
                and ctx.sdk is sdk and ctx.claude_sleep is sleep and ctx.state == "idle"
                and sdk.client_generation == generation and not sdk.idle_controls_busy
                and sleep.generation == generation and not ctx.launch_lock.locked()
                and resume_target(ctx, machine._watch.get(sid, {})) == sleep.target)

    if not unchanged():
        return False
    if sleep.worker:
        socket, instance, worker, opening = sleep.worker
        if (not sdk.service_metadata or sdk.service_metadata.get("service_id") not in (None, worker)
                or (client is not None and client.id != worker)):
            return False
        conn = Connection(socket)
        try:
            async with asyncio.timeout(2):
                await conn.connect()
                exited = await conn.call("verify_idle_exit", {
                    "instance": instance, "worker": worker, "opening": opening, "native_id": ctx.session_id,
                    "prewarm_key": sleep.prewarm_key,
                    "profile_root": sdk.service_metadata.get("profile_root"),
                    "space": ctx.space, "work_id": ctx.work_id,
                })
            if exited is not True or not unchanged():
                return False
        except Exception:
            return False
        finally:
            await conn.disconnect()
        if not unchanged():
            return False
        if client is not None:
            await sdk.detach_for_shutdown()
        sdk.service_metadata.pop("service_id", None)
    elif client is not None or getattr(sleep.process, "returncode", None) is None:
        return False
    if (ctx.sdk is not sdk or ctx.claude_sleep is not sleep or sdk.client is not None
            or machine.sessions.get(sid) is not ctx):
        return False
    sleep.confirmed(sdk)
    return True


async def maintain(machine, sample):
    """Recheck ambiguous exits even after opting out. Close at most one per tick."""
    budget = machine._resource_budget
    seconds = budget.observe_idle_seconds if budget.claude_idle_reclaim else None
    sample["observe_only"] = not seconds
    if sample.get("unavailable"):
        return
    candidates = []
    recovered = 0
    for sid, ctx in list(machine.sessions.items()):
        if ctx.engine != "claude":
            continue
        if ctx.claude_sleep is not None:
            if ctx.claude_sleep.closed_generation is None and not ctx.query_lock.locked():
                async with ctx.query_lock:
                    recovered += int(await reconcile(machine, ctx))
        elif machine._claude_idle.observed_for(ctx.idle_clock, seconds):
            candidates.append((ctx.idle_clock.since, sid))
    closed = 0
    for _, sid in sorted(candidates):
        if machine._resource_budget is not budget:
            break
        ctx = machine.sessions.get(sid)
        if ctx is None or not isinstance(ctx.sdk, SdkHandle):
            continue
        client = ctx.sdk.client
        # Never attempt autonomous close without a way to prove exit later.
        if ctx.sdk.service_metadata is not None:
            if not getattr(client, "idle_instance", None):
                sample["unsupported_service"] = sample.get("unsupported_service", 0) + 1
                continue
        elif getattr(getattr(client, "_transport", None), "_process", None) is None:
            continue
        closed = int(await try_sleep(machine, sid))
        break
    # Include a close that just lost its reply in this very sample.
    sleeping, uncertain = sleep_counts(machine)
    sample.update(sleeping=sleeping, unconfirmed=uncertain, recovered=recovered, closed=closed)


def sleep_counts(machine) -> tuple[int, int]:
    markers = [ctx.claude_sleep for ctx in machine.sessions.values() if ctx.claude_sleep is not None]
    uncertain = sum(marker.closed_generation is None for marker in markers)
    return len(markers) - uncertain, uncertain


async def try_sleep(machine, sid: str) -> bool:
    """Revalidate one resident, with no global lock held over native I/O."""
    ctx = machine.sessions.get(sid)
    if (ctx is None or ctx.engine != "claude" or ctx.space != "code" or ctx.claude_sleep is not None
            or not isinstance(ctx.sdk, SdkHandle)):
        return False
    observer = machine._claude_idle
    budget = machine._resource_budget
    clock, sdk = ctx.idle_clock, ctx.sdk
    binding, generation = clock.binding, clock.generation
    sampled = observer.last_sample
    watch = machine._watch.get(sid)

    def eligible(*, guarded=False):
        if (not isinstance(binding, IdleBinding) or machine.sessions.get(sid) is not ctx
                or ctx.sdk is not sdk or ctx.engine != "claude" or ctx.claude_sleep is not None
                or machine._watch.get(sid) is not watch or machine._resource_budget is not budget
                or machine._ui_updates.guarded() or clock.generation != generation
                or observer.last_sample != sampled or clock.binding != binding
                or not observer.observed_for(clock, budget.observe_idle_seconds)):
            return False
        now = idle_observation.monotonic()
        return (not observer.common_blocker(machine, sid, ctx, now)
                and observer.binding(machine, sid, ctx, now, guarded=guarded) == binding)

    if not eligible():
        return False
    try:
        # No query lock during process inspection, SQLite reads or worker
        # inventory. An intervening query/view invalidates the generation.
        if ((not is_prewarm(ctx) and await machine._prime_claude_ownership(sid)) or not eligible()
                or await observer.pending(machine, {sid: binding})):
            clock.reset()
            return False
    except Exception:
        clock.reset()
        return False
    if not eligible():
        return False
    async with ctx.query_lock, sdk.idle_disconnect_barrier() as quiet:
        if not quiet or not eligible(guarded=True):
            return False
        return await _close_worker(machine, sid, ctx, watch)


async def close_for_eviction(machine, sid, ctx) -> bool:
    """A service can accept native work before the controller sees its next batch."""
    sdk = ctx.sdk
    client = sdk.client
    # The first prompt may predate the transcript. Retry discovery outside the
    # locks, then verify the exact resident again before installing a fence.
    try:
        if not is_prewarm(ctx) and sid not in machine._watch:
            await machine._watch_session(sid)
        watch = machine._watch.get(sid)
        if not getattr(client, "idle_instance", None):
            return False
        if is_prewarm(ctx):
            if watch is not None or client.description.get("prewarm_idle_close") is not True:
                return False
        elif not watch or (not watch.get("scan_complete") and await machine._prime_claude_ownership(sid)):
            return False
    except OSError:
        return False
    async with ctx.query_lock, sdk.idle_disconnect_barrier() as quiet:
        if (not quiet or machine.sessions.get(sid) is not ctx or ctx.sdk is not sdk
                or sdk.client is not client or ctx.claude_sleep is not None
                or not machine._session_idle(sid, ctx, query_owned=True)):
            return False
        if not await _close_worker(machine, sid, ctx, watch):
            return False
        # Deferred input can arrive while the RPC is in flight. Leave the
        # confirmed sleeper resident so its own queue can wake it normally.
        return machine._session_idle(sid, ctx, query_owned=True)


def _resumable_space(ctx) -> bool:
    # Capacity eviction can leave a Work session resident if input arrived
    # during close. Only its original managed Work configuration may resume it.
    sdk = ctx.sdk
    if ctx.space == "code":
        return not sdk.work_mode and ctx.work_id is None
    metadata = sdk.service_metadata
    return bool(ctx.space == "work" and ctx.work_id and sdk.work_mode and metadata
                and metadata.get("space") == "work" and metadata.get("work_id") == ctx.work_id)


async def _close_worker(machine, sid, ctx, watch) -> bool:
    """Under query and SDK barriers, retain the exit fence through a lost reply."""
    sdk, clock = ctx.sdk, ctx.idle_clock
    if (machine._watch.get(sid) is not watch or not owns_idle_target(machine, sid, ctx)
            or not _resumable_space(ctx)):
        return False
    clock.reset()
    sleep = ClaudeSleep(resume_target(ctx, watch or {}), prewarm_key=sid if is_prewarm(ctx) else None)
    ctx.claude_sleep = sleep
    sleep.closing(sdk)
    try:
        if not await sdk.disconnect_if_idle(ctx.session_id):
            ctx.claude_sleep = None
            return False
    except Exception:
        # Disconnect may clear client even on failure. Keep the fence.
        return False
    finally:
        if sdk.client is None:
            sleep.generation = sdk.client_generation
    if sdk.client is not None or machine.sessions.get(sid) is not ctx or ctx.sdk is not sdk:
        return False
    sleep.confirmed(sdk)
    return True


async def wake_for_query(machine, ctx, *, takeover_watch=None, prewarm_auto_compact=None) -> bool:
    """Resume a verified sleeper under query_lock, without sending a prompt.

    A takeover holds launch_lock and the watch lock after the terminal exits.
    Its old read-only watch stays published until the replacement is ready.
    """
    sleep, sdk, sid = ctx.claude_sleep, ctx.sdk, ctx.key
    if sleep is None:
        return True
    takeover = takeover_watch is not None
    prewarm = sleep.prewarm_key is not None
    if prewarm_auto_compact is not None and not prewarm:
        return False

    def owns_target(*, reloading=False):
        watch = machine._watch.get(sid)
        if takeover:
            if (watch is not takeover_watch or watch.get("engine") != "claude"
                    or watch.get("native_session_id") != ctx.session_id or watch.get("cwd") != ctx.cwd
                    or not watch.get("scan_complete") or not watch.get("file_available")
                    or watch.get("broker_active") or (not reloading and ctx.needs_reload)):
                return False
        elif prewarm:
            if (sid != sleep.prewarm_key or ctx.session_id is not None or watch is not None
                    or ctx.needs_reload or ctx.write_state != "writable"):
                return False
        elif not owns_transcript(machine, sid, ctx, reloading=reloading):
            return False
        return (machine.sessions.get(sid) is ctx and ctx.sdk is sdk
                and ctx.claude_sleep is sleep and isinstance(sdk, SdkHandle)
                and ctx.state == "idle" and ctx.engine == "claude" and not ctx.btw
                and _resumable_space(ctx) and (not takeover or ctx.space == "code")
                and resume_target(ctx, watch or {}) == sleep.target)

    def matches(*, reloading=False):
        return owns_target(reloading=reloading) and not machine._ui_updates.guarded()

    def publish():
        ctx.claude_sleep = None
        ctx.idle_clock.reset()
        if prewarm:
            sdk.start_service_events()

    def retain_prewarm():
        # A guard can arrive after connect. If the service vetoes closing
        # our new worker (e.g. an unread startup event), keep its controller
        # so the event can drain. The triggering command is still rejected.
        client = sdk.client
        if (connected != sdk.client_generation or not owns_target() or not client.id
                or client.description.get("attached") is not False or sdk.service_recovery is not None
                or client.id != sdk.service_metadata.get("service_id")
                or client.metadata.get("key") != sleep.prewarm_key):
            return False
        publish()
        return True

    async def competing_writer():
        if prewarm:
            return False  # No existing transcript or native id to contend for.
        if not takeover:
            return await machine._prime_claude_ownership(sid)
        # _prime_claude_ownership would reacquire the watch lock. Probe the
        # full catalog directly so an intervening CLI cannot inherit the grant.
        scan = await machine._probe_claude_holders(*machine._claude_watch_inputs())
        return not machine._owner_scan_complete_for_sid(scan, sid) or bool(scan.holders.get(sid))

    if takeover:
        if not ctx.launch_lock.locked() or not machine._codex_watch_lock.locked():
            return False
    elif ctx.launch_lock.locked():
        return False
    if (not ctx.query_lock.locked() or not matches(reloading=True)
            or sdk.client is not None or sdk.idle_controls_busy
            or sleep.closed_generation != sdk.client_generation):
        return False
    generation = sleep.closed_generation
    sleep.closed_generation = None
    connected = generation
    reload_native = ctx.needs_reload
    previous = (sdk.applied_auto_compact_mode, sdk.applied_auto_compact_threshold_tokens)
    try:
        # A cold resume itself reloads the transcript. Even an abandoned CLI
        # may append a partial exit checkpoint. Consume only the old flag;
        # newer writes during launch must still invalidate the attempt.
        if reload_native:
            ctx.needs_reload = False
            if not takeover:  # Takeover already staged the terminal's controls.
                await machine._stage_claude_handoff_controls(ctx)
            if not matches() or sdk.client is not None or sdk.client_generation != generation:
                return False
        connected = None
        if not await sdk.resume_from_idle(
            ctx.session_id, ctx.cwd, generation, prewarm_auto_compact=prewarm_auto_compact,
        ):
            connected = generation  # A different generation won the reconnect lock.
            return False
        connected = sdk.client_generation
        if (not matches() or sdk.client is None or sdk.service_recovery is not None
                or getattr(sdk.client, "description", {}).get("attached")
                or await competing_writer() or not matches()
                or sdk.client_generation != connected or sdk.idle_activity_pending):
            return False
        publish()
        return True
    except Exception:
        return False
    finally:
        if reload_native and ctx.claude_sleep is sleep:
            ctx.needs_reload = True
        if (ctx.claude_sleep is sleep and ctx.sdk is sdk
                and (connected is None or sdk.client_generation == connected)):
            try:
                sleep.closing(sdk)
                closed = await sdk.abort_idle_resume(
                    ctx.session_id, retain_on_veto=retain_prewarm if prewarm and connected is not None else None,
                )
                if closed and sdk.client is None:
                    sleep.confirmed(sdk)
            except Exception:
                pass  # Keep the fence on an uncertain shutdown.
            finally:
                if prewarm_auto_compact is not None and ctx.claude_sleep is sleep:
                    sdk.applied_auto_compact_mode, sdk.applied_auto_compact_threshold_tokens = previous
                if sdk.client is None and sleep.closed_generation is None:
                    sleep.generation = sdk.client_generation
