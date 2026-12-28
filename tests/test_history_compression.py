"""Cached history payloads are stored compressed."""
import sqlite3
from cc_remote.wrapper import history_store


def test_history_payloads_are_stored_compressed_and_old_rows_still_read(tmp_path):
    path = tmp_path / "history-index.sqlite3"
    transcript = tmp_path / "s.jsonl"
    transcript.write_text("{}\n")
    source = history_store.HistorySourceFingerprint.capture(transcript)
    store = history_store.HistoryIndexStore(tmp_path)
    events = [{"type": "delta", "message_id": "m", "text": "重复的内容 " * 500}]
    store.put_agent_detail("session", source, "run", events)

    with sqlite3.connect(path) as db:
        stored, size = db.execute(
            "SELECT payload_json, payload_bytes FROM history_agent_details").fetchone()
    assert stored[:1] == b"x" and len(stored) < size // 4
    assert size == len(history_store._plain(stored))  # budgets count JSON bytes
    assert store.get_agent_detail("session", source, "run") == tuple(events)

    # A row written by the previous release is compressed once on upgrade.
    with sqlite3.connect(path) as db:
        db.execute("UPDATE history_agent_details SET payload_json=?",
                   (history_store._plain(stored),))
        db.execute("PRAGMA user_version=72")
    assert history_store.HistoryIndexStore(tmp_path).get_agent_detail(
        "session", source, "run") == tuple(events)
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT payload_json FROM history_agent_details").fetchone()[0][:1] == b"x"
