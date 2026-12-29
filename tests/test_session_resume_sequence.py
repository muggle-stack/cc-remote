"""A session resumed after leaving the pool continues its event sequence."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from cc_remote.protocol import (
    StateEvent,
)
from cc_remote.wrapper import machine as machine_module
from cc_remote.wrapper.ringbuffer import RingBuffer
from tests.test_multisession import _mk_ctx, _mk_machine


def _claude(machine, name="idle"):
    ctx = _mk_ctx(name, f"{name}-session")
    ctx.engine = "claude"
    ctx.sdk = SimpleNamespace(disconnect=AsyncMock())
    machine.sessions[name] = ctx
    return ctx


class _FreshClaude:
    permission_mode = "bypassPermissions"
    effort = applied_effort = model = None

    def __init__(self, *_args, **_kwargs):
        pass

    @staticmethod
    def preflight(_binary):
        return None

    async def connect(self, **_kwargs):
        return None

    async def disconnect(self):
        return None


@pytest.mark.asyncio
async def test_resumed_session_continues_its_event_sequence(monkeypatch, tmp_path):
    # A browser drops events at or below the last sequence it saw.
    machine, _ = _mk_machine()
    ctx = _claude(machine)
    machine.sessions.pop(ctx.key)
    ctx.key = ctx.session_id  # a resident session is pooled under its wire id
    machine.sessions[ctx.key] = ctx
    ctx.seq = 41
    await machine._detach_idle_session(ctx.key)
    monkeypatch.setattr(machine_module, "SdkHandle", _FreshClaude)
    monkeypatch.setattr(machine_module, "get_session_info",
                        lambda *_a, **_k: SimpleNamespace(cwd=str(tmp_path)))

    resumed = await machine._spawn(
        resume_id=ctx.session_id, cwd=str(tmp_path), preload_history=False)

    await machine._emit(resumed, StateEvent(state="running"))
    assert resumed.buffer.tail_seq == resumed.seq > 41
    await machine._command_scheduler.close()


@pytest.mark.asyncio
async def test_retired_session_is_not_preloaded_as_new_events(monkeypatch, tmp_path):
    machine, _ = _mk_machine()
    ctx = _claude(machine)
    machine.sessions.pop(ctx.key)
    ctx.key = ctx.session_id
    machine.sessions[ctx.key] = ctx
    ctx.seq = 41
    await machine._detach_idle_session(ctx.key)
    monkeypatch.setattr(machine_module, "SdkHandle", _FreshClaude)
    monkeypatch.setattr(machine_module, "get_session_info",
                        lambda *_a, **_k: SimpleNamespace(cwd=str(tmp_path)))
    preloaded = []

    async def preload(context, session_id):
        preloaded.append(session_id)

    monkeypatch.setattr(machine, "_load_history", preload)
    resumed = await machine._spawn(resume_id=ctx.session_id, cwd=str(tmp_path))
    assert preloaded == []
    assert resumed.buffer.replay_from(
        41, cc_session_id=ctx.session_id, state="idle")[1].type == "replay_end"

    other = "0b7c6f6e-52f0-4c4e-9d2a-6f1f7c3a9b11"
    await machine._spawn(resume_id=other, cwd=str(tmp_path))
    assert preloaded == [other]
    await machine._command_scheduler.close()


def test_resumed_ring_reports_only_what_the_viewer_missed():
    ring = RingBuffer(8, 4096)
    ring.resume_after(41)
    kwargs = dict(cc_session_id="s", state="idle")
    current = ring.replay_from(41, **kwargs)
    assert [frame.type for frame in current] == ["replay_start", "replay_end"]
    assert not current[0].truncated and current[-1].to_seq == 41
    assert ring.replay_from(12, **kwargs)[0].truncated
