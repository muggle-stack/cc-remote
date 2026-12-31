"""Host-scoped DSH reminders and optional restart decisions, outside chat history."""
import asyncio
import hashlib
from contextlib import suppress

from cc_remote.protocol import DshItem
from cc_remote.wrapper.dsh_client import DshError, MODERN_DSH_VERSIONS, native_session_id, wire_session_id


def report_id(run):
    return hashlib.sha256(run["runId"].encode()).hexdigest()[:32]


class DshActivity:
    """Share one pair of subscriptions across browsers on a single Host connection."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.lock = asyncio.Lock()
        self.generation = None
        self.tasks = []
        self.reading = self.recovery = None
        self.revision = 0
        self.notification = None

    async def close(self):
        async with self.lock:
            await self._stop()

    async def _stop(self):
        self.generation = None
        if self.notification:
            self.tasks.append(self.notification)
            self.notification = None
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        self.reading = self.recovery = None

    async def _notify(self):
        # A restart can change many rows together. Refresh the catalog only once.
        await asyncio.sleep(0.08)
        self.notification = None
        with suppress(Exception):
            await self.runtime.invalidate()

    def _changed(self):
        self.revision += 1
        if not self.notification:
            self.notification = asyncio.create_task(self._notify(), name="dsh-activity-refresh")

    async def _frames(self, client, generation, endpoint):
        delay = 0.5
        while (generation == self.generation == client.generation
               and client is self.runtime.client and not self.runtime.closed):
            try:
                async for frame in client.stream(endpoint):
                    delay = 0.5
                    yield frame
                return
            except DshError as exc:
                if exc.code not in {"stream_limit", "stream_overflow", "disconnected", "timeout", "request_failed"}:
                    raise
            except OSError:
                pass
            # Retry transient failures even if the socket itself never changed.
            await asyncio.sleep(delay)
            delay = min(15, delay * 2)

    async def _follow(self, client, generation, channel, ready):
        endpoint = "sessionStatus/follow" if channel == "reading" else "sessionAutoResume/watch"
        try:
            async for frame in self._frames(client, generation, endpoint):
                if generation != self.generation or client is not self.runtime.client or generation != client.generation:
                    break
                if channel == "reading":
                    if frame["type"] == "baseline":
                        self.reading = {row["sessionId"]: row for row in frame["items"]}
                    elif frame["type"] == "changed" and self.reading is not None:
                        row = frame["state"]
                        self.reading[row["sessionId"]] = row
                    else:
                        continue
                else:
                    self.recovery = frame
                ready.set()
                self._changed()
        except (DshError, OSError, TimeoutError, KeyError, TypeError, ValueError):
            # Plugins are optional. Do not poll an absent endpoint or expose its diagnostics.
            pass
        finally:
            ready.set()
            if generation == self.generation and getattr(self, channel) is not None:
                setattr(self, channel, None)
                self._changed()

    async def _start(self, client):
        async with self.lock:
            generation = client.generation
            if not generation or client is not self.runtime.client or self.runtime.closed:
                raise DshError("disconnected", "DSH 连接已变化。")
            if generation != self.generation:
                await self._stop()
                self.generation = generation
                self.ready = [asyncio.Event(), asyncio.Event()]
                self.tasks = [asyncio.create_task(self._follow(client, generation, channel, ready),
                                                  name="dsh-" + channel)
                              for channel, ready in zip(("reading", "recovery"), self.ready)]
            events = self.ready
        # A slow optional service must not hold up session selection.
        with suppress(TimeoutError):
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in events)), 0.5)
        return generation

    async def _visible(self, client, generation):
        rows = await client.list_sessions()
        if (not generation or generation != self.generation or generation != client.generation
                or client is not self.runtime.client):
            raise DshError("disconnected", "DSH 连接已变化，请刷新后重试。")
        private = self.runtime.sidechats.check()
        return {row["sessionId"] for row in rows if row.get("origin") not in ("subagent", "side")
                and wire_session_id(row["sessionId"]) not in private}

    def _reports(self, visible):
        for run in (self.recovery or {}).get("earlierRuns", []):
            # Native acknowledgement removes an entire report. Never dismiss a hidden row.
            if run["items"] and all(item["sessionId"] in visible for item in run["items"]):
                yield run

    async def read(self, cmd, response):
        client = self.runtime.client
        if await client.host_version() not in MODERN_DSH_VERSIONS:
            return []
        generation = await self._start(client)
        visible = await self._visible(client, generation)
        header = DshItem(id="activity", data={"generation": generation, "revision": self.revision,
                         "reading": self.reading is not None, "recovery": self.recovery is not None,
                         "unsettled": (self.recovery or {}).get("previousRun") == "unsettled"})
        rows = []
        for item in (self.recovery or {}).get("items", []):
            if item["sessionId"] in visible:
                sid = wire_session_id(item["sessionId"])
                rows.append(DshItem(id=sid, sid=sid, state=item["status"],
                                    data={"unconfirmed": item.get("errorCode") == "SESSION_AUTO_RESUME_UNFLUSHED"}))
        for run in self._reports(visible):
            rows.append(DshItem(id=report_id(run), sid=wire_session_id(run["items"][0]["sessionId"]), state="report",
                        data={"startedAt": run["startedAt"], "count": len(run["items"]),
                              "failed": sum(item["status"] == "failed" for item in run["items"])}))
        offset = cmd.before_seq or 0
        total = len(rows)
        rows = rows[offset:offset + 255]
        for native, item in (self.reading or {}).items():
            if native in visible:
                if offset <= total < offset + 255:
                    sid = wire_session_id(native)
                    rows.append(DshItem(id=sid, sid=sid, state="reading", data={
                        key: item[key] for key in ("completedTurn", "readTurn", "failed", "manualUnread")}))
                total += 1
        # Recovery rows precede the paged reading records.
        response.has_more = total > offset + 255
        response.next_seq = offset + 255 if response.has_more else None
        return [header, *rows]

    async def manage(self, sid, body):
        client = self.runtime.client
        generation = body.get("generation")
        native = native_session_id(sid)
        visible = await self._visible(client, generation)
        if native not in visible:
            raise DshError("not_found", "会话不在当前设备的主会话列表中。")
        if body["action"] == "session_read":
            kind = body.get("mark")
            if self.reading is None or kind not in ("read", "unread", "acknowledge"):
                raise DshError("unsupported", "DSH 暂不支持同步已读状态。")
            action = {"type": kind}
            if kind != "unread":
                through = body.get("throughTurn")
                completed = self.reading.get(native, {}).get("completedTurn", 0)
                if type(through) is not int or not 0 <= through <= completed:
                    raise DshError("invalid_read", "已读位置无效，请刷新会话。")
                action["throughTurn"] = through
            await client.rpc("sessionStatus/mark", {"sessionId": native, "action": action}, generation=generation)
            return "已同步阅读状态。"

        choice = body.get("choice")
        if choice == "resume":
            await self.runtime.ensure_unarchived(sid)
        row = next((item for item in (self.recovery or {}).get("items", []) if item["sessionId"] == native), None)
        status = row and row["status"]
        decision = {"resume": [], "dismiss": []}
        if choice == "acknowledge":
            report = next((run for run in self._reports(visible) if report_id(run) == body.get("report")
                           and run["items"][0]["sessionId"] == native), None)
            if not report:
                raise DshError("recovery_changed", "恢复记录已更新。")
            decision["acknowledge"] = [report["runId"]]
        elif (status == body.get("status") and (choice == "resume" and status == "awaiting-decision"
                or choice == "dismiss" and status in ("awaiting-decision", "resumed", "failed"))):
            decision[choice].append(native)
        else:
            raise DshError("recovery_changed", "任务恢复状态已变化，请刷新。")
        # Only the Host owns resumption. Never manufacture another prompt.
        await client.rpc("sessionAutoResume/decide", {"decision": decision}, generation=generation)
        return "已提交恢复决定。"
