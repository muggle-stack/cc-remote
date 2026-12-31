"""DSH workspace navigation, scoped file search and confirmed idle-session batches."""
import asyncio
import hashlib
import json
from pathlib import Path, PurePosixPath

from cc_remote.protocol import DshItem
from cc_remote.wrapper.dsh_client import DSH_040_VERSION, DshError, MODERN_DSH_VERSIONS, native_session_id, native_side_ids, wire_session_id
from cc_remote.wrapper.dsh_watch import current_host, first


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def idle(runtime, row, *, locked=None):
    ctx = runtime.machine.sessions.get(wire_session_id(row["sessionId"]))
    return row.get("running") is False and (not ctx or (
        ctx.engine == "dsh" and ctx.state == "idle" and (ctx is locked or not ctx.query_lock.locked())
        and not ctx.queued_queries and not ctx.pending_asks))


async def catalog(runtime, generation):
    client = runtime.client
    snapshot = await first(client, "workspace/follow")
    if snapshot.get("type") != "baseline":
        raise DshError("workspace", "未收到完整工作区列表。")
    baseline = snapshot["value"]
    rows = await client.list_sessions()
    if client.generation != generation:
        raise DshError("workspace", "连接已变化，请刷新工作区。")
    private = native_side_ids(rows)
    hidden = runtime.sidechats.check()
    archived = set(baseline["archivedSessionIds"])
    visible = {r["sessionId"]: r for r in rows if r.get("origin") not in {"side", "subagent"}
        and r["sessionId"] not in private and wire_session_id(r["sessionId"]) not in hidden}
    result = []
    for ws in baseline["items"]:
        members = [visible[k] for k in ws["sessionIds"] if k in visible and k not in archived]
        if ws["sessionIds"] and not any(k in visible for k in ws["sessionIds"]):
            continue
        eligible = [r["sessionId"] for r in members if idle(runtime, r)]
        result.append((ws, members, eligible))
    return result


async def unavailable_roots(client, generation, rows):
    # Only check main directories in the filtered Host catalog. Never probe
    # additional directories, paths or execution hosts supplied by a browser.
    paths = dict.fromkeys(w["path"] for w, _, _ in rows[:256] if Path(w["path"]).is_absolute())
    if not paths or not generation:
        return set()
    resources = [{"kind": "dir", "path": path} for path in paths]
    try:
        async with asyncio.timeout(2):
            reply = await client.rpc("workspace/checkResources", {"request": {"resources": resources}},
                                     generation=generation)
    except (DshError, TimeoutError):
        # This check is advisory. Keep the existing Host validation on write.
        reply = None
    if generation != client.generation:
        raise DshError("workspace_stale", "工作区连接已变化，请刷新。")
    missing = reply.get("unavailable") if isinstance(reply, dict) else None
    if not isinstance(missing, list):
        return set()
    return {r["path"] for r in missing if isinstance(r, dict) and r.get("kind") == "dir"
            and isinstance(r.get("path"), str) and r["path"] in paths}


async def choices(runtime):
    if await runtime.client.host_version() != DSH_040_VERSION:
        return []
    generation = runtime.client.generation
    rows = await catalog(runtime, generation)
    missing = await unavailable_roots(runtime.client, generation, rows)
    home = str(Path.home().resolve())
    return [DshItem(id=w["workspaceId"], title=(w["title"] or w["path"])[:2048],
                    detail=w["path"], data={"home": w["path"] == home, "unavailable": w["path"] in missing})
            for w, _, _ in rows[:256]]


async def read(runtime, sid):
    generation = await current_host(runtime.client)
    rows = await catalog(runtime, generation)
    schedule_target = await runtime.client.host_version() == DSH_040_VERSION
    missing = await unavailable_roots(runtime.client, generation, rows) if schedule_target else set()
    order = digest([w["workspaceId"] for w, _, _ in rows])
    return [DshItem(id=w["workspaceId"], title=w["title"] or w["path"], detail=w["path"], state="workspace",
            data={"generation": generation, "order": order, "count": len(members), "scheduleTarget": schedule_target,
                  "unavailable": w["path"] in missing, "current": native_session_id(sid) in w["sessionIds"],
                  "eligible": len(eligible), "includes_current": native_session_id(sid) in eligible,
                  "revision": digest(eligible)})
            for w, members, eligible in rows[:256]]


