"""Redacted DSH MCP management. Config, credentials and native logs stay local."""
import re
from urllib.parse import urlsplit

from cc_remote.protocol import DshItem
from cc_remote.wrapper.dsh_client import DshError
from cc_remote.wrapper.dsh_watch import current_host, first


def server_items(watch, frame):
    try:
        return _server_items(watch, frame)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise DshError("invalid_server", "DSH 服务器列表格式无效，请检查配置。") from None


def _server_items(watch, frame):
    if watch == "mcp":
        states = {"closed", "waiting-credentials", "waiting-authorization", "connecting",
                  "connected", "reconnecting", "failed", "disabled"}
        return [DshItem(id=r["name"], title=r["name"], controllable=r.get("configured") is True,
                state=r["status"]["state"] if r["status"]["state"] in states else "unknown")
                for r in frame[:200]]
    if frame.get("available") is not True:
        raise DshError("unsupported", "请在 DSH 中启用连接器插件。")
    items = [DshItem(id="revision", state="revision", data={"revision": frame["revision"]})]
    for row in frame["servers"][:200]:
        config = row.get("raw")
        items.append(DshItem(id=row["id"], title=row["name"],
            controllable=isinstance(config, dict), state=row["state"] if row["state"] in {"on", "off"} else "failed"))
    return items


def draft(body):
    name = body.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
        raise DshError("invalid_name", "请用字母、数字、短横线或下划线命名。")
    value = dict(name=name, transport=body.get("transport"), url="", headers=[], command="",
                 args=[], env=[], cwd="", auth="none", token="", clientId="", scope="")
    if value["transport"] == "streamable-http":
        url = body.get("url")
        try:
            parsed = urlsplit(url)
            if (not isinstance(url, str) or len(url) > 2048 or not parsed.hostname or parsed.username is not None
                    or parsed.port == 0 or parsed.netloc.endswith(":") or not url.isprintable()
                    or parsed.password is not None or parsed.query or parsed.fragment or "\\" in url
                    or any(c.isspace() for c in url) or not (parsed.scheme == "https" or (
                        parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "::1", "localhost"}))):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise DshError("invalid_url", "请输入不含凭据和查询参数的 HTTPS 或本机 HTTP 地址。") from None
        return dict(value, url=url)
    command, args = body.get("command"), body.get("args", [])
    if (value["transport"] != "stdio" or not isinstance(command, str) or not command.strip()
            or not isinstance(args, list) or len(args) > 64
            or not all(isinstance(s, str) and len(s) <= 2048 and not any(ch in s for ch in "\0\r\n") for s in [command, *args])):
        raise DshError("invalid_server", "请检查启动命令和参数。")
    return dict(value, command=command, args=args)


async def imports(client):
    await current_host(client)
    sources = await client.rpc("connectors/scanImports")
    rows = []
    for source in sources:
        if source["state"] != "read":
            continue
        for row in source["servers"]:
            # Never expose the command, headers, project path or environment.
            rows.append(DshItem(id=row["id"], title=row["name"], state=source["kind"],
                controllable=not row.get("blocked"), data={"digest": row["digest"],
                "disabled": row.get("disabled") is True, "generation": client.generation}))
    return rows[:200]


async def manage(client, body):
    action = body["action"]
    if action not in ("mcp_add", "mcp_toggle", "mcp_probe", "mcp_restart", "mcp_import"):
        raise DshError("unsupported", "此操作不可用。")
    generation = await current_host(client)
    if action == "mcp_import":
        choices = body.get("picks")
        if not isinstance(choices, list) or not 1 <= len(choices) <= 64 or generation != body.get("generation"):
            raise DshError("invalid_selection", "请重新扫描并勾选服务器。")
        available = {r.id: r.data["digest"] for r in await imports(client) if r.controllable}
        seen = set()
        for pick in choices:
            if (not isinstance(pick, dict) or set(pick) != {"id", "digest"} or not isinstance(pick["id"], str)
                    or not pick["digest"] or available.get(pick["id"]) != pick["digest"] or pick["id"] in seen):
                raise DshError("changed", "导入来源已变化，请重新扫描。")
            seen.add(pick["id"])
        result = await client.rpc("connectors/importServers", {"picks": choices}, generation=generation)
        if len(result) != len(choices) or {r["id"] for r in result} != seen:
            raise DshError("unknown", "导入结果不完整，请刷新核对。", outcome_unknown=True)
        count = sum(r["status"] == "imported" for r in result)
        if count != len(choices):
            raise DshError("partial", f"已导入 {count} 个，另有 {len(choices)-count} 个跳过或失败。")
        return f"已导入 {count} 个 MCP 服务器"
    if action in {"mcp_add", "mcp_toggle"}:
        rows = server_items("connectors", await first(client, "connectors/watchServers"))
        revision = rows[0].data["revision"]
        if not revision or body.get("revision") != revision:
            raise DshError("changed", "服务器配置已变化，请刷新。")
        if action == "mcp_add":
            await client.rpc("connectors/saveServer", {"draft": draft(body), "revision": revision},
                             generation=generation)
            return "已添加 MCP 服务器"
        row = next((r for r in rows[1:] if r.id == body.get("id")), None)
        enabled = body.get("enabled")
        if not row or not row.controllable or type(enabled) is not bool or (row.state == "off") != enabled:
            raise DshError("changed", "当前服务器不可切换，请刷新。")
        await client.rpc("connectors/setServerEnabled", {"id": row.id, "enabled": enabled,
                         "revision": revision}, generation=generation)
        return "已启用服务器" if enabled else "已停用服务器"
    name = body.get("name")
    rows = server_items("mcp", await first(client, "mcpManager/watch"))
    if not any(r.id == name and r.controllable for r in rows):
        raise DshError("changed", "服务器已变更，请刷新。")
    if action == "mcp_restart":
        await client.rpc("mcpManager/restart", {"name": name}, generation=generation)
        return "已请求重启此 MCP 服务器"
    result = await client.rpc("mcpManager/probe", {"name": name}, generation=generation)
    if not result.get("closeConfirmed") or result.get("cleanupError"):
        raise DshError("probe", "检测后的连接清理未确认，请在 DSH 中查看。")
    if result.get("ok") is not True:
        raise DshError("probe", "获取工具列表失败。" if result.get("stage") == "list" else "连接检测失败。")
    count = len(result["toolNames"])
    return f"连接正常，发现 {count}{'+' if result.get('truncated') else ''} 个工具"
