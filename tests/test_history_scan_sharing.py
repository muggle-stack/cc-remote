"""Concurrent viewers of one transcript share a single pass."""
import json
import threading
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
