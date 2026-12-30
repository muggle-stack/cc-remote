"""Process-local Claude work which may never appear in the background task list."""
from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from claude_agent_sdk.types import TERMINAL_TASK_STATUSES


_LIMIT = 1024
_CRON_EARLY_MS = 1000
_OVERDUE_GRACE_MS = 60 * 60 * 1000
_QUIET_SECONDS = 60
_DETACHED = ("Monitor", "Bash")


def tool_result_block(block: Any) -> bool:
    if not isinstance(block, dict):
        return False
    kind = block.get("type")
    return bool(kind == "tool_result" or (
        isinstance(kind, str) and kind.endswith("_tool_result") and block.get("tool_use_id")
    ))


def single_native_result(content: Any, native: Any) -> Any:
    # The envelope has no tool id. Count all receipts, including server tools,
    # before filtering anything. Reminders and other text are not receipts.
    if isinstance(content, list) and sum(map(tool_result_block, content)) == 1:
        return native
    return None


def terminal_task_update(frame: dict) -> bool:
    patch = frame.get("patch") if frame.get("subtype") == "task_updated" else frame
    return isinstance(patch, dict) and _id(patch.get("status")) in TERMINAL_TASK_STATUSES


def _id(value):
    return value if isinstance(value, str) and 0 < len(value) <= 256 else None


def _deadline(value):
    return value if type(value) in (int, float) and 0 < value < 2**53 else None


