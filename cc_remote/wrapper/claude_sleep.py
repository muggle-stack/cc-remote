"""Claude's guarded idle transition. Only the isolated exercise initiates it.

The sampler is deliberately not a caller. A sleeping resident keeps its
SessionContext, routing key, replay ring and the SDK's launch settings.
"""
from __future__ import annotations

from dataclasses import dataclass

from cc_remote.wrapper import idle_observation
from cc_remote.wrapper.claude_idle import owns_transcript, resume_target
from cc_remote.wrapper.idle_observation import IdleBinding
from cc_remote.wrapper.sdk import SdkHandle


@dataclass(slots=True)
class ClaudeSleep:
    target: tuple
    # None fences an in-flight or unconfirmed transition. Never start a
    # second writer after a lost reply or cancellation.
    closed_generation: int | None = None


async def try_sleep(machine, sid: str) -> bool:
    """Revalidate one resident, with no global lock held over native I/O."""
    ctx = machine.sessions.get(sid)
    if (ctx is None or ctx.engine != "claude" or ctx.claude_sleep is not None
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
        if (await machine._prime_claude_ownership(sid) or not eligible()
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
        clock.reset()
        sleep = ClaudeSleep(resume_target(ctx, watch))
        ctx.claude_sleep = sleep
        try:
            if not await sdk.disconnect_if_idle(ctx.session_id):
                ctx.claude_sleep = None
                return False
        except Exception:
            # Disconnect may clear client even on failure. Keep the fence.
            return False
        if sdk.client is not None or machine.sessions.get(sid) is not ctx or ctx.sdk is not sdk:
            return False
        sleep.closed_generation = sdk.client_generation
        return True


async def wake_for_query(machine, ctx) -> bool:
    """Caller owns query_lock and has run the ordinary query ownership check.

    Never send anything here. Only the normal query path may accept a prompt.
    """
    sleep, sdk, sid = ctx.claude_sleep, ctx.sdk, ctx.key
    if sleep is None:
        return True

    def matches():
        return (machine.sessions.get(sid) is ctx and ctx.sdk is sdk
                and ctx.claude_sleep is sleep and isinstance(sdk, SdkHandle)
                and ctx.state == "idle" and ctx.engine == "claude" and not ctx.btw
                and ctx.space == "code" and owns_transcript(machine, sid, ctx)
                and not machine._ui_updates.guarded()
                and resume_target(ctx, machine._watch[sid]) == sleep.target)

    if (not ctx.query_lock.locked() or ctx.launch_lock.locked() or not matches()
            or sdk.client is not None or sdk.idle_controls_busy
            or sleep.closed_generation != sdk.client_generation):
        return False
    generation = sleep.closed_generation
    sleep.closed_generation = None
    connected = None
    try:
        if not await sdk.resume_from_idle(ctx.session_id, ctx.cwd, generation):
            connected = generation  # A different generation won the reconnect lock.
            return False
        connected = sdk.client_generation
        if (not matches() or sdk.client is None or sdk.service_recovery is not None
                or getattr(sdk.client, "description", {}).get("attached")
                or await machine._prime_claude_ownership(sid) or not matches()
                or sdk.client_generation != connected or sdk.idle_activity_pending):
            return False
        ctx.claude_sleep = None
        ctx.idle_clock.reset()
        return True
    except Exception:
        return False
    finally:
        if (ctx.claude_sleep is sleep and ctx.sdk is sdk
                and (connected is None or sdk.client_generation == connected)):
            try:
                if await sdk.abort_idle_resume(ctx.session_id) and sdk.client is None:
                    sleep.closed_generation = sdk.client_generation
            except Exception:
                pass  # Keep the fence on an uncertain shutdown.