async def destination(runtime, cwd, workspace_id=None):
    # The Host only accounts sessions created with workspaceId. A plain cwd
    # remains ungrouped. Do not create or migrate anything implicitly.
    client = runtime.client
    version = await client.host_version()
    if workspace_id is not None and version != DSH_040_VERSION:
        raise DshError("unsupported", "当前 DSH 不支持指定工作区。")
    if version in MODERN_DSH_VERSIONS:
        generation = client.generation
        try:
            workspaces = await catalog(runtime, generation)
        except (DshError, TimeoutError):
            if version == DSH_040_VERSION:
                raise
            return {"cwd": cwd}
        try:
            directory = Path(cwd).resolve()
            matches = []
            for workspace, _, _ in workspaces:
                path, key = Path(workspace["path"]), workspace["workspaceId"]
                if not path.is_absolute() or not isinstance(key, str) or not key:
                    raise ValueError
                if path.resolve() == directory:
                    matches.append(key)
        except (KeyError, TypeError, ValueError, RuntimeError, OSError):
            raise DshError("workspace", "未收到有效的工作区列表，请刷新后重试。") from None
        if workspace_id is not None:
            if workspace_id not in matches:
                raise DshError("workspace_stale", "工作区或主目录已变化，请重新选择。")
        elif version == DSH_040_VERSION and len(matches) > 1:
            raise DshError("ambiguous_workspace", "该目录属于多个 DSH 工作区，请指定工作区。")
        if workspace_id is not None or len(matches) == 1:
            selected = workspace_id or matches[0]
            if version == DSH_040_VERSION:
                rows = [row for row in workspaces if row[0]["workspaceId"] == selected]
                if await unavailable_roots(client, generation, rows):
                    raise DshError("workspace_directory", "DSH 无法访问工作区主目录，请检查目录或选择其他工作区。")
            return {"workspaceId": selected}
    return {"cwd": cwd}


async def manage(runtime, sid, body):
    client = runtime.client
    generation = await current_host(client)
    async with runtime.features.workspace_lock:
        if body["action"] == "workspace_add":
            native = native_session_id(sid)
            directory = next((r.get("cwd") for r in await client.list_sessions() if r["sessionId"] == native), None)
            if not directory or not Path(directory).is_absolute() or not Path(directory).is_dir():
                raise DshError("invalid_cwd", "当前会话目录不存在。")
            result = await client.rpc("workspace/create", {"request": {"path": directory}}, generation=generation)
            return "已添加当前目录，新会话将归入该工作区。" if result["created"] else "当前目录已是 DSH 工作区。"
        rows = await catalog(runtime, generation)
        ids = [ws["workspaceId"] for ws, _, _ in rows]
        target = body.get("id")
        if (body.get("generation") != generation or target not in ids
                or body.get("order") != digest(ids) or len(ids) > 256):
            raise DshError("workspace_stale", "工作区列表已变化，请刷新。")
        index = ids.index(target)
        if body["action"] == "workspace_move":
            step = body.get("step")
            if type(step) is not int or step not in (-1, 1) or not 0 <= index + step < len(ids):
                raise DshError("bad_order", "请选择相邻工作区。")
            ids.pop(index)
            dest = index + step
            request = {"workspaceId": target}
            if dest < len(ids):
                request["beforeWorkspaceId"] = ids[dest]
            ids.insert(dest, target)
            value = await client.rpc("workspace/insertBefore", {"request": request}, generation=generation)
            if [k for k in value["workspaceIds"] if k in ids] != ids:
                raise runtime.uncertain_mutation()
            await runtime.invalidate()
            return "DSH 工作区顺序已更新"
        _, _, eligible = rows[index]
        if not eligible or body.get("revision") != digest(eligible) or body.get("confirm") is not True:
            raise DshError("workspace_stale", "可归档会话已变化，请重新确认。")
        # The global archive-all operation can include unseen sessions. Submit only
        # individually confirmed IDs and never authorize stopping running work.
        count = 0
        try:
            for session in eligible:
                sid_key = wire_session_id(session)
                ctx = runtime.machine.sessions.get(sid_key)
                # A cold session must stay cold until the archive completes.
                # Its first query acquires context_lock to create its context.
                lock = ctx.query_lock if ctx else runtime.context_lock
                if lock.locked():
                    continue
                async with lock:
                    latest = next((r for r in await client.list_sessions() if r["sessionId"] == session), None)
                    if (runtime.machine.sessions.get(sid_key) is not ctx or not latest
                            or not idle(runtime, latest, locked=ctx) or session in runtime.archived):
                        continue
                    result = await client.rpc("workspace/archiveSession",
                        {"request": {"sessionId": session, "stopActivity": False}}, generation=generation)
                    runtime.archived = set(result["archivedSessionIds"])
                    if session not in runtime.archived:
                        raise runtime.uncertain_mutation()
                    count += 1
        except DshError as exc:
            raise DshError("archive_partial", f"已确认归档 {count} 个会话，后续操作已停止，请刷新核对。",
                           outcome_unknown=exc.outcome_unknown) from None
        finally:
            await runtime.invalidate()
        return f"已归档 {count} 个会话，跳过 {len(eligible) - count} 个"