class ClaudeProcessWork:
    """Observe raw frames once at the CLI owner. Never retain prompts or commands."""

    def __init__(self):
        self._calls: dict[str, tuple[str, str | int | None]] = {}
        self._cron: dict[str, float | None] = {}
        self._wakeup: tuple[str, float | None] | None = None
        self._scheduled = 0
        self._queued: set[str] = set()
        self._firing: set[str] = set()
        self._quiet_since: float | None = None
        self._epoch = time.time() - time.monotonic()
        self._tasks: set[str] = set()
        self._launch = 0
        self._ended_tasks: dict[str, int] = {}
        self._unknown = False

    @property
    def pending(self) -> bool:
        return bool(self._unknown or self._calls or self._cron or self._wakeup
                    or self._firing or self._tasks)

    def recheck_overdue(self, *, idle: bool) -> None:
        """A one-shot removed before dispatch may never send a started frame."""
        if not (self._cron or self._wakeup):
            return
        if (not idle or self._unknown or self._calls or self._queued or self._firing or self._tasks):
            self._quiet_since = None
            return
        # Never time out recurring, undated or ambiguously overlapping jobs.
        # Check the native owner's quiet state twice, outside the wall clock.
        if len(self._cron) + int(self._wakeup is not None) != 1:
            return
        due = self._wakeup[1] if self._wakeup else next(iter(self._cron.values()))
        # A wall clock correction or suspend must not skip the wait on an
        # already running CLI's interval timer.
        now = time.monotonic()
        if due is None or min(time.time(), self._epoch + now) * 1000 < due + _OVERDUE_GRACE_MS:
            self._quiet_since = None
            return
        if self._quiet_since is None:
            self._quiet_since = now
        elif now - self._quiet_since >= _QUIET_SECONDS:
            self._cron.clear()
            self._wakeup = None
            self._quiet_since = None

    def observe(self, frame: dict) -> None:
        if self._unknown or frame.get("isReplay") or frame.get("parent_tool_use_id"):
            return
        kind = frame.get("type")
        if kind in ("assistant", "user", "command_lifecycle", "result"):
            self._quiet_since = None
        if kind == "command_lifecycle":
            self._command(frame)
        elif kind == "system":
            self._task(frame)
        elif kind in ("assistant", "user"):
            message = frame.get("message")
            blocks = message.get("content") if isinstance(message, dict) else None
            if not isinstance(blocks, list):
                return
            native = single_native_result(blocks, frame.get("tool_use_result")) if kind == "user" else None
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                if kind == "assistant" and block.get("type") == "tool_use":
                    self._start(block)
                elif kind == "user" and block.get("type") == "tool_result":
                    self._finish(block, native)
        else:
            return
        if not (self._cron or self._wakeup):
            self._queued.clear()
        if len(self._calls) + len(self._cron) + len(self._tasks) + len(self._firing) + len(self._queued) > _LIMIT:
            self._unknown = True

    def _task(self, frame):
        subtype, task = frame.get("subtype"), _id(frame.get("task_id"))
        if not task or subtype not in ("task_started", "task_notification", "task_updated"):
            return
        self._quiet_since = None
        ended = terminal_task_update(frame)
        if ended:
            self._tasks.discard(task)
        call = _id(frame.get("tool_use_id"))
        operation = self._calls.get(call)
        if operation and operation[0] in _DETACHED and (ended or subtype == "task_started"):
            # A fast command can even finish before its tool result is echoed.
            self._calls.pop(call)
            if not ended:
                self._tasks.add(task)
        if ended and any(name in _DETACHED for name, _ in self._calls.values()):
            # Some terminals omit tool_use_id. Only launches already in flight
            # can match this receipt, even if a later task reuses the same ID.
            if len(self._ended_tasks) >= _LIMIT:
                self._ended_tasks.pop(next(iter(self._ended_tasks)))
            self._ended_tasks[task] = self._launch

    def _start(self, block):
        name, args = block.get("name"), block.get("input")
        args = args if isinstance(args, dict) else {}
        if name == "Bash" and args.get("run_in_background") is not True:
            return
        if name not in ("ScheduleWakeup", "CronCreate", "CronDelete", "CronList", "Monitor", "Bash"):
            return
        call = _id(block.get("id"))
        if not call or call in self._calls or len(self._calls) >= _LIMIT:
            self._unknown = True
            return
        if name == "ScheduleWakeup" and args.get("stop") is True:
            self._calls[call] = ("stop", self._wakeup[0] if self._wakeup else None)
        elif name == "CronList":
            self._calls[call] = (name, self._scheduled)
        elif name in _DETACHED:
            self._launch += 1
            self._calls[call] = (name, self._launch)
        else:
            self._calls[call] = (name, _id(args.get("id")) if name == "CronDelete" else None)

    def _finish(self, block, result):
        call = _id(block.get("tool_use_id"))
        operation = self._calls.pop(call, None)
        if operation is None or block.get("is_error") is True:
            return
        name, target = operation
        result = result if isinstance(result, dict) else {}
        if name == "stop":
            if result.get("stopped") is True and self._wakeup and self._wakeup[0] == target:
                self._wakeup = None
        elif name == "ScheduleWakeup":
            self._scheduled += 1
            self._wakeup = (call, _deadline(result.get("scheduledFor")))
        elif name == "CronList":
            # A later native empty inventory can settle ambiguous simultaneous
            # fires. Never clear a newer registration or an in-flight command.
            if target == self._scheduled and result.get("jobs") == []:
                self._cron.clear()
                self._wakeup = None
        elif name == "CronDelete":
            if target and result.get("id") == target:
                self._cron.pop(target, None)
        elif name == "CronCreate":
            self._scheduled += 1
            job = _id(result.get("id"))
            if job:
                self._cron[job] = (_deadline(result.get("nextFireAt"))
                                   if result.get("recurring") is False else None)
            else:
                self._unknown = True
        else:
            job = _id(result.get("taskId" if name == "Monitor" else "backgroundTaskId"))
            if not job:
                self._unknown = True
            elif self._ended_tasks.get(job, 0) < target:
                self._tasks.add(job)

    def _command(self, frame):
        # The SDK parser drops these frames. An elapsed deadline alone is not
        # delivery, and a human Result cannot retire an autonomous invocation.
        command = _id(frame.get("command_uuid"))
        if frame.get("state") == "queued" and command:
            self._queued.add(command)
            return
        if frame.get("state") in ("completed", "cancelled", "failed", "aborted", "error"):
            self._queued.discard(command)
            self._firing.discard(command)
            return
        if frame.get("state") != "started":
            return
        self._queued.discard(command)
        source = frame.get("wakeup_source")
        if source not in ("loop_wakeup", "schedule_wakeup"):
            return
        if not command:
            self._unknown = True
            return
        if command in self._firing:
            return
        self._firing.add(command)
        if source == "loop_wakeup":
            due = _deadline(frame.get("scheduled_for"))
            if due and self._wakeup and self._wakeup[1] == due:
                self._wakeup = None
        elif len(self._cron) == 1:
            # 2.1.354 supplies no job ID on Cron delivery. Only a single
            # known, due one-shot can be attributed without guessing order.
            job, due = next(iter(self._cron.items()))
            try:
                started = datetime.fromisoformat(frame.get("written_at"))
                if due and started.tzinfo and started.timestamp() * 1000 >= due - _CRON_EARLY_MS:
                    del self._cron[job]
            except (TypeError, ValueError, OverflowError, OSError):
                pass
