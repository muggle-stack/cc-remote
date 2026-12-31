"""Native DSH search. Stream one bounded page, revalidate a hit before opening it."""
import asyncio
from contextlib import aclosing
import hashlib
import json

from cc_remote.protocol import DshItem
from cc_remote.wrapper.dsh_client import DSH_040_VERSION, DshError, native_side_ids, wire_session_id


def excerpt(row):
    field, text = row["field"], row["snippet"]
    if field not in {"title", "prompt", "response", "thinking", "tool-call"} or len(text) > 65536:
        raise ValueError
    end, size = 0, len(text.encode("utf-16-le")) // 2
    spans = []
    for hit in row["highlights"]:
        start, stop = hit["start"], hit["end"]
        if type(start) is not int or type(stop) is not int or not end <= start < stop <= size:
            raise ValueError
        spans.append([start, stop])
        end = stop
    data = {"field": field, "highlights": spans}
    # The global stream exposes no seq. Never send the snippet back through a
    # URL or guess the seq by taking the highest ranked hit across all fields.
    if field != "title":
        key = text.encode() + json.dumps(spans, separators=(",", ":")).encode()
        data["match"] = f"{field}:{hashlib.sha256(key).hexdigest()}"
    return data


async def search(runtime, query, response):
    client = runtime.client
    modern = await client.host_version() == DSH_040_VERSION
    generation = client.generation
    sessions = await client.list_sessions()
    private = native_side_ids(sessions)
    visible = {s["sessionId"]: s for s in sessions if s.get("origin") not in ("side", "subagent")
               and s["sessionId"] not in private}
    rows = []

    def collect(batch):
        hidden = runtime.sidechats.check()
        for row in batch:
            if len(rows) >= 21:
                break
            key = row["sessionId"]
            if key in visible and wire_session_id(key) not in hidden:
                rows.append(row)

    request = {"request": {"query": query}}
    if modern:
        # The default native window ends at 20 *before* our visibility check.
        # Ask for one bounded expanded window, keeping only 20 plus a sentinel.
        request["request"]["expanded"] = True
        done = None
        async with asyncio.timeout(8), aclosing(client.stream("session/searchStream", request)) as stream:
            async for frame in stream:
                if frame["type"] == "done":
                    done = frame
                    break
                if frame["type"] != "matches":
                    raise ValueError
                collect(frame["items"])
        if done is None:
            raise DshError("search_incomplete", "DSH 搜索中断，请重试。")
        if done["available"] is not True:
            raise DshError("search_unavailable", "DSH 全文索引未启用。")
        if done["complete"] is not True:
            response.error = "DSH 索引暂不完整，仅显示已索引的匹配项。"
    else:
        result = await client.rpc("session/search", request)
        collect(result["items"])
    if not generation or generation != client.generation:
        raise DshError("search_incomplete", "DSH 连接已变化，请重新搜索。")
    # Local side-chat ownership can change while the stream is open. Native
    # hasMore is not evidence of an additional visible match.
    hidden = runtime.sidechats.check()
    rows = [row for row in rows if wire_session_id(row["sessionId"]) not in hidden]
    response.has_more = len(rows) > 20
    items = []
    for row in rows[:20]:
        key = row["sessionId"]
        title = visible[key].get("projections", {}).get("values", {}).get("title") or row.get("title") or key
        items.append(DshItem(id=key, sid=wire_session_id(key), title=str(title)[:2048],
                             detail=row.get("snippet", "")[:65536], data=excerpt(row) if modern else None))
    return items
