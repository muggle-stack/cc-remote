"""A large transcript's subagent scan survives restarts and is not duplicated."""

import json
import threading

from cc_remote.wrapper import history_scan_cache
from cc_remote.wrapper.history_scan_cache import IncrementalJsonlProjection


def _lines(stream):
    yield from iter(stream.readline, "")


def _scan(projection, path, seen):
    def update(state, row, index):
        seen.append(row["n"])
        state["rows"].append(row["n"])

    return projection.read(path, lambda: {"rows": []}, update, _lines)


def _write(path, numbers, mode="w"):
    with open(path, mode) as stream:
        stream.writelines(json.dumps({"n": n}) + "\n" for n in numbers)


def _projection(directory):
    projection = IncrementalJsonlProjection()
    projection.directory = directory
    return projection


def test_restart_reads_only_appended_rows(monkeypatch, tmp_path):
    monkeypatch.setattr(history_scan_cache, "_CHECKPOINT_MIN_BYTES", 1)
    path, seen = tmp_path / "s.jsonl", []
    _write(path, range(3))
    assert _scan(_projection(tmp_path / "scans"), path, seen) == {"rows": [0, 1, 2]}

    seen.clear()
    assert _scan(_projection(tmp_path / "scans"), path, seen) == {"rows": [0, 1, 2]}
    assert seen == []

    _write(path, [3], "a")
    assert _scan(_projection(tmp_path / "scans"), path, seen) == {"rows": [0, 1, 2, 3]}
    assert seen == [3]


def test_rewritten_or_damaged_checkpoints_are_ignored(monkeypatch, tmp_path):
    monkeypatch.setattr(history_scan_cache, "_CHECKPOINT_MIN_BYTES", 1)
    path, seen = tmp_path / "s.jsonl", []
    _write(path, range(3))
    _scan(_projection(tmp_path / "scans"), path, seen)

    _write(path, range(5, 10))
    assert _scan(_projection(tmp_path / "scans"), path, seen) == {"rows": list(range(5, 10))}

    next((tmp_path / "scans").iterdir()).write_text("{broken")
    assert _scan(_projection(tmp_path / "scans"), path, seen) == {"rows": list(range(5, 10))}


def test_small_transcripts_are_not_checkpointed(tmp_path):
    path = tmp_path / "s.jsonl"
    _write(path, range(3))
    _scan(_projection(tmp_path / "scans"), path, [])
    assert not (tmp_path / "scans").exists()


def test_concurrent_readers_share_one_pass(tmp_path):
    path, seen = tmp_path / "s.jsonl", []
    _write(path, range(2000))
    projection = IncrementalJsonlProjection()
    threads = [threading.Thread(target=_scan, args=(projection, path, seen)) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert seen == list(range(2000))
