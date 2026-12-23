"""Bound the public part of Codex's opaque web-search extension records."""
from __future__ import annotations

from itertools import islice
import json
from urllib.parse import urlsplit


def web_item(item: dict) -> bool:
    return item.get("type") in ("webSearch", "WebSearch") or (
        item.get("type") == "Extension" and item.get("kind") == "web.search"
    )


def _web_url(raw: object) -> str | None:
    if not isinstance(raw, str) or not raw or len(raw) > 4096:
        return None
    if any(c.isspace() or not c.isprintable() or c == "\\" for c in raw):
        return None
    try:
        parts = urlsplit(raw)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or parts.password is not None):
            return None
        _ = parts.port
    except ValueError:
        return None
    return raw


def web_input(item: dict) -> dict:
    data = {}
    if isinstance(item.get("query"), str):
        data["query"] = item["query"]
    action = item.get("action")
    if not isinstance(action, dict):
        return data
    kind = action.get("type")
    if kind in ("search", "openPage", "findInPage", "other"):
        fields = {"type": kind}
        if kind == "search":
            if "query" in action and (isinstance(action["query"], str) or action["query"] is None):
                fields["query"] = action.get("query")
            queries = action.get("queries")
            if isinstance(queries, list):
                fields["queries"] = [q for q in queries[:32] if isinstance(q, str)]
        else:
            if url := _web_url(action.get("url")):
                fields["url"] = url
            if kind == "findInPage" and isinstance(action.get("pattern"), str):
                fields["pattern"] = action["pattern"]
        data["action"] = fields
    return data


def web_results(item: dict, limit: int) -> tuple[str, bool]:
    """Keep whole rows inside the tool budget. Never forward snippets or extension metadata."""
    results = item.get("results")
    if not isinstance(results, list):
        return "", False
    remaining = min(limit, 64 * 1024) - 2
    rows: list[str] = []
    seen: set[str] = set()
    truncated = len(results) > 256
    for row in islice(results, 256):
        if not isinstance(row, dict) or row.get("type") not in (None, "text_result"):
            continue
        title = row.get("title")
        url = _web_url(row.get("url"))
        if not url or url in seen or not isinstance(title, str) or not title[:512].strip():
            continue
        title = title[:512].strip().encode("utf-8", errors="replace").decode()
        line = json.dumps({"title": title, "url": url},
                          ensure_ascii=False, separators=(",", ":"))
        size = len(line.encode("utf-8")) + bool(rows)
        if size > remaining or len(rows) >= 64:
            truncated = True
            break
        remaining -= size
        rows.append(line)
        seen.add(url)
    return ("[" + ",".join(rows) + "]" if rows else ""), truncated
