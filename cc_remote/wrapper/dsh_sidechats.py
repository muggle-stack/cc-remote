"""Persistent native DSH forks presented as owner-scoped side chats.

Only association metadata is stored here. Native history, execution and files
remain owned by DSH. Releasing a side chat preserves its running work.
"""
import asyncio
import json
import math
import os
import tempfile
import time

from cc_remote.protocol import BtwClosed, BtwOpened, BtwSessionInfo, DshItem, Effort, Model, Perm, Snapshot
from cc_remote.wrapper.dsh_client import TESTED_DSH_VERSION, DshError, native_session_id, wire_session_id

PLUGIN = "@deepseek-ai/dsh-client-ui-sidechat"
BLOCKERS = {
    "missing_owner": "无法确认侧聊所属账号，请重新登录。",
    "missing_parent": f"请先选择主会话。侧聊需要 DSH {TESTED_DSH_VERSION} 和已启用的官方侧聊插件。",
    "version": f"请先将 DSH 更新到 {TESTED_DSH_VERSION}，再启用官方侧聊插件。",
    "plugin_missing": "请在当前 DSH 的插件管理中添加官方侧聊插件。",
    "plugin_disabled": "请在当前 DSH 的插件管理中启用官方侧聊插件。",
    "plugin_inactive": "官方侧聊插件尚未就绪，请检查 DSH 插件运行状态。",
}


class SidechatUnavailable(DshError):
    """Keep the existing wire code for older clients."""

    def __init__(self, blocker):
        super().__init__("sidechat_unavailable", BLOCKERS[blocker])
        self.blocker = blocker


def open_diagnostic(exc):
    # Don't log arbitrary Host codes or details. Only emit known classifications.
    if isinstance(exc, SidechatUnavailable):
        return "preflight", exc.blocker
    if exc.code in {"sidechat_empty", "sidechat_invalid", "sidechat_save", "uncertain_mutation"}:
        return "fork", exc.code
    if exc.code in {"sidechat_limit", "session_limit", "sidechat_owner", "sidechat_nested",
                    "sidechat_index", "invalid_session", "private_session", "sidechat_unavailable"}:
        return "preflight", exc.code
    if exc.code in {"disconnected", "not_configured", "auth_required", "auth_expired", "unavailable"}:
        return "connection", exc.code
    return "open", "unconfirmed" if exc.outcome_unknown else "host_error"


def permits(cmd, row):
    """Narrow exception to the native-side exclusion, after owner validation."""
    if not cmd.client_id:
        return False
    if cmd.type in {"open_btw", "close_btw"}:
        return True
    if row.get("closed"):
        return False
    if cmd.type in {"read_dsh", "set_dsh_control"}:
        try:
            if cmd.type == "read_dsh":
                if cmd.kind != "diagnostics" or cmd.target_sid or not cmd.query.startswith("{"):
                    return False
                body = json.loads(cmd.query)
                return body.get("watch") in ("question", "answers") or ("watch" not in body and "lease" in body)
            if cmd.kind == "effort":
                return True
            return cmd.kind == "manage" and json.loads(cmd.value).get("action") in ("question_hold", "question_answer")
        except (ValueError, TypeError, AttributeError, RecursionError):
            return False
    return cmd.type in {
        "sync_btw", "query", "steer", "interrupt", "set_model", "set_effort", "answer_question",
        "get_queued_query", "cancel_queued_query", "update_queued_query", "reorder_queued_queries",
        "get_file_preview", "get_preview_asset", "authorize_preview", "get_history_image",
        "get_session_artifacts", "get_session_artifact_preview", "acknowledge_completion", "get_context",
    }


