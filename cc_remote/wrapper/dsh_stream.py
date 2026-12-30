"""Project DSH V4 records and assistant attempts into cc-remote's timeline.

Only durable human messages create prompt rows. Stream attempts belong to the
step that opened them, including when a steer has since opened another row.
Settlement replaces provisional text by identity; replay never concatenates it.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from urllib.parse import quote, unquote

from cc_remote.protocol import (
    MAX_SAFE_WIRE_INTEGER, AssistantMsgEnd, AssistantMsgStart, ContextReport, Delta, Effort, Model,
    ProcessEvent, ToolResult, ToolUse, TurnBinding, TurnEnd, TurnPlan, TurnResult,
    UserMsg,
)
from cc_remote.wrapper.token_usage import UsageLedger, native_usage
from cc_remote.wrapper.dsh_client import DshError, wire_session_id
from cc_remote.wrapper.dsh_schedule_messages import schedule_message
from cc_remote.wrapper.dsh_card_blocks import card_answer, stream_text


def model_id(provider: str, model: str) -> str:
    return f"dsh:{quote(provider, safe='')}:{quote(model, safe='')}"


def model_parts(value: str) -> tuple[str, str]:
    parts = value.split(":")
    if len(parts) != 3 or parts[0] != "dsh" or not all(parts[1:]):
        raise DshError("invalid_model", "请选择 DSH 模型目录中的模型。")
    return unquote(parts[1]), unquote(parts[2])


def identity(value: object, prefix: str = "dsh") -> str:
    # Native IDs can include characters/lengths outside the public WireId.
    return prefix + "-" + hashlib.sha256(str(value).encode()).hexdigest()[:32]


def text_content(blocks: object, kind: str = "text") -> str:
    if not isinstance(blocks, list):
        return ""
    return "\n".join(str(b.get("text", "")) for b in blocks
                     if isinstance(b, dict) and b.get("type") == kind)


def input_tokens(usage: dict) -> int:
    return sum(max(0, v) for key in (
        "inputTokens", "cacheReadTokens", "cacheWriteTokens",
    ) if type(v := usage.get(key)) is int)


def history_events(frames: list) -> list[dict]:
    """Group a cold page by native owner, not by late delivery order.

    A pre-steer assistant item can settle after the next human admission.
    The shared materializer expects contiguous visible turns, so gather each
    proven owner first and place its terminal after all its own items.
    """
    events = [frame.model_dump(exclude_none=True) for frame in frames]
    bindings = {e["msg_id"]: e["turn_id"] for e in events if e["type"] == "turn_binding"}
    groups: dict[str, list] = {}
    current = None
    for event in events:
        kind = event["type"]
        if kind == "user_msg":
            current = bindings.get(event["msg_id"])
        elif kind == "turn_binding":
            current = event["turn_id"]
        owner = event.get("turn_id") or current
        if owner is None or kind in {"model", "effort", "perm", "context_report"}:
            continue
        groups.setdefault(owner, []).append(event)
    return [event for group in groups.values()
            for event in [*[e for e in group if e["type"] != "turn_end"],
                          *[e for e in group if e["type"] == "turn_end"]]]


@dataclass
class Attempt:
    id: str
    turn: int
    step: int
    owner: str
    revision: int
    next_index: int = 0
    started_after: int = -1
    settled: bool = False
    text: dict[int, tuple[str, str]] = field(default_factory=dict)
    pending_cards: dict[int, str | None] = field(default_factory=dict)


@dataclass
class ModelRetry:
    step: int
    number: int
    event: ProcessEvent


class DshProjection:
    def __init__(self, *, cursor: int = -1):
        self.cursor = cursor
        self.turn = 0
        self.step = 0
        self.owner: str | None = None
        self.client_id: str | None = None
        self.continuation: str | None = None
        self.open = False
        self.running = False
        self.started = 0
        self.step_owners: dict[tuple[int, int], str] = {}
        self.superseded: dict[str, None] = {}
        self.attempt: Attempt | None = None
        self.retries: dict[str, ModelRetry] = {}
        self.model: str | None = None
        self.effort: str | None = None
        self.capacity: int | None = None
        self.tokens: int | None = None
        self.context_estimated = False
        self.context_projection_seq = -1
        self.compaction_span: tuple[str, int] | None = None
        self.compaction_start: tuple[str, int] | None = None
        self.image_refs: dict[str, list[dict]] = {}
        self.fork_seqs: dict[str, int] = {}
        self.change_refs: dict[str, tuple[int, int]] = {}
        self.turn_owners: dict[int, str] = {}
        self.usage = UsageLedger()
        self.children: dict[str, dict] = {}
        self.delegated_by: str | None = None
        self.card_proposals: dict = {}
        self.tool_owners: dict[str, tuple[str, int, int]] = {}
        self.commands: dict[str, tuple[str | None, str]] = {}

    def _retry(self, data: dict, *, started: bool) -> list:
        # A retry belongs to its original model step even after a steer. One
        # provider can schedule multiple waits with the same native retryId.
        turn, step = data.get("turn"), data.get("step")
        key, number = data.get("retryId"), data.get("retry")
        if (not isinstance(key, str) or not key or type(number) is not int
                or not 1 <= number < 2**53 or type(step) is not int
                or type(turn) is not int or turn != self.turn or not self.running):
            return []
        item_id = identity((turn, step, key), "dsh-retry")
        current = self.retries.get(item_id)
        if started:
            if not current or current.number != number or current.event.status != "pending":
                return []
            current.event = current.event.model_copy(update={"phase": "update", "status": "running"})
            return [current.event]
        if current and current.number >= number:
            return []
        maximum = data.get("maxRetries")
        if data.get("mode") == "always":
            maximum = "∞"
        elif type(maximum) is not int or not number <= maximum < 2**53:
            return []
        delay = data.get("delayMs")
        wait = (f"等待 {round(delay)} ms" if type(delay) in (int, float)
                and 0 <= delay < 2**53 else None)
        failure = data.get("failure")
        code = failure.get("code") if isinstance(failure, dict) else None
        # Provider messages can contain raw response bodies and request URLs.
        reason = {"TRANSPORT": "连接异常", "EMPTY_RESPONSE": "模型返回空响应",
                  "TIMEOUT": "请求超时", "RATE_LIMIT": "请求频率受限",
                  "QUOTA": "额度不足", "AUTH": "授权失败"}.get(code if isinstance(code, str) else None)
        opening = self.autonomous(turn)
        event = ProcessEvent(
            item_id=item_id, turn_id=self.owner_for(data), kind="model",
            server="dsh", tool="model_retry", phase="update" if current else "start",
            status="pending", title="模型请求重试", progress=f"{number}/{maximum}",
            summary=wait, detail=reason or "模型请求未成功")
        self.retries[item_id] = ModelRetry(step, number, event)
        return opening + [event]

    def _settle_retries(self, *, step: int | None = None, outcome: str) -> list:
        settled = []
        for key, retry in list(self.retries.items()):
            if step is not None and retry.step != step:
                continue
            del self.retries[key]
            # An interrupted delay never started a request. A later failure
            # in another step cannot change an already recovered request.
            status = "cancelled" if retry.event.status == "pending" else outcome
            settled.append(retry.event.model_copy(update={"phase": "end", "status": status}))
        return settled

    def owner_for(self, data: dict) -> str:
        key = (data.get("turn", self.turn), data.get("step", 0))
        return self.step_owners.setdefault(key, self.owner or f"dsh-turn-{key[0]}")

    def autonomous(self, turn: int) -> list:
        if self.owner is not None:
            return []
        self.owner = f"dsh-turn-{turn}"
        self.open = True
        return [TurnBinding(msg_id=self.owner, turn_id=self.owner, autonomous=True,
                            continuation=self.continuation)]

    @staticmethod
    def message_id(turn: int, step: int, channel: str) -> str:
        # A provisional narrative can become the final answer on settlement.
        # Keep its existing wire identity across that refinement and upgrades.
        if channel in {"commentary", "final"}:
            channel = "unknown"
        return f"dsh-step-{turn}-{step}-{channel}"

    def context(self) -> ContextReport:
        available = self.tokens is not None and self.capacity is not None and self.capacity > 0
        return ContextReport(
            total_tokens=self.tokens or 0, max_tokens=self.capacity or 0,
            percentage=round(100 * self.tokens / self.capacity, 2) if available else 0,
            available=available, model=self.model,
            source="native_estimate" if self.context_estimated else "recent_turn",
        )

    def context_pressure(self, pressure: dict | None, *, seq: int | None = None) -> ContextReport:
        """Use DSH's provider-anchored projection, including compaction deltas.

        The native projection is a full value, not a patch. Missing capacity
        or usage must clear the old reading instead of reusing another route.
        Control projections and usage records travel on independent streams;
        their source sequence prevents a delayed record from undoing a refresh.
        """
        if type(seq) is int:
            if seq < self.context_projection_seq:
                return self.context()
            self.context_projection_seq = seq
        pressure = pressure if isinstance(pressure, dict) else {}
        capacity = pressure.get("contextWindow")
        projected = pressure.get("projectedTokens")
        self.context_estimated = type(projected) is int and projected >= 0
        tokens = projected if self.context_estimated else pressure.get("pressureTokens")
        self.capacity = capacity if type(capacity) is int and capacity > 0 else None
        self.tokens = tokens if type(tokens) is int and tokens >= 0 else None
        return self.context()

    def record(self, event: dict) -> list:
        seq = event.get("seq")
        if type(seq) is not int or seq < 0:
            raise DshError("invalid_stream", "DSH 记录序号无效，请重新连接。")
        if seq <= self.cursor:
            return []
        if seq != self.cursor + 1:
            raise DshError("stream_gap", "DSH 消息流存在缺口，正在重新同步。")
        self.cursor = seq
        kind, data = event.get("type"), event.get("data")
        if not isinstance(data, dict):
            raise DshError("invalid_stream", "DSH 记录格式无效。")
        stamp = event.get("time", 0)
        stamp = stamp / 1000 if isinstance(stamp, (float, int)) else 0
        out = self._record(kind, data, seq, stamp, event)
        for frame in out:
            frame.ts = stamp
        return out

    def _record(self, kind, data, seq, stamp, event):
        if kind == "turn/start":
            if self.owner is not None:
                self.turn_owners[self.turn] = self.owner
                while len(self.turn_owners) > 256:
                    del self.turn_owners[next(iter(self.turn_owners))]
            self.turn = data["turn"]
            self.started = stamp
            self.compaction_span = None
            self.compaction_start = None
            # Goal continuation can start a physical turn without a new human
            # prompt. Never attach its output to a completed previous turn.
            self.owner = None
            self.client_id = None
            self.continuation = None
            self.open = False
            self.running = True
            self.step_owners.clear()
            self.tool_owners.clear()
            self.superseded.clear()
            self.attempt = None
            self.retries.clear()
            return []
        if kind == "workspace/changes":
            turn = data.get("turn")
            if type(turn) is not int or turn < 1:
                return []
            opening = self.autonomous(turn) if turn == self.turn else []
            owner = self.owner if turn == self.turn else self.turn_owners.get(turn)
            if owner is not None:
                self.change_refs[owner] = (seq, turn)
                while len(self.change_refs) > 256:
                    del self.change_refs[next(iter(self.change_refs))]
            return opening
        if kind == "step/start":
            # The loop records step/start before admitting its human messages.
            # Bind ownership when the attempt/tool actually starts.
            self.step = data["step"]
            return []
        if kind == "user/message":
            # Compaction and plugins may append/replace user-role model context.
            # They are not another human prompt, even when sourced from one.
            if isinstance(event.get("surfaceOp"), dict):
                return []
            origin = data.get("source", {})
            source = origin.get("kind")
            if self.delegated_by and source in {"user", "agent-message"}:
                # Only the first non-context message in a proven child's full
                # history can be its initial task. Later relays stay internal.
                blocks = data.get("content", [])
                if (source == "agent-message" and origin.get("form") == "relay"
                        and origin.get("senderSessionId") == self.delegated_by
                        and len(blocks) > 1 and blocks[0].get("type") == "text"):
                    data = {**data, "content": blocks[1:]}
                    source = "user"
                self.delegated_by = None
            # A local context block is activity, never a new human turn. Only
            # project the known source name, not its sections or prompt text.
            if source in ("time-context", "runtime-context", "ptc-mode") and self.open and self.owner:
                return [ProcessEvent(
                    item_id=f"dsh-context-{seq}", turn_id=self.owner, kind="hook",
                    phase="end", status="succeeded", server="dsh", tool="context_injection",
                    title="上下文注入", summary=source)]
            if source == "session-auto-resume":
                return self.autonomous(self.turn) + [ProcessEvent(
                    item_id=f"dsh-resume-{seq}", kind="task", turn_id=self.owner, phase="end",
                    status="succeeded", title="重启后继续执行", server="dsh", tool="session_resume")]
            if source == "tool-jobs":
                # Only a consumed native notice proves that a job woke the model.
                # Keep its output in the job detail, with a compact source receipt
                # on the exact current turn (also when consumed during human work).
                return self.autonomous(self.turn) + [ProcessEvent(
                    item_id=f"dsh-return-{seq}", kind="task", turn_id=self.owner,
                    phase="end", status="unknown", title="后台任务返回",
                    summary=str(data.get("source", {}).get("summary") or "")[:2048] or None,
                    server="cc_remote", tool="task_return", background=True)]
            if source in {"agent-message", "subagent-settled"}:
                # A child result can wake the parent after its answer ended.
                # Mark that native autonomous round without reopening the old
                # answer or rendering the internal relay as a human question.
                out = []
                if self.owner is None:
                    self.continuation = "subagent"
                    out += self.autonomous(self.turn)
                elif self.owner == f"dsh-turn-{self.turn}" and self.continuation != "subagent":
                    self.continuation = "subagent"
                    out.append(TurnBinding(msg_id=self.owner, turn_id=self.owner,
                                           autonomous=True, continuation="subagent"))
                sender = data.get("source", {}).get("senderSessionId")
                # A message sent by an agent is not proof it has finished.
                if source == "subagent-settled" and isinstance(sender, str) and sender:
                    child = self.children.get(sender, {})
                    local = child.get("mode") in {"one-shot", "continuable"}
                    out.append(ProcessEvent(item_id=f"dsh-return-{seq}", kind="agent",
                        turn_id=self.owner, phase="end", status="unknown",
                        title=str(child.get("label") or "DSH 子代理")[:1024], server="cc_remote", tool="agent_return",
                        input={"agent_run_id": wire_session_id(sender) if local else None}, background=True))
                return out
            scheduled = schedule_message(data) if source == "schedule" else None
            if source != "user" and scheduled is None:
                return []
            out = []
            if self.open:
                # Steer admission is not the old step's terminal. Its active
                # model attempt can still stream and commit after this record.
                self.superseded[self.owner] = None
            self.owner = f"dsh-seq-{seq}"
            self.continuation = None
            native_id = data.get("id", seq)
            self.client_id = data.get("source", {}).get("rpcId") or identity(native_id, "dsh-user")
            self.open = True
            blocks = data.get("content", [])
            refs = []
            files = []
            for block in blocks:
                if not isinstance(block, dict):
                    continue
                attachment = block.get("attachment") or {}
                if block.get("type") == "image" and attachment.get("attachmentId"):
                    refs.append({"image_id": identity(attachment["attachmentId"], "dsh-image"),
                                 "media_type": attachment.get("mediaType", "image/png"),
                                 "width": attachment.get("width", 0), "height": attachment.get("height", 0),
                                 "byte_size": attachment.get("bytes", 0),
                                 "attachment": dict(attachment)})
                if block.get("type") == "file" and attachment.get("name"):
                    files.append({"filename": attachment["name"]})
            if refs:
                self.image_refs[self.client_id] = refs
            out.extend([UserMsg(msg_id=self.client_id, client_msg_id=self.client_id,
                                prompt=scheduled[0] if scheduled else text_content(blocks),
                                timed_task=scheduled[1] if scheduled else None, files=files or None),
                        TurnBinding(msg_id=self.client_id, turn_id=self.owner)])
            return out
        if kind == "step/end":
            owner = self.step_owners.get((data["turn"], data["step"]))
            if owner in self.superseded:
                self.superseded.pop(owner)
                closing = self._settle_retries(step=data["step"], outcome="interrupted")
                return closing + [TurnEnd(turn_id=owner, result=TurnResult(
                    subtype="steered", duration_ms=0, is_error=False))]
            return []
        if kind in {"llm/retry", "llm/retry-started"}:
            return self._retry(data, started=kind == "llm/retry-started")
        if kind in {"request/header", "model/selection"}:
            if kind == "request/header":
                self.owner_for({"turn": self.turn, "step": self.step})
            config = data.get("header", {}).get("config", {}) if kind == "request/header" else data
            if config.get("provider") and config.get("model"):
                self.model = model_id(config["provider"], config["model"])
                self.effort = config.get("reasoningEffort")
                result = [Model(model=self.model)]
                if self.effort:
                    result.append(Effort(effort=self.effort))
                return result
            return []
        if kind == "request/context":
            self.owner_for({"turn": self.turn, "step": self.step})
            if seq <= self.context_projection_seq:
                return []
            capacity = data.get("contextWindow")
            self.capacity = capacity if type(capacity) is int and capacity > 0 else None
            return [self.context()]
        if kind in {"assistant/message", "assistant/attempt"}:
            opening = self.autonomous(data["turn"])
            owner = self.owner_for(data)
            usage_key = f"record-{seq}"
            if self.attempt and (self.attempt.turn, self.attempt.step) == (data["turn"], data["step"]):
                self.usage.settle(owner, self.attempt.id, usage_key)
            usage = native_usage(data.get("usage"), "dsh")
            # Failed attempts can report usage only in their recorded stream.
            if usage is None:
                stream = data.get("stream")
                for packed in stream if isinstance(stream, list) else []:
                    chunk = packed.get("chunk") if isinstance(packed, dict) else None
                    if isinstance(chunk, dict) and chunk.get("type") == "usage":
                        usage = native_usage(chunk.get("usage"), "dsh") or usage
            opening += self.usage.update(owner, usage_key, usage)
            if kind == "assistant/attempt":
                # Roll back provisional text. Only llm/retry proves a retry,
                # and only the terminal record proves the turn failed.
                result = self._replace_text(data, owner, [], settled=False)
            else:
                opening += self._settle_retries(step=data["step"], outcome="succeeded")
                content = data.get("message", {}).get("content", [])
                result = self._replace_text(data, owner, card_answer(data, self.card_proposals) or content)
                if isinstance(data.get("usage"), dict) and seq > self.context_projection_seq:
                    self.tokens = input_tokens(data["usage"])
                    self.context_estimated = False
                    result.append(self.context())
            if self.attempt and (self.attempt.turn, self.attempt.step) == (data["turn"], data["step"]):
                self.attempt.settled = True
            return opening + result
        if kind == "tool/call":
            opening = self.autonomous(data["turn"])
            owner = self.owner_for(data)
            self.tool_owners[data["callId"]] = (owner, data["turn"], data["step"])
            while len(self.tool_owners) > 1024:
                del self.tool_owners[next(iter(self.tool_owners))]
            raw = data.get("arguments", "{}")
            try:
                args = json.loads(raw)
            except (ValueError, TypeError):
                args = {"arguments": str(raw)}
            if not isinstance(args, dict):
                args = {"arguments": args}
            name = data.get("name", "tool")
            category = ("command" if name in {"shell", "bash", "exec"} else
                        "file" if name in {"read", "write", "edit", "apply_patch"} else
                        "agent" if "agent" in name else "mcp" if name.startswith("mcp") else "tool")
            return opening + [ToolUse(message_id=f"dsh-step-{data['turn']}-{data['step']}-tools",
                            tool_use_id=identity(data["callId"], "dsh-tool"),
                            turn_id=owner, tool=name, input=args, category=category)]
        if kind in {"tool/ptc-dispatch-start", "tool/ptc-dispatch"}:
            # Nested events carry a root call identity, not a turn/step. A
            # steering prompt may have changed the visible owner meanwhile.
            root = self.tool_owners.get(data.get("rootCallId"))
            if root is None:
                return []
            owner, turn, step = root
            args = data.get("arguments", {})
            call = identity(data["subCallId"], "dsh-tool")
            out = [ToolUse(
                message_id=f"dsh-step-{turn}-{step}-tools", tool_use_id=call,
                turn_id=owner,
                parent_id=identity(data["parentCallId"], "dsh-tool"), tool=data["name"],
                input=args if isinstance(args, dict) else {"arguments": args}, category="tool")]
            if kind == "tool/ptc-dispatch":
                failed = bool(data.get("isError"))
                out.append(ToolResult(tool_use_id=call, turn_id=owner,
                    content=text_content(data.get("content", [])), is_error=failed,
                    status="failed" if failed else "succeeded"))
            return out
        if kind == "tool/result":
            message = data.get("message", {})
            if message.get("role") != "tool" or not isinstance(message.get("toolCallId"), str):
                raise DshError("invalid_tool_result", "DSH V4 工具结果格式不兼容。")
            failed = bool(message.get("isError") or data.get("error"))
            cancelled = (data.get("error") or {}).get("code") in {"ABORTED", "ABORTED_BEFORE_DISPATCH"}
            self.tool_owners.pop(message["toolCallId"], None)
            return [ToolResult(
                tool_use_id=identity(message["toolCallId"], "dsh-tool"), turn_id=self.owner_for(data),
                content=text_content(message.get("content", [])), is_error=failed,
                status="cancelled" if cancelled else "failed" if failed else "succeeded")]
        if kind == "subagent/catalog":
            child = data.get("childId")
            if not isinstance(child, str) or not child:
                return []
            self.children[child] = data
            while len(self.children) > 512:
                del self.children[next(iter(self.children))]
            local = data.get("mode") in {"one-shot", "continuable"}
            if not self.owner:
                return []
            return [ProcessEvent(
                item_id=identity(child, "dsh-child-ref"), kind="agent", phase="end",
                status="unknown", turn_id=self.owner,
                server="dsh", tool="subagent_reference",
                title=str(data.get("label") or "DSH 子代理")[:1024],
                summary="外部代理 · 仅记录" if not local else "查看子代理过程",
                input={"agent_run_id": wire_session_id(child) if local else None})]
        if kind == "turn/end":
            self.running = False
            opening = self.autonomous(data["turn"])
            if not self.open:
                return []
            self.open = False
            reason = data.get("reason", {})
            status = reason.get("kind", "interrupted")
            subtype = {"completed": "success", "aborted": "interrupted", "blocked": "error_blocked",
                       "error": "error_model", "max-tokens": "error_max_tokens"}.get(status, status)
            error = status in {"error", "max-tokens", "blocked"}
            details = reason.get("error", {})
            opening += self._settle_retries(
                outcome="failed" if error else "succeeded" if status == "completed" else "interrupted")
            out = opening + [TurnEnd(turn_id=owner, result=TurnResult(
                subtype="steered", duration_ms=0, is_error=False)) for owner in self.superseded]
            self.superseded.clear()
            if error:
                out.append(ProcessEvent(
                    item_id=f"dsh-error-{seq}", kind="model", phase="end", status="failed",
                    turn_id=self.owner, title={"blocked": "DSH 等待处理", "max-tokens": "达到输出长度限制"}.get(status, "DSH 模型请求失败"),
                    summary=str(details.get("message") or "请检查 DSH 状态后继续。")[:4096]))
            self.fork_seqs[self.owner] = seq
            while len(self.fork_seqs) > 256:
                del self.fork_seqs[next(iter(self.fork_seqs))]
            out.append(TurnEnd(turn_id=self.owner, result=TurnResult(
                subtype=subtype, dsh_turn=data["turn"], duration_ms=max(0, int((stamp-self.started)*1000)),
                is_error=error, **({"error": str(details.get("message", ""))[:4096]} if error else {}))))
            return out
        if kind == "compaction/summary":
            # Only the replaced span is priced. Neither the generated summary
            # nor its billing usage measures the remaining context.
            key, count = data.get("compactionId"), data.get("shadowedTokenCount")
            self.compaction_span = (
                (key, count) if isinstance(key, str) and key
                and type(count) is int and 0 <= count <= MAX_SAFE_WIRE_INTEGER else None
            )
            return []
        if kind in {"compaction/start", "compaction/end"}:
            ended = kind == "compaction/end"
            span, self.compaction_span = self.compaction_span, None
            started, self.compaction_start = self.compaction_start, None
            key, now = data.get("compactionId"), event.get("time")
            duration = None
            if isinstance(key, str) and key and type(now) is int and 0 < now <= MAX_SAFE_WIRE_INTEGER:
                if not ended:
                    self.compaction_start = (key, now)
                elif started and started[0] == key and now >= started[1]:
                    duration = now - started[1]
            turn = data.get("turn")
            opening = self.autonomous(turn) if self.running and type(turn) is int and turn == self.turn else []
            summary = str(data.get("error") or "")[:4096] if ended else ""
            if ended and not summary:
                if data.get("sourceCommandId") or ("turn" in data and turn is None):
                    summary = "手动压缩"
                elif type(turn) is int:
                    summary = "自动压缩"
                if span and span[0] == data.get("compactionId"):
                    summary = " · ".join(filter(None, (summary, f"覆盖约 {span[1]:,} tokens")))
            return opening + [ProcessEvent(
                item_id=identity(data.get("compactionId", seq), "dsh-compact"),
                turn_id=self.owner, kind="compaction", phase="end" if ended else "start",
                status=("failed" if data.get("error") else "succeeded") if ended else "running",
                title="压缩上下文", summary=summary or None, duration_ms=duration)]
        if kind == "todo/write":
            todos = data.get("todos", [])
            return [TurnPlan(item_id="dsh-todo", turn_id=self.owner, plan=[{
                "step": str(t.get("content", t.get("text", ""))),
                "status": {"pending": "pending", "in_progress": "inProgress", "completed": "completed"}.get(t.get("status"), "pending"),
            } for t in todos[:64]])]
        if kind in {"command/run", "command/done"}:
            ended = kind.endswith("done")
            command_id = data["commandId"]
            if not ended:
                # Keep self.owner for late workspace results, but never assign
                # commands issued while idle to the last completed reply.
                self.commands[command_id] = (self.owner if self.open else None,
                                             "/" + data.get("name", "命令"))
                while len(self.commands) > 256:
                    del self.commands[next(iter(self.commands))]
            owner, title = (self.commands.pop(command_id, (None, "/命令")) if ended
                            else self.commands[command_id])
            # Session setup (notably the initial /permission selection) has no
            # conversation owner. It must not manufacture an empty work turn.
            # Explicit slash commands still return DshCommandResult feedback.
            # Keep the admission owner/name across a later prompt or steering:
            # command/done carries only commandId, kind and text.
            if owner is None:
                return []
            return [ProcessEvent(
                item_id=identity(command_id, "dsh-command"), turn_id=owner,
                kind="command", phase="end" if ended else "start",
                status=("failed" if data.get("kind") == "error" else "succeeded") if ended else "running",
                title=title, summary=str(data.get("text", ""))[:8192] or None)]
        # Domain projections (goals, presets, titles, permissions), constructor
        # seeds and model-context replacements do not create conversation rows.
        return []

    def _replace_text(self, data, owner, blocks, *, settled=True):
        out = []
        # Native DSH continues the step loop when the assembled assistant
        # message contains tool calls. Its accompanying text is a preamble,
        # including text before ask_user_question, not a finished answer.
        channel = "final" if settled and not any(
            b.get("type") == "tool-call" for b in blocks
        ) else "commentary"
        for channel, kind in (("thinking", "reasoning"), (channel, "text")):
            text = text_content(blocks, kind)
            message_id = self.message_id(data["turn"], data["step"], channel)
            # An empty replacement only retires a provisional block already seen.
            if not text and not (self.attempt and self.attempt.text):
                continue
            out.extend([AssistantMsgStart(message_id=message_id, turn_id=owner, channel=channel),
                        Delta(message_id=message_id, turn_id=owner, channel=channel, text=text, replace=True)])
            if settled:
                out.append(AssistantMsgEnd(message_id=message_id, turn_id=owner, channel=channel))
        return out

    def baseline(self, baseline: dict) -> list:
        self.attempt = None
        active = baseline.get("activeAttempt")
        if not active:
            return []
        out = self.frame({"type": "start", "revision": baseline["revision"], **active})
        for packed in active.get("stream", []):
            if packed.get("type") in {"text-chunks", "reasoning-chunks"}:
                kind = "text-delta" if packed["type"] == "text-chunks" else "reasoning-delta"
                out += self._chunk({"type": kind, "index": packed["index"], "text": "".join(packed["texts"])})
            elif packed.get("type") == "chunk":
                out += self._chunk(packed["chunk"])
        self.attempt.next_index = active.get("nextIndex", 0)
        return out

    def frame(self, frame: dict) -> list:
        kind = frame.get("type")
        if kind == "start":
            opening = self.autonomous(frame["turn"])
            self.attempt = Attempt(frame["attemptId"], frame["turn"], frame["step"],
                                   self.owner_for(frame), frame["revision"],
                                   started_after=frame.get("startedAfterSeq", -1))
            return opening
        attempt = self.attempt
        if attempt is None or frame.get("attemptId") != attempt.id:
            raise DshError("stream_gap", "DSH 输出尝试发生变化，正在重新同步。")
        if frame.get("revision") != attempt.revision + 1 or frame.get("index") != attempt.next_index:
            raise DshError("stream_gap", "DSH 输出片段不连续，正在重新同步。")
        attempt.next_index += 1
        attempt.revision = frame["revision"]
        if kind == "chunk":
            return [] if attempt.settled else self._chunk(frame["chunk"])
        if kind == "end":
            outcome = frame.get("outcome", {})
            if outcome.get("kind") == "committed" and outcome.get("seq", self.cursor+1) > self.cursor:
                raise DshError("stream_gap", "DSH 输出缺少正式记录，正在重新同步。")
            out = [] if attempt.settled else self._replace_text(
                {"turn": attempt.turn, "step": attempt.step}, attempt.owner, [])
            self.attempt = None
            return out
        raise DshError("invalid_stream", "DSH 输出片段格式无效。")

    def _chunk(self, chunk):
        attempt = self.attempt
        if attempt is not None and chunk.get("type") == "usage":
            return self.usage.update(attempt.owner, attempt.id,
                                     native_usage(chunk.get("usage"), "dsh"))
        if attempt is None or chunk.get("type") not in {"text-delta", "reasoning-delta"}:
            return []
        channel = "thinking" if chunk["type"] == "reasoning-delta" else "commentary"
        index = chunk.get("index", 0)
        text = str(chunk.get("text", ""))
        _, old = attempt.text.get(index, (channel, ""))
        attempt.text[index] = (channel, old + text)
        if channel == "commentary":
            text = stream_text(attempt.pending_cards, index, text, old)
            if not text:
                return []
        message_id = self.message_id(attempt.turn, attempt.step, channel)
        return [AssistantMsgStart(message_id=message_id, turn_id=attempt.owner, channel=channel),
                Delta(message_id=message_id, turn_id=attempt.owner, channel=channel, text=text)]
