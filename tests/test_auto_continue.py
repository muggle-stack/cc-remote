"""Exercise Wrapper turn and queue delivery with simulated native SDK frames."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cc_remote.config import WrapperConfig
from cc_remote.protocol import Interrupt, RateLimitUpdate, SetAutoContinue
from cc_remote.wrapper import auto_continue
from cc_remote.wrapper.sdk import SdkHandle
from tests.test_claude_autocompact import _machine_with_sdk
from tests.test_claude_steering import NativeClient, assistant, result, until, user
from tests.test_codex_external import _RunTurnSdk
from tests.test_multisession import _mk_ctx, _mk_machine


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "progress", "window", "turn_off", "natural", "manual_stop", "continues"),
    [
        (False, True, "five_hour", False, False, False, False),
        (True, False, "five_hour", False, False, False, False),
        (True, True, "seven_day", False, False, False, False),
        (True, True, "five_hour", True, False, False, False),
        (True, True, "five_hour", False, True, False, False),
        (True, True, "five_hour", False, False, True, False),
        (True, True, "five_hour", False, False, False, True),
    ],
    ids=["default-off", "rejected-before-start", "weekly-limit", "switched-off", "natural", "stop", "resume"],
)
async def test_claude_turn_through_the_native_queue(
    monkeypatch, enabled, progress, window, turn_off, natural, manual_stop, continues,
):
    native = NativeClient()
    native.disconnect = AsyncMock()
    sdk = SdkHandle(WrapperConfig())
    sdk.client = native
    sdk.applied_auto_compact_mode = sdk.auto_compact_mode
    sdk.applied_effort = sdk.effort
    sdk.refresh_goal = AsyncMock(return_value=None)
    machine, _, ctx = _machine_with_sdk(sdk)
    machine._configure_claude_sdk_callbacks(ctx, sdk)
    sdk._start_message_pump()
    profile = machine._claude_profile_for_ctx(ctx)
    feature = machine._quota_auto_continue
    now = int(time.time())
    quota = {
        "type": "rate_limit_event", "uuid": "quota", "session_id": ctx.session_id,
        "rate_limit_info": {"status": "rejected", "rateLimitType": window, "resetsAt": now + 60},
    }
    stop = {**result(), "session_id": ctx.session_id, "is_error": True,
            "api_error_status": 429, "result": "You've hit your limit"}

    def prompts():
        return [entry if isinstance(entry, str) else entry[0]["message"]["content"]
                for entry in native.inputs]

    try:
        assert not feature.enabled(profile.id)
        if enabled:
            await machine._handle_set_auto_continue(SetAutoContinue(sid=ctx.key, enabled=True))
        ctx.active_msg_id = "human"
        ctx.state = "running"
        runner = ctx.turn_task = asyncio.create_task(machine._run_turn(ctx, "任务"))
        await until(lambda: prompts() == ["任务"])
        await native.queue.put(user("native-human", "任务"))
        text = "第一部分已完成" if progress else "You've hit your limit"
        # The synthetic error can precede the quota notification.
        await native.queue.put({
            **assistant("output", [{"type": "text", "text": text}]),
            "session_id": ctx.session_id,
        })
        await native.queue.put(quota)
        if manual_stop:
            await until(lambda: ctx.claude_auto_continue_rejection is not None)
            await machine._handle_interrupt(Interrupt(sid=ctx.key))
            assert native.interrupts == 1
        await native.queue.put({**result(), "session_id": ctx.session_id} if natural else stop)
        await asyncio.wait_for(runner, 5)
        assert bool(feature._pending) == (
            enabled and progress and window == "five_hour" and not natural and not manual_stop
        )

        if turn_off:
            await machine._handle_set_auto_continue(SetAutoContinue(sid=ctx.key, enabled=False))
        await feature.fire_due()
        assert prompts() == ["任务"]

        monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now + 61))
        rate_store = machine._claude_rate_limit_stores[profile.id]
        original_snapshot = rate_store.snapshot
        monkeypatch.setattr(rate_store, "snapshot", lambda: original_snapshot(now=now + 61))
        await feature.fire_due()
        await feature.fire_due()
        if continues:
            await until(lambda: len(native.inputs) == 2)
            assert prompts() == ["任务", "继续"]
            await native.queue.put({**result(), "session_id": ctx.session_id})
            await until(lambda: ctx.turn_task is None)
        else:
            assert prompts() == ["任务"]
        assert not feature._pending
    finally:
        for task in (ctx.turn_task, ctx.queued_query_drain_task):
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await sdk.detach_for_shutdown()


def test_only_the_account_switch_survives_restart(tmp_path):
    path = tmp_path / "claude-auto-continue.json"
    machine = object()
    feature = auto_continue.QuotaAutoContinue(machine, {"default": tmp_path})
    assert not feature.enabled("default")

    # Keep the setting from the previous implementation and discard any
    # previously saved reservations.
    path.write_text(json.dumps({"enabled": True, "pending": [{"sid": "old"}]}), encoding="utf-8")
    feature = auto_continue.QuotaAutoContinue(machine, {"default": tmp_path})
    assert feature.enabled("default")
    assert not feature._pending

    auto_continue._write_enabled(path, False)
    assert json.loads(path.read_text(encoding="utf-8")) == {"enabled": False}


@pytest.mark.asyncio
async def test_recovered_quota_resumes_both_sessions_once(monkeypatch):
    machine, _ = _mk_machine()
    feature = machine._quota_auto_continue
    now = int(time.time())
    for sid in ("first", "second"):
        ctx = _mk_ctx(sid, sid)
        machine.sessions[sid] = ctx
        profile = machine._claude_profile_for_ctx(ctx)
        monkeypatch.setattr(machine, "_handle_get_claude_status", AsyncMock())
        await feature.handle_set(SetAutoContinue(sid=sid, enabled=True))
        ctx.claude_turn_progress_seen = True
        feature.note_rejection(ctx, RateLimitUpdate(
            limit_id="claude", reached_type="five_hour", primary={"resets_at": now},
        ))
        await feature.settle(
            ctx, SimpleNamespace(is_error=True, api_error_status=429, result=None, errors=None),
        )

    rate_store = machine._claude_rate_limit_stores[profile.id]
    monkeypatch.setattr(rate_store, "snapshot", lambda: (
        RateLimitUpdate(limit_id="claude", primary={"used_percent": 2}),
    ))
    sent = AsyncMock()
    monkeypatch.setattr(machine, "_handle_query", sent)
    await feature.fire_due()
    await feature.fire_due()

    assert [(call.args[0].sid, call.args[0].prompt) for call in sent.await_args_list] == [
        ("first", "继续"), ("second", "继续"),
    ]


@pytest.mark.asyncio
async def test_claude_cold_resume_retries_after_transient_failure(monkeypatch):
    machine, _ = _mk_machine()
    ctx = _mk_ctx("s1", "native-1")
    machine.sessions[ctx.key] = ctx
    profile = machine._claude_profile_for_ctx(ctx)
    feature = machine._quota_auto_continue
    monkeypatch.setattr(machine, "_handle_get_claude_status", AsyncMock())
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    now = int(time.time())
    monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: now))
    ctx.claude_turn_progress_seen = True
    feature.note_rejection(ctx, RateLimitUpdate(
        limit_id="claude", reached_type="five_hour", primary={"resets_at": now},
    ))
    await feature.settle(
        ctx, SimpleNamespace(is_error=True, api_error_status=429, result=None, errors=None),
    )
    rate_store = machine._claude_rate_limit_stores[profile.id]
    monkeypatch.setattr(rate_store, "snapshot", lambda: ())
    machine.sessions.pop(ctx.key)
    spawn = AsyncMock(side_effect=[None, ctx])
    sent = AsyncMock()
    monkeypatch.setattr(machine, "_spawn", spawn)
    monkeypatch.setattr(machine, "_handle_query", sent)

    await feature.fire_due()
    await feature.fire_due()
    spawn.assert_awaited_once()
    sent.assert_not_awaited()
    assert feature._pending

    now += 31
    await feature.fire_due()
    await feature.fire_due()
    assert spawn.await_count == 2
    sent.assert_awaited_once()
    assert (sent.await_args.args[0].sid, sent.await_args.args[0].prompt) == (ctx.key, "继续")
    assert not feature._pending


@pytest.mark.asyncio
async def test_disable_while_recovery_is_checking_quota(monkeypatch):
    machine, _ = _mk_machine()
    ctx = _mk_ctx("s1", "native-1")
    machine.sessions[ctx.key] = ctx
    profile = machine._claude_profile_for_ctx(ctx)
    feature = machine._quota_auto_continue
    monkeypatch.setattr(machine, "_handle_get_claude_status", AsyncMock())
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    ctx.claude_turn_progress_seen = True
    feature.note_rejection(ctx, RateLimitUpdate(limit_id="claude", reached_type="five_hour"))
    await feature.settle(
        ctx, SimpleNamespace(is_error=True, api_error_status=429, result=None, errors=None),
    )
    sent = AsyncMock()
    monkeypatch.setattr(machine, "_handle_query", sent)

    # With neither a reset time nor fresh quota data, don't guess.
    await feature.fire_due()
    sent.assert_not_awaited()
    assert feature._pending

    rate_store = machine._claude_rate_limit_stores[profile.id]
    monkeypatch.setattr(rate_store, "snapshot", lambda: (
        RateLimitUpdate(limit_id="claude", primary={"used_percent": 2}),
    ))
    scan_started = asyncio.Event()
    original_fire = feature._fire_claude

    async def fire(*args):
        scan_started.set()
        await original_fire(*args)

    monkeypatch.setattr(feature, "_fire_claude", fire)
    async with machine._claude_rate_limit_lock:
        scan = asyncio.create_task(feature.fire_due())
        await scan_started.wait()
        await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=False))
    await asyncio.wait_for(scan, 3)

    sent.assert_not_awaited()
    assert not feature._pending


@pytest.mark.asyncio
async def test_claude_waits_for_later_human_turn_and_cancels_after_success(monkeypatch):
    machine, _ = _mk_machine()
    ctx = _mk_ctx("s1", "native-1")
    machine.sessions[ctx.key] = ctx
    feature = machine._quota_auto_continue
    monkeypatch.setattr(machine, "_handle_get_claude_status", AsyncMock())
    await feature.handle_set(SetAutoContinue(sid=ctx.key, enabled=True))
    ctx.claude_turn_progress_seen = True
    feature.note_rejection(ctx, RateLimitUpdate(
        limit_id="claude", reached_type="five_hour", primary={"resets_at": int(time.time())},
    ))
    await feature.settle(
        ctx, SimpleNamespace(is_error=True, api_error_status=429, result=None, errors=None),
    )
    sent = AsyncMock()
    monkeypatch.setattr(machine, "_handle_query", sent)
    ctx.state = "running"
    await feature.fire_due()
    assert feature._pending

    await feature.settle(ctx, SimpleNamespace(is_error=False))
    ctx.state = "idle"
    await feature.fire_due()
    sent.assert_not_awaited()
    assert not feature._pending


def codex_windows(now, *, short=100, weekly=20, limit_id="codex", reached=None):
    return [{
        "limit_id": limit_id, "rate_limit_reached_type": reached,
        "primary": {"used_percent": weekly, "window_duration_mins": 10080, "resets_at": now + 1000},
        # The native 5h window is deliberately not in the primary slot.
        "secondary": {"used_percent": short, "window_duration_mins": 300, "resets_at": now + 60},
    }]


class _QuotaCodexSdk(_RunTurnSdk):
    thread_id = "codex-session"

    def __init__(self, now, mode):
        super().__init__()
        self.mode = mode
        self.prompts = []
        self.limits = codex_windows(
            now, short=0 if mode == "weekly" else 100,
            weekly=100 if mode in {"weekly", "both-windows"} else 20,
            limit_id="model-only" if mode == "model-only" else "codex",
            reached="workspace_owner_credits_depleted" if mode == "credits" else None,
        )
        self.last_goal = None
        if mode.startswith("goal-spontaneous"):
            self.last_goal = {
                "threadId": self.thread_id, "objective": "完成任务", "status": "usageLimited",
                "engine": "codex", "tokensUsed": 100, "timeUsedSeconds": 5, "createdAt": now,
            }
        self.get_rate_limits = AsyncMock(side_effect=lambda: self.limits)

    def cached_rate_limits(self):
        return self.limits

    async def get_status(self):
        return {"thread": {"thread_id": self.thread_id}, "runtime": {}, "context": {}, "rate_limits": self.limits}

    async def set_goal(self, *, objective=None, status=None, token_budget=None):
        pytest.fail("Auto-continue must leave native Goal state alone")

    async def query(self, prompt, images=None, *, client_user_message_id=None):
        self.prompts.append(prompt)
        return f"native-{len(self.prompts)}"

    async def receive_response(self):
        turn_id = f"native-{len(self.prompts)}"
        if self.mode != "pre-exhausted":
            method, content = {
                "reasoning-only": ("item/reasoning/summaryTextDelta", {"delta": "已核对上下文"}),
                "empty-reasoning": ("item/reasoning/summaryPartAdded", {}),
                "plan-text-only": ("item/plan/delta", {"delta": "先检查项目"}),
                "plan-only": ("turn/plan/updated", {"plan": [
                    {"step": "先检查项目", "status": "inProgress"},
                ]}),
            }.get(self.mode, ("item/agentMessage/delta", {"delta": "第一部分已完成"}))
            yield {"method": method, "params": {
                "turnId": turn_id, "itemId": f"output-{turn_id}", **content,
            }}
        if self.mode == "retry-success":
            yield {"method": "error", "params": {
                "turnId": turn_id, "willRetry": True, "error": {"codexErrorInfo": "usageLimitExceeded"},
            }}
        status, error = "failed", {"codexErrorInfo": "usageLimitExceeded"}
        if (len(self.prompts) > 1 or self.prompts == ["继续"]
                or self.mode in {"natural", "retry-success", "goal-spontaneous-success"}):
            status, error = "completed", None
        elif self.mode == "interrupted":
            status, error = "interrupted", None
        elif self.mode == "unrelated":
            error = {"codexErrorInfo": "serverOverloaded"}
        elif self.mode == "error-event":
            yield {"method": "error", "params": {
                "turnId": turn_id, "error": error, "willRetry": False,
            }}
            error = {"message": "Provider quota rejected this request"}
        yield {"method": "turn/completed", "params": {"turn": {
            "id": turn_id, "status": status, "error": error,
        }}}


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "continues"), [
    ("default-off", False),
    ("natural", False),
    ("retry-success", False),
    ("pre-exhausted", False),
    ("empty-reasoning", False),
    ("reasoning-only", True),
    ("plan-text-only", True),
    ("plan-only", True),
    ("interrupted", False),
    ("unrelated", False),
    ("weekly", False),
    ("both-windows", False),
    ("model-only", False),
    ("credits", False),
    ("limit", True),
    ("error-event", True),
    ("switched-off", False),
    ("account-switch", False),
    ("still-limited", False),
    ("rollover", True),
    ("read-error", True),
    ("newer-success", False),
    ("goal-spontaneous", True),
    ("goal-spontaneous-success", False),
])
async def test_codex_uses_native_turn_and_queue(monkeypatch, mode, continues):
    machine, _ = _mk_machine()
    now = int(time.time())
    sdk = _QuotaCodexSdk(now, mode)
    ctx = _mk_ctx(sdk.thread_id, sdk.thread_id)
    ctx.engine = "codex"
    ctx.sdk = sdk
    machine.sessions[ctx.key] = ctx
    feature = machine._quota_auto_continue
    profile = machine._codex_profile_for_ctx(ctx)
    claude_profile = machine._claude_profiles.default
    monkeypatch.setattr(machine, "_prime_codex_ownership", AsyncMock(return_value=False))
    monkeypatch.setattr(machine, "_read_codex_restart_state_for_ctx", lambda _ctx: None)

    # The same default profile id must never share switches across engines.
    assert not feature.enabled(profile.id, "codex")
    assert not feature.enabled(claude_profile.id, "claude")
    if mode != "default-off":
        report = await machine._handle_set_auto_continue(SetAutoContinue(sid=ctx.key, enabled=True))
        assert report.auto_continue_enabled is (None if mode == "model-only" else True)
    assert not feature.enabled(claude_profile.id, "claude")

    ctx.state = "running"
    ctx.active_msg_id = "human"
    spontaneous = mode.startswith("goal-spontaneous")
    if spontaneous:
        ctx.codex_spontaneous_turn_id = "native-0"
        ctx.codex_spontaneous_anchor_id = "human"
        task = ctx.codex_spontaneous_task = asyncio.create_task(machine._run_codex_spontaneous_turn(
            ctx, "native-0", announce_running=False, goal_prompt="完成任务", raw_stream=sdk.receive_response(),
        ))
    else:
        task = ctx.turn_task = asyncio.create_task(machine._run_turn(ctx, "任务"))
    try:
        await asyncio.wait_for(task, 5)
        prompts = [] if spontaneous else ["任务"]
        assert sdk.prompts == prompts
        await feature.fire_due()
        assert sdk.prompts == prompts

        if mode == "switched-off":
            await machine._handle_set_auto_continue(SetAutoContinue(sid=ctx.key, enabled=False))
        if mode == "account-switch":
            ctx.codex_daemon_epoch = "new-epoch"
        if mode == "newer-success":
            assert feature._pending
            ctx.state = "running"
            ctx.active_msg_id = "human-retry"
            task = ctx.turn_task = asyncio.create_task(machine._run_turn(ctx, "手动重试"))
            await asyncio.wait_for(task, 5)
            assert not feature._pending
            prompts.append("手动重试")

        check_at = now + 61
        monkeypatch.setattr(auto_continue, "time", SimpleNamespace(time=lambda: check_at))
        sdk.limits = codex_windows(check_at, short=3)
        if mode in {"still-limited", "rollover"}:
            sdk.limits = codex_windows(check_at)
        if mode == "read-error":
            sdk.get_rate_limits.side_effect = OSError("temporarily unavailable")
        await feature.fire_due()
        if mode in {"rollover", "read-error"}:
            assert sdk.prompts == prompts
            assert feature._pending
            check_at += 61
            sdk.get_rate_limits.side_effect = lambda: sdk.limits
            sdk.limits = codex_windows(check_at, short=3)
        await feature.fire_due()
        await feature.fire_due()
        if continues:
            await until(lambda: len(sdk.prompts) == len(prompts) + 1)
            await until(lambda: ctx.turn_task is None)
            assert sdk.prompts == [*prompts, "继续"]
        else:
            assert sdk.prompts == prompts
        if spontaneous:
            assert sdk.last_goal["status"] == "usageLimited"
        assert bool(feature._pending) is (mode == "still-limited")
    finally:
        for task in (ctx.turn_task, ctx.codex_spontaneous_task, ctx.queued_query_drain_task):
            if task and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
