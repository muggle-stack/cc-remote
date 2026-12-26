"""One huge session's build leaves a slot for everyone else."""

import asyncio

import pytest

from tests.test_multisession import _mk_machine


@pytest.mark.asyncio
async def test_twin_builds_of_one_session_do_not_hold_both_slots(monkeypatch):
    machine, _ = _mk_machine()
    release, started = asyncio.Event(), []

    async def source(sid, before, limit, cwd, detail, *, cache_only=False, **_):
        if cache_only:
            return None  # nothing saved yet, as on a first open
        started.append(sid)
        if sid == "huge":
            await release.wait()
        return sid

    async def passthrough(sid, history):
        return history

    monkeypatch.setattr(machine, "_build_history_source", source)
    monkeypatch.setattr(machine, "_annotate_timed_history", passthrough)
    twins = [asyncio.create_task(machine._build_history("huge", allow_stale=True))
             for _ in range(2)]
    await asyncio.sleep(0.05)
    assert await asyncio.wait_for(machine._build_history("small", allow_stale=True), 1) == "small"
    assert started == ["huge", "small"]
    release.set()
    assert await asyncio.gather(*twins) == ["huge", "huge"]
    await machine._command_scheduler.close()
