"""The replay ring keeps serialized frames for high volume events."""
from cc_remote.protocol import (
    Delta, StateEvent, ToolResult, ToolUse, UserMsg,
)
from cc_remote.wrapper.ringbuffer import RingBuffer


def _mixed_events():
    sid = "0" * 36
    yield UserMsg(msg_id="user-1", prompt="看一下日志", seq=1, sid=sid)
    yield StateEvent(state="running", seq=2, sid=sid)
    yield Delta(message_id="msg-1", turn_id="user-1", text="好的，", seq=3, sid=sid)
    yield ToolUse(tool_use_id="tool-1", message_id="msg-1", tool="Bash",
                  input={"command": "ls", "n": [1, 2.5, None]}, seq=4, sid=sid)
    yield ToolResult(tool_use_id="tool-1", content="行 output\n" * 2000,
                     is_error=False, seq=5, sid=sid)
    yield Delta(message_id="msg-2", turn_id="user-1", text="done", seq=6, sid=sid)


def test_packed_ring_replays_the_same_frames_byte_for_byte():
    events = list(_mixed_events())
    sent = [event.model_dump_json() for event in events]
    ring = RingBuffer(100, 1024 * 1024)
    for event in events:
        ring.append(event)

    assert [m.model_dump_json() for _, m in ring._buf] == sent
    replayed = ring.replay_from(0, cc_session_id="s", state="idle")[1:-1]
    assert [m.model_dump_json() for m in replayed] == sent
    assert [type(m) for m in replayed] == [type(m) for m in events]
    current = ring.current_turn_replay(message_id="user-1")[1:-1]
    assert [m.model_dump_json() for m in current] == sent
    assert ring.latest_state() == "running"
    assert ring.latest_tail_text() == "好的，done"


def test_packed_ring_keeps_the_wire_byte_budget_and_shrinks_large_frames():
    ring = RingBuffer(100, 40_000)
    results = [ToolResult(tool_use_id=f"tool-{i}", content="x" * 15_000,
                          is_error=False, seq=i) for i in range(1, 5)]
    for result in results:
        ring.append(result)

    # Budget is counted on wire bytes, not on the compressed copy.
    assert [seq for seq, _ in ring._buf] == [3, 4]
    assert ring._bytes == sum(len(r.model_dump_json().encode()) for r in results[2:])
    assert sum(len(item.data) for _, _, item in ring._items) < 2_000