def relative_file(path):
    return (isinstance(path, str) and 0 < len(path) <= 4096 and not PurePosixPath(path).is_absolute()
            and ".." not in PurePosixPath(path).parts and "\\" not in path and "\0" not in path)


async def search(client, sid, query):
    generation = await current_host(client)
    text = query.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > 200:
        raise DshError("bad_search", "请输入文件名或相对路径。")
    native = native_session_id(sid)
    args = {"workspaceFileScopeId": native}
    if await client.host_version() == DSH_040_VERSION:
        args["location"] = {"path": str(await session_root(client, sid))}
    result = await client.rpc("workspaceFiles/search", {**args, "request": {
        "query": text.strip(), "excludedPaths": [], "includeHidden": False, "respectGitignore": True}},
        generation=generation)
    rows = [DshItem(id=digest(row["path"]), title=PurePosixPath(row["path"]).name,
                    path=row["path"], state="file") for row in result["matches"][:128]
            if row["type"] == "file" and relative_file(row["path"])]
    if result.get("truncated") or result.get("incomplete") or len(result["matches"]) > 128:
        rows.append(DshItem(id="partial", title="仅显示部分匹配项，请缩小搜索范围。", state="partial"))
    return rows


async def watch_path(client, sid, query):
    path = query.get("path")
    if not relative_file(path):
        raise ValueError
    # The native watcher itself permits absolute paths outside the workspace.
    # Restrict the remote UI to a resolved regular file under this session root.
    generation = await current_host(client)
    root = await session_root(client, sid)
    resolved = (root / path).resolve()
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError
    location = ({"location": {"path": str(resolved)}} if await client.host_version() == DSH_040_VERSION
                else {"path": path})
    args = {"workspaceFileScopeId": native_session_id(sid), **location}
    stat = await client.rpc("workspaceFiles/stat", args, generation=generation)
    absolute = Path(stat["absolutePath"])
    if not absolute.is_absolute() or absolute.resolve() != resolved or not resolved.is_file():
        raise ValueError
    return args


async def session_root(client, sid):
    root = (await client.history_baseline(sid))["values"].get("workingDirectory")
    if not root:
        native = native_session_id(sid)
        root = next((r.get("cwd") for r in await client.list_sessions() if r["sessionId"] == native), None)
    if not root or not Path(root).is_absolute():
        raise ValueError
    return Path(root).resolve()
