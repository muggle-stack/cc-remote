"""Native web search replay with no network or model calls."""
import json

import pytest

from cc_remote.protocol import ToolResult, ToolUse
from cc_remote.wrapper.codex_stream import (
    CodexStreamTranslator, _history_visible_process_stamp, codex_translate_history,
)


def _item(**changes):
    return {
        "id": "web-1", "type": "webSearch", "query": "first ...",
        "action": {"type": "search", "query": None, "queries": ["first query", "second query"]},
        "results": [
            {"type": "text_result", "title": "Manual", "url": "https://docs.example.org/manual",
             "domain": "spoof.example", "ref_id": "private", "snippet": "private"},
            {"type": "text_result", "title": "Other", "url": "https://example.org/other"},
        ],
        **changes,
    }


def _complete(item, limit=65536):
    return CodexStreamTranslator(limit).feed({"method": "item/completed", "params": {"item": item}})


def _history(tmp_path, records):
    path = tmp_path / "rollout.jsonl"
    rows = [{"type": "event_msg", "payload": {"type": "user_message", "message": "Help"}}]
    rows.extend({"type": kind, "payload": payload} for kind, payload in records)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return codex_translate_history(str(path), 65536)[0]


@pytest.mark.parametrize("action", [
    {"type": "search", "query": None, "queries": ["first query", "second query"]},
    {"type": "openPage", "url": "https://docs.example.org/manual"},
    {"type": "findInPage", "pattern": "setup", "url": "https://docs.example.org/manual"},
])
def test_late_web_action_matches_native_history(tmp_path, action):
    stream = CodexStreamTranslator(65536)
    started = stream.feed({"method": "item/started", "params": {
        "item": {"id": "web-1", "type": "webSearch", "query": "", "action": None}}})
    first = next(e for e in started if isinstance(e, ToolUse))
    item = _item(action=action)
    completed = stream.feed({"method": "item/completed", "params": {"item": item}})
    native = {"type": "item_completed", "item": {**item, "type": "Extension", "kind": "web.search"}}
    for events in (completed, _complete(item), _history(tmp_path, [("event_msg", native)])):
        use, = [e for e in events if isinstance(e, ToolUse)]
        result, = [e for e in events if isinstance(e, ToolResult)]
        assert use.category == "web_search" and use.input["action"] == action
        assert use.tool_use_id == first.tool_use_id == result.tool_use_id
        assert not result.is_error and not result.truncated
        assert json.loads(result.content) == [
            {"title": link["title"], "url": link["url"]} for link in item["results"]]
        assert "private" not in use.model_dump_json() + result.content
    assert completed[0].message_id == first.message_id
    assert _history_visible_process_stamp(json.dumps({"type": "event_msg", "payload": native}).encode())[0]


def test_old_web_receipt_and_extension_share_one_result(tmp_path):
    native = {"type": "item_completed", "item": _item(type="Extension", kind="web.search")}
    legacy = {"type": "web_search_end", "call_id": "web-1", "query": "old"}
    unrelated = {"type": "item_completed", "item": _item(type="Extension", kind="unrelated", id="no")}
    response = {"type": "web_search_call", "id": "web-1", "query": "old"}
    for order in ((native, legacy), (legacy, native)):
        records = [("event_msg", p) for p in (*order, unrelated)]
        events = _history(tmp_path, [*records, ("response_item", response)])
        use, = [e for e in events if isinstance(e, ToolUse)]
        result, = [e for e in events if isinstance(e, ToolResult)]
        assert len(json.loads(result.content)) == 2
        assert use.input["action"]["queries"] == ["first query", "second query"]


def test_response_only_search_and_failed_status(tmp_path):
    item = _item(type="web_search_call", status="failed")
    row = {"type": "response_item", "payload": item}
    assert _history_visible_process_stamp(json.dumps(row).encode())[0]
    for events in (_history(tmp_path, [("response_item", item)]), _complete(_item(status="failed"))):
        result, = [e for e in events if isinstance(e, ToolResult)]
        assert result.is_error and result.status == "failed"


def test_web_results_are_bounded_and_only_include_http_links():
    item = _item()
    for url in ("javascript:alert(1)", "https://a:b@secret.test", "http://bad:99999/a",
                "https://bad\nurl/", "file:///tmp/private", "https://example.org/@x\\bad"):
        item["results"].append({"title": "private", "url": url})
    item["results"].extend([item["results"][0], {"type": "unrecognized", "title": "private",
                            "url": "https://private.example"}, None])
    result = next(e for e in _complete(item) if isinstance(e, ToolResult))
    assert "private" not in result.content and len(json.loads(result.content)) == 2
    result = next(e for e in _complete(item, 72) if isinstance(e, ToolResult))
    assert result.truncated and len(result.content.encode()) <= 72
    assert len(json.loads(result.content)) == 1
