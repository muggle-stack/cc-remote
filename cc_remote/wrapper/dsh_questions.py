"""Native deadlines and continued DSH questions. No synthetic user messages."""
import asyncio
from contextlib import aclosing
from dataclasses import dataclass, field

from cc_remote.protocol import DshItem
from cc_remote.wrapper.dsh_client import DshError, native_session_id
from cc_remote.wrapper.dsh_watch import current_host


@dataclass
class Clock:
    agent: str
    key: str
    timed: bool
    held: asyncio.Event = field(default_factory=asyncio.Event)
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    # Timed waits are native per-connection claims. A passive viewer must not
    # retain another browser's pause after that browser detaches.
    claims: dict[asyncio.Event, tuple[str | None, float, str]] = field(default_factory=dict)
    resume: set[tuple[str | None, str]] = field(default_factory=set)
    attached: asyncio.Event = field(default_factory=asyncio.Event)
    successor: asyncio.Event | None = None

    def pause(self, owner, generation):
        now = asyncio.get_running_loop().time()
        accepted = False
        for hold, (client, deadline, peer) in self.claims.items():
            if client in (None, owner) and generation == peer and (deadline > now or hold.is_set()):
                hold.set()
                accepted = True
        return accepted

    def handoff(self, successor):
        self.successor = successor.attached
        successor.resume.update((owner, peer) for hold, (owner, _, peer) in self.claims.items()
                                if hold.is_set())

    async def until_closed(self, operation, timeout=None):
        task = asyncio.ensure_future(operation)
        closed = asyncio.create_task(self.closed.wait())
        try:
            done, _ = await asyncio.wait((task, closed), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            if task in done and closed not in done:
                return task.result()
        finally:
            task.cancel()
            closed.cancel()
            await asyncio.gather(task, closed, return_exceptions=True)

    @classmethod
    def from_request(cls, agent, request):
        wait = request.get("wait") or {}
        timed = wait.get("timed") is True
        key = wait.get("callId") if timed else (request.get("timeout") or {}).get("id")
        if isinstance(key, str) and key:
            return cls(agent, key, timed)

    async def observe(self, client, owner=None):
        endpoint = "userQuestions/attachWait" if self.timed else "userQuestions/watchTimeout"
        args = {"agentId": self.agent, "callId" if self.timed else "id": self.key}
        async with aclosing(client.stream(endpoint, args)) as stream:
            frame = await self.until_closed(anext(stream, None))
            if frame is None or self.closed.is_set():
                return
            remaining = max(0, int(frame.get("remainingMs", 0)))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + remaining / 1000
            hold = asyncio.Event() if self.timed else self.held
            if self.timed:
                peer = client.generation
                self.claims[hold] = (owner, deadline, peer)
                if (owner, peer) in self.resume:
                    self.resume.discard((owner, peer))
                    hold.set()
            self.attached.set()
            try:
                if frame.get("held"):
                    hold.set()
                if not hold.is_set():
                    yield DshItem(id="clock", state="continue" if self.timed else "expire", data={"ms": remaining})
                if not hold.is_set():
                    if self.timed:
                        if not await self.until_closed(hold.wait(), max(0, deadline - loop.time())):
                            return
                    else:
                        update = await self.until_closed(anext(stream, None))
                        if not update or not update.get("held"):
                            return
                        hold.set()
                if not self.closed.is_set():
                    yield DshItem(id="clock", state="held")
                    await self.closed.wait()
            finally:
                self.claims.pop(hold, None)
                if self.timed and not self.claims:
                    # The next four-question sheet has a new browser lease.
                    # Keep the native claim only until its successor attaches.
                    if self.successor is not None:
                        try:
                            await asyncio.wait_for(self.successor.wait(), 5)
                        except TimeoutError:
                            pass


def answer_item(q, reply):
    values = reply if isinstance(reply, list) else [reply]
    if not values or not all(isinstance(v, str) and v.strip() and len(v) <= 16000 for v in values):
        raise DshError("bad_answer", "请回答全部问题。")
    labels = {o["label"] for o in q.get("options", [])}
    selected = [v for v in values if v in labels]
    custom = [v for v in values if v not in labels]
    if len(set(values)) != len(values) or (len(values) > 1 and not q.get("multiSelect")):
        raise DshError("bad_answer", "请检查所选的回答。")
    return {"id": q["id"], "selected": selected, **({"custom": "\n".join(custom)} if custom else {})}


async def continued(client, sid):
    values = (await client.history_baseline(sid))["values"]
    inbox = values.get("inbox") or {}
    queued = set()
    for key in ("next-step", "next-turn"):
        for message in inbox.get(key, []):
            source = message.get("source") if isinstance(message, dict) else None
            if isinstance(source, dict) and source.get("kind") == "user-question-reply":
                queued.add(source.get("callId"))
    return [r for r in (values.get("userQuestions") or {}).get("active", [])
            if r.get("state") == "continued" and r.get("callId") not in queued and r.get("questions")]


async def cards(client, sid):
    rows = await continued(client, sid)
    result = []
    for row in rows[:16]:
        questions = [{"question": q["question"], "multi": bool(q.get("multiSelect")),
                      "detail": q.get("detail") or "", "options": [o["label"] for o in q.get("options", [])]}
                     for q in row["questions"]]
        result.append(DshItem(id=row["callId"], state="continued",
            data={"questions": questions, "generation": client.generation}))
    return result


async def manage(runtime, sid, body, *, owner=None):
    client = runtime.client
    generation = await current_host(client)
    if body["action"] == "question_hold":
        ask = body.get("ask")
        clock = runtime.features.watch.questions.get((sid, ask)) if isinstance(ask, str) else None
        if not clock or clock.closed.is_set() or (clock.timed and not clock.pause(owner, generation)):
            raise DshError("expired", "问题已结束。")
        if not clock.timed and not clock.held.is_set():
            if await client.rpc("userQuestions/holdTimeout",
                    {"agentId": clock.agent, "id": clock.key}, generation=generation) is not True:
                raise DshError("expired", "未能暂停倒计时，问题可能已过期。")
        if clock.closed.is_set():
            raise DshError("expired", "问题已结束。")
        if not clock.timed:
            clock.held.set()
        return "已暂停倒计时"
    await runtime.ensure_unarchived(sid)
    rows = await continued(client, sid)
    row = next((r for r in rows if r["callId"] == body.get("id")), None)
    replies = body.get("answers")
    if not row or generation != body.get("generation"):
        raise DshError("expired", "问题已更新，请刷新后确认。")
    if not isinstance(replies, list) or len(replies) != len(row["questions"]):
        raise DshError("bad_answer", "请回答全部问题。")
    answers = [answer_item(q, reply) for q, reply in zip(row["questions"], replies, strict=True)]
    if await client.rpc("userQuestions/answer", {"agentId": native_session_id(sid),
            "callId": row["callId"], "answer": {"answers": answers}}, generation=generation) is not True:
        raise DshError("expired", "问题已结束，未提交补充回答。")
    runtime.features.watch.changed(sid)
    return "补充回答已排队"
