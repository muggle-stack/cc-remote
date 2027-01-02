"""Bounded DSH product reads and explicitly addressed subagent controls."""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import tempfile
import time

from cc_remote.protocol import DshCommandResult, DshDownloadChunk, DshItem, DshReadResult
from cc_remote.wrapper.dsh_client import DshError, SUPPORTED_DSH_VERSIONS, MODERN_DSH_VERSIONS, native_session_id, wire_session_id
from cc_remote.wrapper.dsh_stream import text_content
from cc_remote.wrapper.dsh_card_blocks import card_answer
from cc_remote.wrapper import dsh_management, dsh_recommendations, dsh_search, dsh_team
from cc_remote.wrapper.dsh_terminal import DshTerminals
from cc_remote.wrapper.dsh_activity import DshActivity
from cc_remote.wrapper.dsh_watch import DshWatch

EXPORT_LIMIT = 128 * 1024 * 1024
CHUNK_SIZE = 256 * 1024


class DshFeatures:
    def __init__(self, runtime):
        self.runtime = runtime
        self.terminals = DshTerminals(runtime)
        self.activity = DshActivity(runtime)
        self.watch = DshWatch(runtime)
        self.workspace_lock = asyncio.Lock()
        self.installations = {}
        self.exports: dict[str, tuple[str, str, str, int, float]] = {}
        self.downloading: set[str] = set()
        self.export_lock = asyncio.Lock()
        self.sources_lock = asyncio.Lock()
        self.inflight = {}
        self.cleanup = None
        self.closed = False

    @property
    def client(self):
        return self.runtime.client

    async def read(self, cmd):
        response = DshReadResult(sid=cmd.sid, to=cmd.client_id,
                                 request_id=cmd.cmd_id, kind=cmd.kind)
        try:
            native = native_session_id(cmd.sid)
            if cmd.target_sid:
                native_session_id(cmd.target_sid)
            if cmd.kind in {"terminals", "terminal_output"}:
                response.items, response.next_seq = await self.terminals.read(cmd)
            elif cmd.kind in dsh_management.READS:
                response.items = await dsh_management.read(self.runtime, cmd, response)
            elif cmd.kind == "plugins" and cmd.query == "sidechats":
                response.items = await self.runtime.sidechats.directory(cmd)
            elif cmd.kind == "plugins" and cmd.query == "recommendations":
                response.items = await dsh_recommendations.read(self.runtime, cmd)
            elif cmd.kind == "plugins":
                rows = await self.client.rpc("pluginManager/listPlugins")
                response.items = [DshItem(id=row["entryId"], title=row["moduleName"],
                    state="enabled" if row.get("enabled") else "disabled",
                    detail="原生运行时保护的插件" if row.get("readOnlyReason") else str(row.get("fiberPhase") or ""),
                    controllable=not bool(row.get("readOnlyReason"))) for row in rows[:256]]
            elif cmd.kind == "job_output":
                if not cmd.job_id:
                    raise DshError("invalid_job", "请选择后台任务。")
                stream = self.client.stream("job/follow", {"request": {"sessionId": native,
                    "jobId": cmd.job_id, **({"from": cmd.before_seq} if cmd.before_seq is not None else {})}})
                text, total, offset, lost = "", None, cmd.before_seq or 0, False
                try:
                    async with asyncio.timeout(10):
                        async for frame in stream:
                            if frame["type"] == "opened":
                                total = frame["job"]["output"]["total"]
                                offset = frame["from"]
                                lost = offset > (cmd.before_seq or 0)
                            elif frame["type"] == "output":
                                text += "".join(c["text"] for c in frame["chunks"])
                                lost = lost or bool(frame.get("lossy")) or any(c.get("gapBefore") for c in frame["chunks"])
                                offset = frame["next"]
                            if frame["type"] == "status" or total is not None and offset >= total or len(text) >= 60000:
                                break
                finally:
                    await stream.aclose()
                response.items = [DshItem(id=cmd.job_id, detail=text[-60000:], state="lossy" if lost or len(text) > 60000 else "output")]
                response.next_seq = offset
            elif cmd.kind == "search":
                rows = await self.runtime.machine._session_search.native(
                    lambda: dsh_search.search(self.runtime, cmd.query, response))
                if rows is None:
                    raise DshError("search_disabled", "设备处于节省内存模式，仅可搜索会话信息。")
                response.items = rows
            elif cmd.kind == "references":
                # Session references are cold reads. File completions use the
                # session's native resolver and its own cwd boundary.
                sessions = {s["sessionId"]: s for s in await self.client.list_sessions()}
                row = sessions.get(native)
                if not row or not row.get("agentAvailable"):
                    raise DshError("references_cold", "此会话尚未运行；可直接输入 @路径，发送时由 DSH 解析。")
                values = await asyncio.gather(
                    self.client.rpc("fileReferences/list", {"agentId": native, "query": cmd.query}),
                    self.client.rpc("sessionReferenceResolver/candidates", {"agentId": native, "query": cmd.query}),
                    return_exceptions=True)
                failures = []
                for index, value in enumerate(values):
                    if isinstance(value, Exception):
                        failures.append(str(value))
                        continue
                    for row in value[:40]:
                        if index == 0:
                            path = row["path"]
                            response.items.append(DshItem(id="file-" + str(len(response.items)), title=path[:2048],
                                path=path, state=row["kind"], mention=path_mention(path, row["kind"] == "directory")))
                        else:
                            if (row["sessionId"] not in sessions or sessions[row["sessionId"]].get("origin") in ("side", "subagent")
                                    or wire_session_id(row["sessionId"]) in self.runtime.sidechats.check()):
                                continue
                            response.items.append(DshItem(id=row["sessionId"], title=row["label"][:2048],
                                sid=wire_session_id(row["sessionId"]), detail=row.get("cwd", "")[:4096],
                                state="session", mention=row["mention"]))
                if failures:
                    response.error = "部分引用来源不可用；可重试。" if response.items else "引用暂不可用，请检查 DSH 的引用插件。"
            elif cmd.kind == "subagents":
                parent = cmd.target_sid or cmd.sid
                if parent != cmd.sid:
                    await self.descendant(cmd.sid, parent)
                result = await self.client.list_subagents(parent)
                modern = await self.client.host_version() in MODERN_DSH_VERSIONS
                generation = self.client.generation if modern and cmd.query == "team" else None
                can_address = modern or bool(result.get("parentAvailable"))
                response.items = [DshItem(id=row["id"], sid=wire_session_id(row["id"]) if row.get("mode") in {"one-shot", "continuable"} else None,
                    title=str(row.get("label") or row["id"])[:2048],
                    data=dsh_team.child_model(row, generation) if generation else None,
                    state=row.get("activity", row.get("reason", "unavailable")),
                    mode=row.get("mode") if row.get("mode") in {"one-shot", "continuable"} else None, has_children=bool(row.get("hasChildren")),
                    controllable=can_address and row.get("available", not modern) is True and row.get("mode") == "continuable",
                    detail="外部代理；结果返回父会话，不支持查看原生过程或追加消息。" if row.get("mode") not in {"one-shot", "continuable"}
                        else "无法确认子代理归属，当前仅可查看" if row.get("available", not modern) is not True
                        else "父会话未运行，当前仅可查看" if not can_address else "")
                    for row in result.get("entries", [])[:256]]
                if generation and parent == cmd.sid:
                    # The board shares the 256-item envelope, never a child slot.
                    offset = cmd.before_seq or 0
                    if not offset and (team := dsh_team.board(result, generation)):
                        response.items.insert(0, team)
                    if len(response.items) > 256:
                        response.has_more, response.next_seq = True, 255
                    response.items = response.items[offset:offset + 256]
            elif cmd.kind in {"conversation", "deliverables"}:
                target = cmd.target_sid or cmd.sid
                if cmd.search_match and (not cmd.query or cmd.kind != "conversation" or cmd.before_seq is not None):
                    raise ValueError
                if target != cmd.sid or cmd.search_match:
                    # Search readers may address ordinary sessions returned by
                    # the device catalog. No read promotes them into Agents.
                    catalog = await self.client.list_sessions()
                    forbidden = {"side", "subagent"} if cmd.query else {"side"}
                    if (native_session_id(target) not in {s["sessionId"] for s in catalog if s.get("origin") not in forbidden}
                            or target in self.runtime.sidechats.check()):
                        raise DshError("not_found", "会话不在当前设备的目录中。")
                snapshot = await self.client.history_snapshot(target, before_seq=cmd.before_seq,
                    max_messages=40, query=cmd.query or None, deliverables=cmd.kind == "deliverables",
                    **({"search_match": cmd.search_match} if cmd.search_match else {}))
                records = snapshot["records"]
                if cmd.kind == "deliverables":
                    response.items = [DshItem(id=str(index), title=os.path.basename(row["path"]),
                        path=row["path"], detail=row.get("label", "")[:4096])
                        for index, row in enumerate(snapshot.get("deliverables", [])[:256])]
                else:
                    for record in records:
                        event = record["event"]
                        data = event.get("data", {})
                        if isinstance(event.get("surfaceOp"), dict):
                            continue
                        hit = cmd.search_match and snapshot.get("matchSeq") == event["seq"]
                        if event["type"] not in {"user/message", "assistant/message"} and not (hit and event["type"] == "tool/call"):
                            continue
                        message = data.get("message", data)
                        if event["type"] == "user/message" and message.get("source", data.get("source", {})).get("kind") != "user":
                            continue
                        if hit:
                            excerpt = snapshot.get("excerpt")
                            highlight = dsh_search.excerpt(excerpt) if excerpt else {}
                            if highlight.get("match") != cmd.search_match:
                                raise DshError("search_match_changed", "搜索结果已变化，请重新搜索。")
                            response.items.append(DshItem(id=f"match-{event['seq']}", title="搜索命中",
                                detail=excerpt["snippet"], data=highlight, state="match"))
                        blocks = message.get("content", [])
                        if event["type"] == "assistant/message":
                            cards = snapshot.get("projections", {}).get("values", {}).get("actionCards") or {}
                            blocks = card_answer(data, cards.get("proposals", {})) or blocks
                        value = text_content(blocks)
                        if value:
                            response.items.append(DshItem(id=str(event["seq"]), title="你" if event["type"] == "user/message" else "DSH",
                                detail=value[:65536], state="message"))
                    if cmd.search_match and not any(item.state == "match" for item in response.items):
                        response.items = []
                        raise DshError("search_match_changed", "搜索结果已变化，请重新搜索。")
                    response.has_more = bool(snapshot.get("hasMore"))
                    response.next_seq = records[0]["event"]["seq"] if records and response.has_more else None
            elif cmd.kind == "diagnostics" and cmd.query.startswith("{"):
                if await self.watch.request(cmd, json.loads(cmd.query)):
                    return
            elif cmd.kind == "diagnostics" and cmd.query == "session-activity":
                response.items = await self.activity.read(cmd, response)
            elif cmd.kind == "diagnostics":
                snapshot = await self.client.history_snapshot(cmd.sid, max_messages=1)
                values = snapshot.get("projections", {}).get("values", {})
                version = (await self.client.metadata(cmd.sid))["version"]
                response.items = [DshItem(id="connection", title="本机连接", detail="已连接 · 原生控制接口", state="active"),
                    DshItem(id="version", title="DSH 版本", detail=version or "无法读取实际版本",
                            state="active" if version in SUPPORTED_DSH_VERSIONS else "unknown"),
                    DshItem(id="adapter", title="适配版本", detail=" / ".join(SUPPORTED_DSH_VERSIONS)),
                    DshItem(id="preset", title="当前预设", detail=str(values.get("agentPreset") or "未提供"))]
                inventory = await self.client.rpc("pluginInventory/list")
                for row in inventory.get("entries", [])[:200]:
                    # Do not forward plugin configuration, expressions, auth,
                    # or raw failure chains, only public inventory metadata.
                    response.items.append(DshItem(id=str(row["entryId"])[:256], title=str(row["moduleName"])[:2048],
                        state=str(row.get("fiberPhase") or "inactive"), detail="已启用" if row.get("enabled") else "未启用"))
                for preset in inventory.get("agentPresets", [])[:30]:
                    response.items.append(DshItem(id="preset-" + preset["id"], title=str(preset.get("name") or preset["id"])[:2048],
                        state="failed" if preset.get("broken") else "active", detail="预设配置不可用" if preset.get("broken") else "预设可用"))
        except TimeoutError:
            response.error, response.available = "读取 DSH 数据超时，请稍后重试。", False
        except DshError as exc:
            response.error, response.available = str(exc)[:512], False
        except (KeyError, TypeError, AttributeError, RecursionError, ValueError):
            response.error, response.available = "DSH 返回的数据不完整，请重试。", False
        if cmd.search_match and not response.available:
            response.items.clear()
        await self.runtime.machine.transport.send(response)
        return response

    async def control(self, cmd):
        result = DshCommandResult(sid=cmd.sid, to=cmd.client_id, request_id=cmd.cmd_id, status="success")
        try:
            if cmd.kind == "terminal":
                result.text = await self.terminals.control(cmd)
            elif cmd.kind == "manage":
                result.text = await dsh_management.manage(self.runtime, cmd)
            elif cmd.kind == "job_stop":
                value = await self.client.rpc("job/kill", {"request": {"sessionId": native_session_id(cmd.sid), "jobId": cmd.value}})
                if value.get("outcome") not in {"requested", "already-finished"}:
                    raise DshError("unknown_job_result", "停止结果未确认，请刷新任务状态。", outcome_unknown=True)
                result.text = "已请求停止任务" if value["outcome"] == "requested" else "任务已结束"
            else:
                rows = await self.client.rpc("pluginManager/listPlugins")
                row = next((row for row in rows if row["entryId"] == cmd.value), None)
                if row is None or row.get("readOnlyReason"):
                    raise DshError("plugin_read_only", "原生运行时不允许修改这个插件。")
                value = await self.client.rpc("pluginManager/setPluginEnabled", {"id": cmd.value, "enabled": cmd.kind == "plugin_enable"})
                state = value.get("application")
                messages = {"applied": "插件设置已生效", "restart-required": "设置已保存，将在 DSH 下次启动后生效", "overridden": "设置已保存，但当前被其他原生配置覆盖", "failed": "插件设置未能生效，请检查原生插件管理器", "cancelled": "操作已取消"}
                if state not in messages:
                    raise DshError("plugin_result_unknown", "插件设置结果未确认，请刷新。", outcome_unknown=True)
                result.text = messages[state]
                if state in {"failed", "cancelled"}:
                    result.status = "error"
        except DshError as exc:
            result.status = "unknown" if exc.outcome_unknown else "error"
            result.text = str(exc)
        except (KeyError, TypeError, AttributeError, ValueError, RuntimeError, OSError, IndexError, OverflowError):
            result.status = "unknown"
            result.text = "DSH 操作结果未确认，请刷新核实。"
        await self.runtime.machine.transport.send(result)
        return result

    async def descendant(self, ancestor: str, child: str, *, rows=None):
        if rows is None:
            rows = {s["sessionId"]: s for s in await self.client.list_sessions()}
        cursor = native_session_id(child)
        for _ in range(32):
            row = rows.get(cursor, {})
            if row.get("origin") != "subagent" or not row.get("parentSessionId"):
                break
            cursor = row["parentSessionId"]
            if cursor == native_session_id(ancestor):
                return
        raise DshError("unauthorized", "该子代理不属于当前会话。")

    async def act(self, cmd):
        result = DshCommandResult(sid=cmd.sid, to=cmd.client_id, request_id=cmd.cmd_id, status="success")
        try:
            await self.runtime.ensure_unarchived(cmd.sid)
            await self.runtime.ensure_unarchived(cmd.target_sid)
            catalog = await self.client.list_subagents(cmd.sid)
            child = next((x for x in catalog.get("entries", []) if x["id"] == native_session_id(cmd.target_sid)), None)
            if not child or child.get("mode") != "continuable":
                raise DshError("not_resumable", "该子代理当前只支持查看。")
            modern = await self.client.host_version() in MODERN_DSH_VERSIONS
            address = {"childSessionId": native_session_id(cmd.target_sid)}
            if modern:
                # interruptByUser no longer asks the Host to check the parent.
                if child.get("available") is not True:
                    raise DshError("unauthorized", "无法确认子代理归属，请刷新后再试。")
            else:
                address.update(parentSessionId=native_session_id(cmd.sid), mode="continuable")
            if cmd.action == "stop":
                endpoint = "subagents/interruptByUser" if modern else "subagents/interruptByParent"
                receipt = await self.client.rpc(endpoint, address)
                if not isinstance(receipt, dict) or receipt.get("accepted") is not True:
                    raise DshError("invalid_receipt", "停止请求的结果尚未确认，请刷新后检查。", outcome_unknown=True)
                result.text = "已请求停止子代理"
            else:
                if not cmd.prompt.strip():
                    raise DshError("invalid_prompt", "请输入要发送给子代理的内容。")
                receipt = await self.client.rpc("subagents/prompt", {"request": {**address, "requestId": cmd.cmd_id,
                    "delivery": cmd.action, "content": [{"type": "text", "text": cmd.prompt}]}})
                if not isinstance(receipt, dict) or not isinstance(receipt.get("messageId"), str):
                    raise DshError("invalid_receipt", "消息提交结果尚未确认，请刷新后检查。", outcome_unknown=True)
                result.text = "已引导子代理" if cmd.action == "steer" else "已加入子代理队列"
        except DshError as exc:
            result.status = "unknown" if exc.outcome_unknown else "error"
            result.text = str(exc)[:512]
        except (KeyError, TypeError, ValueError):
            result.status, result.text = "error", "DSH 返回的数据不完整，请刷新后重试。"
        await self.runtime.machine.transport.send(result)
        return result

    async def download(self, cmd):
        response = DshDownloadChunk(sid=cmd.sid, to=cmd.client_id, request_id=cmd.cmd_id, offset=cmd.offset)
        owner = (cmd.sid, cmd.client_id)
        if cmd.cancel:
            pending = self.inflight.get(cmd.export_id)
            if pending and pending[:2] == owner:
                pending[2].cancel()
            row = self.exports.get(cmd.export_id)
            if row and row[:2] == owner:
                self.remove(cmd.export_id)
            response.done = True
            await self.runtime.machine.transport.send(response)
            return response
        self.inflight[cmd.cmd_id] = (*owner, asyncio.current_task())
        try:
            async with self.export_lock:
                if self.closed:
                    raise DshError("closed", "连接已关闭，请重新导出。")
                self.expire()
                key = cmd.export_id
                if not key:
                    if cmd.offset or len(self.exports) >= 2:
                        raise DshError("export_busy", "已有导出正在下载，请完成或取消后重试。")
                    fd, filename = tempfile.mkstemp(prefix="cc-remote-dsh-export-", suffix=".zip")
                    os.close(fd)
                    try:
                        size = await self.client.export_session(cmd.sid, filename, EXPORT_LIMIT)
                    except BaseException:
                        Path(filename).unlink(missing_ok=True)
                        raise
                    key = cmd.cmd_id
                    self.exports[key] = (cmd.sid, cmd.client_id, filename, size, time.monotonic())
                    if self.cleanup is None or self.cleanup.done():
                        self.cleanup = asyncio.create_task(self.clean_expired())
                row = self.exports.get(key)
                if not row or row[:2] != (cmd.sid, cmd.client_id):
                    raise DshError("export_expired", "导出已失效，请重新导出。")
                if cmd.offset > row[3] or cmd.offset % CHUNK_SIZE:
                    raise DshError("export_offset", "下载位置无效，请重新导出。")
                with open(row[2], "rb") as source:
                    source.seek(cmd.offset)
                    chunk = source.read(CHUNK_SIZE)
                self.exports[key] = (*row[:4], time.monotonic())
                response.export_id, response.total = key, row[3]
                response.data = base64.b64encode(chunk).decode("ascii")
                response.done = cmd.offset + len(chunk) >= row[3]
                # Keep the session protected between pulls. A completed file
                # stays available for retries until the normal cache expiry.
                if response.done:
                    self.downloading.discard(key)
                else:
                    self.downloading.add(key)
        except DshError as exc:
            response.error = str(exc)[:512]
        except OSError:
            response.error = "无法读取导出文件，请重试。"
        except asyncio.CancelledError:
            response.error = "导出已取消"
        finally:
            self.inflight.pop(cmd.cmd_id, None)
        await self.runtime.machine.transport.send(response)
        return response

    def remove(self, key):
        self.downloading.discard(key)
        row = self.exports.pop(key, None)
        if row:
            Path(row[2]).unlink(missing_ok=True)

    def expire(self):
        for key, row in list(self.exports.items()):
            if time.monotonic() - row[4] > 300:
                self.remove(key)

    async def clean_expired(self):
        while self.exports:
            await asyncio.sleep(30)
            self.expire()

    async def close(self):
        self.closed = True
        await self.watch.close()
        await self.activity.close()
        await self.terminals.close()
        tasks = [entry[2] for entry in self.inflight.values()]
        if self.cleanup is not None:
            tasks.append(self.cleanup)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for key in list(self.exports):
            self.remove(key)


def path_mention(path: str, directory: bool = False) -> str | None:
    # Match the official file-reference grammar; quotes/control characters
    # cannot be escaped by that grammar and must not become selectable tokens.
    if any(ord(c) < 32 or 127 <= ord(c) <= 159 or c == '"' for c in path):
        return None
    value = path.rstrip("/") + "/" if directory else path
    if any(c.isspace() for c in value):
        return '@"' + value + ('' if directory else '"')
    return '@' + value