class DshSidechats:
    def __init__(self, runtime):
        self.runtime = runtime
        self.path = runtime.machine.cfg.state_dir / "dsh-sidechats.json"
        self.lock = asyncio.Lock()
        try:
            self.rows = json.loads(self.path.read_text())
            if not isinstance(self.rows, dict) or len(self.rows) > 512:
                raise ValueError
            for sid, row in self.rows.items():
                native_session_id(sid)
                native_session_id(row["parent"])
                if (type(row.get("native", False)) is not bool or type(row.get("closed", False)) is not bool
                        or not isinstance(row["owner"], str) or not row["owner"]
                        or type(row["cut"]) is not int or row["cut"] < 0
                        or type(row["created"]) not in (int, float)
                        or not math.isfinite(row["created"]) or row["created"] < 0):
                    raise ValueError
        except FileNotFoundError:
            self.rows = {}
        except (OSError, ValueError, TypeError, KeyError):
            # Never expose private native forks because a local index is bad.
            self.rows = None

    def check(self):
        if self.rows is None:
            raise DshError("sidechat_index", "侧聊关联记录不可读取，请修复本机记录后重试。")
        return self.rows

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".dsh-sidechats-")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(self.rows, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def catalog(self, owner):
        return [BtwSessionInfo(btw_sid=sid, parent_sid=row["parent"], engine="dsh", created_at=row["created"],
                              state=getattr(self.runtime.machine.sessions.get(sid), "state", "idle"))
                for sid, row in self.check().items() if row["owner"] == owner and not row.get("closed")]

    def bind(self, ctx):
        row = self.check().get(ctx.key)
        if row:
            ctx.btw, ctx.btw_announced = True, not row.get("closed")
            ctx.parent_sid, ctx.owner_client_id, ctx.btw_created_at = row["parent"], row["owner"], row["created"]

    def filter_snapshot(self, sid, snapshot):
        row = self.check().get(sid)
        if not row:
            return snapshot
        records = [r for r in snapshot["records"] if r["event"]["seq"] > row["cut"]]
        return {**snapshot, "records": records,
                "hasMore": bool(snapshot.get("hasMore") and records and records[0]["event"]["seq"] > row["cut"] + 1)}

    async def blocker(self):
        client = self.runtime.client
        if await client.host_version() != TESTED_DSH_VERSION:
            return "version"
        plugins = await client.rpc("pluginManager/listPlugins")
        if not isinstance(plugins, list):
            return "plugin_inactive"
        matches = [p for p in plugins if isinstance(p, dict) and p.get("moduleName") == PLUGIN]
        if not matches:
            return "plugin_missing"
        enabled = [p for p in matches if p.get("enabled") is True]
        if not enabled:
            return "plugin_disabled"
        return None if any(p.get("fiberPhase") == "active" for p in enabled) else "plugin_inactive"

    async def available(self):
        return await self.blocker() is None

    def matches(self, sid, item):
        """Only this Wrapper's exact side fork may bypass the native-side filter."""
        row = self.check().get(sid)
        return bool(row and row.get("native") and item and item.get("origin") == "side"
                    and item.get("sessionId") == native_session_id(sid)
                    and item.get("parentSessionId") == native_session_id(row["parent"]))

    async def directory(self, cmd):
        # Requester-only. Never adopt the Host's other side conversations.
        owner = cmd.owner_id or cmd.client_id
        if not owner or not cmd.client_id:
            return []
        blocker = await self.blocker()
        if blocker:
            return [DshItem(id="sidechat", state="unavailable", data={"reason": blocker})]
        items = [DshItem(id="sidechat", state="available", data={"native": True})]
        saved = {sid: row for sid, row in self.check().items() if row.get("native")
                 and row["parent"] == cmd.sid and row["owner"] == owner and row.get("closed")}
        if saved:
            native = {r["sessionId"]: r for r in await self.runtime.client.list_sessions()}
            for sid in sorted(saved, key=lambda k: saved[k]["created"], reverse=True):
                item = native.get(native_session_id(sid))
                if not self.matches(sid, item) or item["sessionId"] in self.runtime.archived:
                    continue
                title = item.get("projections", {}).get("values", {}).get("title") or "侧边对话"
                items.append(DshItem(id=sid, sid=sid, title=title[:256], state="saved"))
                if len(items) == 256:
                    break
        return items

    def _store(self, sid, row):
        rows = self.check()
        previous = rows.pop(sid, None)
        if row is not None:
            rows[sid] = row
        try:
            self.save()
        except OSError:
            rows.pop(sid, None)
            if previous:
                rows[sid] = previous
            raise DshError("sidechat_save", "侧聊关联未能保存，请稍后重试。") from None

    async def open(self, cmd):
        machine, runtime = self.runtime.machine, self.runtime
        owner = cmd.owner_id or cmd.client_id
        if not owner or not cmd.client_id:
            raise SidechatUnavailable("missing_owner")
        if not cmd.sid:
            raise SidechatUnavailable("missing_parent")
        async with self.lock:
            rows = self.check()
            blocker = await self.blocker()
            if blocker:
                raise SidechatUnavailable(blocker)
            saved = rows.get(cmd.sid)
            if saved and (not saved.get("native") or saved["owner"] != owner):
                raise DshError("sidechat_owner", "无法打开此侧聊。")
            parent = saved["parent"] if saved else cmd.sid
            await runtime.client.check_session(parent)
            await runtime.ensure_unarchived(parent)
            if not saved or saved.get("closed"):
                owner_limit = max(0, min(8, machine.cfg.max_concurrent_sessions - 1))
                if not owner_limit:
                    raise DshError("sidechat_limit", "设备只允许一个会话，请调高 MAX_CONCURRENT_SESSIONS。")
                if sum(r["owner"] == owner and not r.get("closed") for r in rows.values()) >= owner_limit:
                    raise DshError("sidechat_limit", "打开的侧聊已达上限，请先关闭其他侧聊。")
            if saved:
                # Reopening by private ID can never fall through to another fork.
                sid = cmd.sid
                await runtime.ensure_unarchived(sid)
                if not saved.get("closed"):
                    raise DshError("sidechat_nested", "侧聊中不能再创建侧聊。")
            else:
                if len(rows) >= 512:
                    raise DshError("sidechat_limit", "设备的 DSH 侧聊记录已满。")
                sid = await self._fork(cmd, owner)
            child = await runtime.ctx(sid)
            if saved:
                self._store(sid, {**saved, "closed": False})
                self.bind(child)
            async with machine._btw_lock:
                machine._btw_revision += 1
                event = BtwOpened(request_id=cmd.request_id, btw_sid=sid, parent_sid=parent, engine="dsh",
                    created_at=child.btw_created_at, revision=machine._btw_revision, sid=sid, to=cmd.client_id, owner_id=owner)
                await machine.transport.send(event)
                await machine._publish_btw_sync(owner)
            snap = Snapshot(sid=sid, to=cmd.client_id, owner_id=owner, cc_session_id=None, state=child.state,
                cwd=child.cwd, generation=machine.instance_id, control=machine._session_control(child))
            await machine.transport.send(snap)
            for frame in (Model(model=child.sdk.model) if child.sdk.model else None,
                          Effort(effort=child.sdk.effort) if child.sdk.effort else None,
                          Perm(mode=child.sdk.permission_mode), child.sdk.state.model_copy(deep=True)):
                if frame is not None:
                    await machine._emit(child, frame)
            return event, snap

    async def _fork(self, cmd, owner):
        runtime = self.runtime
        identity, fresh, receipt = await runtime.mutation_intent(cmd, "sidechat", {"parent": cmd.sid})
        if not fresh:
            sid = receipt["sid"]
            row = self.check().get(sid)
            if not row or row["parent"] != cmd.sid or row["owner"] != owner or row.get("closed"):
                raise runtime.uncertain_mutation()
            return sid
        try:
            await runtime.ensure_capacity()
        except DshError:
            await asyncio.to_thread(runtime.mutations.discard_unsent, identity)
            raise
        # The Host chooses the cut (also mid-turn), cancels inherited queued
        # input and sets the child's native origin. Never fall back to session/fork.
        try:
            result = await runtime.client.rpc("sidechat/fork", {"request": {
                "sessionId": native_session_id(cmd.sid), "titlePrefix": "侧边对话"}})
        except DshError as exc:
            if exc.code == "session/fork-unavailable":
                raise DshError("sidechat_empty", "先在主会话发送一条消息，再打开侧聊。") from None
            raise
        sid = wire_session_id(result["sessionId"])
        if sid == cmd.sid or sid in self.check() or sid in runtime.machine.sessions:
            raise DshError("sidechat_invalid", "DSH 返回了无效的侧聊。")
        await asyncio.to_thread(runtime.mutations.created, identity, sid)
        native = native_session_id(sid)
        item = next((r for r in await runtime.client.list_sessions() if r["sessionId"] == native), None)
        if not item or item.get("origin") != "side" or item.get("parentSessionId") != native_session_id(cmd.sid):
            raise DshError("sidechat_invalid", "无法确认 DSH 侧聊归属。")
        inherited = await runtime.client.history_snapshot(sid, max_messages=1)
        if type(inherited.get("cursor")) is not int or inherited["cursor"] < 0:
            raise DshError("sidechat_invalid", "无法确认侧聊的起始位置。")
        row = {"parent": cmd.sid, "owner": owner, "created": time.time(),
               "cut": inherited["cursor"], "native": True}
        self._store(sid, row)
        await asyncio.to_thread(runtime.mutations.finish, identity, {"sid": sid})
        return sid

    async def sync(self, cmd):
        runtime = self.runtime
        ctx = await runtime.ctx(cmd.sid)
        snapshot = self.filter_snapshot(ctx.key, await runtime.client.history_snapshot(ctx.key, max_messages=100))
        _, frames = runtime._project(snapshot)
        history = runtime.machine._btw_history(ctx)
        # Rebuild only on a cold restore; resident live history may have
        # progressed beyond this read and must not be overwritten by it.
        if not history.turns:
            for frame in frames:
                history.observe(frame)
        return await runtime.machine._handle_sync_btw(cmd)

    async def release(self, cmd):
        machine = self.runtime.machine
        async with self.lock:
            row = self.check().get(cmd.sid)
            if not row:
                return None
            if row["owner"] != (cmd.owner_id or cmd.client_id):
                raise DshError("sidechat_owner", "无法关闭此侧聊。")
            if row.get("closed"):
                return None
            ctx = machine.sessions.get(cmd.sid)
            if row.get("native"):
                # The official endpoint alone decides whether this tab is unused.
                # A used side conversation remains private even after the tab closes.
                result = await self.runtime.client.rpc("sidechat/archiveUnused", {
                    "request": {"sessionId": native_session_id(cmd.sid)}})
                if not isinstance(result, dict) or type(result.get("archived")) is not bool:
                    raise DshError("sidechat_archive", "无法确认侧聊是否已归档。")
                archived = result["archived"]
                self._store(cmd.sid, None if archived else {**row, "closed": True})
                self.runtime.features.watch.stop_session(cmd.sid)
                if ctx:
                    ctx.btw_announced = False
                    if archived:
                        await machine._detach_idle_session(cmd.sid)
            else:
                # Older associations describe ordinary user forks, not native side chats.
                self._store(cmd.sid, None)
                if ctx:
                    ctx.btw = ctx.btw_announced = False
                    ctx.owner_client_id = ctx.parent_sid = None
            async with machine._btw_lock:
                machine._btw_revision += 1
                event = BtwClosed(sid=cmd.sid, btw_sid=cmd.sid, parent_sid=row["parent"],
                                  owner_id=row["owner"], revision=machine._btw_revision)
                await machine.transport.send(event)
            await self.runtime.invalidate()
            return event
