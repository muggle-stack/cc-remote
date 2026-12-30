"""Zero-token coverage for the read-only Claude Agent projection."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from claude_agent_sdk.types import (
    AssistantMessage,
    StreamEvent,
    SystemMessage,
    TaskNotificationMessage,
    TaskProgressMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from cc_remote.protocol import BackgroundProcessSync, StopBackgroundAgent
from cc_remote.wrapper import claude_agents as agent_module
from cc_remote.wrapper.claude_agents import (
    _MAX_AGENT_SOURCE_BYTES,
    _MAX_AGENT_TOOL_OWNERS,
    AgentSourceTooLarge,
    ClaudeAgentRegistry,
    SourceAgentLocation,
    resolve_source_agent,
    translate_source_agent,
)
from cc_remote.wrapper.stream import public_agent_run_id
from tests.test_multisession import _mk_ctx, _mk_machine


def _assistant(content, *, parent=None):
    return AssistantMessage(
        content=content,
        model="claude-test",
        parent_tool_use_id=parent,
    )


def test_stop_only_the_live_native_child_and_keep_its_own_clock(monkeypatch):
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("session", "session")
        machine.sessions[ctx.key] = ctx
        stopped = []

        async def stop(task_id):
            stopped.append(task_id)

        ctx.sdk = SimpleNamespace(observe_goal_message=lambda *_: (False, None), stop_task=stop)
        ctx.claude_agents = ClaudeAgentRegistry(64000)
        monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: None)

        async def receive(message):
            await machine._on_claude_background_message(ctx, message, "turn")

        for child in ("one", "two"):
            await receive(TaskStartedMessage(
                subtype="task_started", data={}, task_id="private-" + child, description="Read",
                task_type="local_agent", uuid="started", session_id=ctx.key, tool_use_id=child))
        await receive(TaskProgressMessage(
            subtype="task_progress", data={}, task_id="private-one", description="Running",
            uuid="progress", session_id=ctx.key, usage={"duration_ms": 3700000}, tool_use_id="one"))
        key = public_agent_run_id("one")
        item = ctx.claude_background_processes[key]
        assert item.stop_id and item.updated_at - item.started_at >= 3699
        assert "private-one" not in item.model_dump_json()
        cmd = StopBackgroundAgent(sid=ctx.key, cmd_id="stop", client_id="web",
                                  run_id=key, stop_id=item.stop_id)
        for patch in ({"sid": "missing"}, {"run_id": "private-one"}, {"stop_id": "stale"},
                      {"run_id": public_agent_run_id("two")}):
            result = await machine._handle_stop_background_agent(cmd.model_copy(update=patch))
            assert result.code == "agent_not_running" and result.to == "web"
        assert not stopped
        assert await machine._handle_stop_background_agent(cmd) is None
        assert stopped == ["private-one"]
        assert ctx.state == "idle" and len(ctx.claude_background_processes) == 2
        await receive(TaskUpdatedMessage(subtype="task_updated", data={}, task_id="private-one",
                                         patch={}, status="killed", session_id=ctx.key))
        assert list(ctx.claude_background_processes) == [public_agent_run_id("two")]
        assert (await machine._handle_stop_background_agent(cmd)).code == "agent_not_running"
        assert stopped == ["private-one"]

    asyncio.run(run())


def test_agent_partial_output_is_live_coalesced_and_not_duplicated(monkeypatch):
    registry = ClaudeAgentRegistry(64 * 1024)
    tick = [10.0]
    monkeypatch.setattr(agent_module.time, "monotonic", lambda: tick[0])

    def delta(text):
        return registry.route(StreamEvent(
            uuid="child-message", session_id="session",
            parent_tool_use_id="root-agent", event={
                "type": "content_block_delta", "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
        ))

    first = delta("First ")
    assert any(event.get("text") == "First " for event in first.events)
    tick[0] += 0.01
    assert delta("second ").events == ()
    tick[0] += 0.01
    assert delta("third ").events == ()
    tick[0] += 0.2
    spaced = delta("fourth ")
    assert [event["text"] for event in spaced.events
            if event["type"] == "delta"] == ["second third fourth "]
    tick[0] += 0.01
    assert delta("last").events == ()
    assembled = registry.route(_assistant(
        [TextBlock(text="First second third fourth last")], parent="root-agent"))
    assert [event["text"] for event in assembled.events
            if event["type"] == "delta"] == ["last"]
    run = registry.snapshot(public_agent_run_id("root-agent"))
    assert "".join(event["text"] for event in run.events
                   if event["type"] == "delta") == "First second third fourth last"
    assert run.pending_stream_events == []


def test_registry_separates_root_and_nested_agent_messages():
    registry = ClaudeAgentRegistry(64 * 1024)
    root = registry.route(_assistant([ToolUseBlock(
        id="root-agent",
        name="Agent",
        input={
            "description": "审查后端",
            "subagent_type": "reviewer",
            "prompt": "PRIVATE ROOT PROMPT",
        },
    )]))
    assert root.target == "main"
    root_run_id = public_agent_run_id("root-agent")
    assert registry.snapshot(root_run_id).title == "审查后端"

    completed = registry.route(UserMessage(
        content=[ToolResultBlock(
            tool_use_id="root-agent", content="done", is_error=False)],
        tool_use_result={"agentId": "private-agent-id", "status": "completed"},
    ))
    assert registry.snapshot(root_run_id).status == "succeeded"
    assert completed.touched_run_ids == (root_run_id,)

    detail = registry.route(_assistant([
        TextBlock(text="正在检查"),
        ToolUseBlock(
            id="nested-agent",
            name="Agent",
            input={
                "description": "检查测试",
                "subagent_type": "tester",
                "prompt": "PRIVATE NESTED PROMPT",
            },
        ),
    ], parent="root-agent"))
    assert detail.target == "detail"
    assert detail.run_id == root_run_id
    wire = json.dumps(detail.events, ensure_ascii=False)
    assert "正在检查" in wire
    assert "PRIVATE ROOT PROMPT" not in wire
    assert "PRIVATE NESTED PROMPT" not in wire

    nested_run = registry.snapshot(public_agent_run_id("nested-agent"))
    assert nested_run is not None
    assert nested_run.parent_run_id == root_run_id

    nested_completed = registry.route(UserMessage(
        content=[ToolResultBlock(
            tool_use_id="nested-agent", content="done", is_error=False)],
        tool_use_result={"agentId": "private-nested-id", "status": "completed"},
        parent_tool_use_id="root-agent",
    ))
    assert nested_run.status == "succeeded"
    assert nested_run.run_id in nested_completed.touched_run_ids


def test_parallel_agent_lifecycle_statuses_remain_isolated():
    registry = ClaudeAgentRegistry(64 * 1024)
    registry.route(_assistant([
        ToolUseBlock(id="agent-a", name="Agent", input={"description": "A"}),
        ToolUseBlock(id="agent-b", name="Agent", input={"description": "B"}),
    ]))
    registry.route(TaskStartedMessage(
        subtype="task_started", data={}, task_id="task-a",
        description="A", uuid="a", session_id="session",
        tool_use_id="agent-a", task_type="agent",
    ))
    registry.route(TaskStartedMessage(
        subtype="task_started", data={}, task_id="task-b",
        description="B", uuid="b", session_id="session",
        tool_use_id="agent-b", task_type="agent",
    ))
    update = registry.route(TaskUpdatedMessage(
        subtype="task_updated", data={}, task_id="task-a",
        patch={}, status="completed", session_id="session", uuid="ua",
    ))

    assert public_agent_run_id("agent-a") in update.touched_run_ids
    assert registry.snapshot(public_agent_run_id("agent-a")).status == "succeeded"
    assert registry.snapshot(public_agent_run_id("agent-b")).status == "running"


def test_local_background_bash_never_creates_clickable_agent_run():
    registry = ClaudeAgentRegistry(64 * 1024)
    registry.route(_assistant([ToolUseBlock(
        id="background-bash",
        name="Bash",
        input={"command": "make check", "run_in_background": True},
    )]))

    routed = registry.route(TaskStartedMessage(
        subtype="task_started", data={}, task_id="bash-task",
        description="Run checks", uuid="bash-start", session_id="session",
        tool_use_id="background-bash", task_type="local_bash",
    ))

    assert routed.target == "main"
    assert routed.touched_run_ids == ()
    assert registry.runs == {}

    explicit_agent = registry.route(TaskStartedMessage(
        subtype="task_started", data={}, task_id="agent-task",
        description="Review", uuid="agent-start", session_id="session",
        tool_use_id="unseen-agent-tool", task_type="local_agent",
    ))
    assert explicit_agent.touched_run_ids == (
        public_agent_run_id("unseen-agent-tool"),)


@pytest.mark.parametrize("binding", ["launch_result", "task_started", "task_id_only"])
def test_background_task_opens_the_registered_agent(binding, monkeypatch):
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("session", "session")
        ctx.sdk = SimpleNamespace(observe_goal_message=lambda *_: (False, None))
        machine.sessions[ctx.key] = ctx
        ctx.claude_agents = ClaudeAgentRegistry(64 * 1024)
        monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: None)
        level = SystemMessage(subtype="background_tasks_changed", data={"tasks": [
            {"task_id": "native-agent", "task_type": "local_agent", "description": "Read"},
            {"task_id": "native-command", "task_type": "local_bash", "description": "Bash"},
        ]})

        async def receive(message):
            await machine._on_claude_background_message(ctx, message, "turn")

        await receive(level)
        assert ctx.claude_background_processes["native-agent"].kind == "task"
        await receive(_assistant([ToolUseBlock(
            id="launcher", name="Agent", input={"description": "Review"},
        )]))
        run_id = public_agent_run_id("launcher")
        if binding != "task_started":
            await receive(UserMessage(
                content=[ToolResultBlock(
                    tool_use_id="launcher", content="Started", is_error=False)],
                tool_use_result={"agentId": "native-agent", "isAsync": True},
            ))
            assert set(ctx.claude_background_processes) == {run_id, "native-command"}
        if binding == "launch_result":
            await receive(level)
        else:
            await receive(TaskStartedMessage(
                subtype="task_started", data={}, task_id="native-agent",
                description="Read", task_type="local_agent", uuid="started",
                session_id=ctx.key, tool_use_id="launcher" if binding == "task_started" else None,
            ))
        assert set(ctx.claude_background_processes) == {run_id, "native-command"}
        await receive(level)
        assert set(ctx.claude_background_processes) == {run_id, "native-command"}
        assert ctx.claude_background_processes[run_id].kind == "agent"
        assert ctx.claude_background_processes["native-command"].kind == "task"
        detail = await machine._handle_get_agent_detail(SimpleNamespace(
            session_id=ctx.key, run_id=run_id, request_id="detail", client_id="web",
        ))
        assert detail.status == "running" and detail.error is None

        await receive(TaskUpdatedMessage(
            subtype="task_updated", data={}, task_id="native-agent",
            patch={}, status="completed", session_id=ctx.key,
        ))
        assert set(ctx.claude_background_processes) == {"native-command"}

    asyncio.run(run())


@pytest.mark.parametrize(("native_status", "run_status"), [
    ("completed", "succeeded"),
    ("failed", "failed"),
])
def test_terminal_agent_result_retires_provisional_background_task(
    monkeypatch, native_status, run_status,
):
    async def run():
        machine, transport = _mk_machine()
        ctx = _mk_ctx("session", "session")
        ctx.sdk = SimpleNamespace(observe_goal_message=lambda *_: (False, None))
        machine.sessions[ctx.key] = ctx
        registry = ctx.claude_agents = ClaudeAgentRegistry(64 * 1024)
        monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: None)

        async def receive(message):
            await machine._on_claude_background_message(ctx, message, "turn")

        await receive(_assistant([ToolUseBlock(id="launcher", name="Agent", input={})]))
        await receive(SystemMessage(subtype="background_tasks_changed", data={"tasks": [
            {"task_id": "native-agent", "task_type": "local_agent"},
            {"task_id": "native-command", "task_type": "local_bash"},
        ]}))
        assert ctx.claude_background_processes["native-agent"].kind == "task"

        await receive(UserMessage(
            content=[ToolResultBlock(
                tool_use_id="launcher", content="Finished", is_error=native_status == "failed")],
            tool_use_result={"agentId": "native-agent", "status": native_status},
        ))
        assert registry.snapshot(public_agent_run_id("launcher")).status == run_status
        assert set(ctx.claude_background_processes) == {"native-command"}
        assert ctx.claude_active_tasks == {"native-command"}
        latest = next(event for event in reversed(transport.sent)
                      if isinstance(event, BackgroundProcessSync))
        assert [item.item_id for item in latest.items] == ["native-command"]

    asyncio.run(run())


_QUOTA_TEXT = "You've hit your 5-hour limit · resets 6:20am (UTC)"


def test_child_quota_notice_clears_on_its_own_recovery():
    registry = ClaudeAgentRegistry(64 * 1024)
    for name in ("paused-agent", "other-agent"):
        registry.route(_assistant([ToolUseBlock(id=name, name="Agent", input={})]))
    run = registry.snapshot(public_agent_run_id("paused-agent"))
    warning = AssistantMessage(
        content=[TextBlock(text=_QUOTA_TEXT)], model="<synthetic>",
        parent_tool_use_id="paused-agent", error="rate_limit", stop_reason="end_turn",
    )
    blocked = registry.route(warning)
    [notice] = blocked.events
    assert notice["type"] == "process" and notice["tool"] == "agent_rate_limit"
    assert notice["status"] == "pending" and notice["summary"] == _QUOTA_TEXT
    assert registry.route(warning).events == ()
    registry.route(_assistant([TextBlock(text=_QUOTA_TEXT)], parent="other-agent"))
    assert run.quota_notice == _QUOTA_TEXT
    assert not any(event.get("tool") == "agent_rate_limit"
                   for event in registry.snapshot(public_agent_run_id("other-agent")).events)

    restored = registry.route(_assistant([ToolUseBlock(
        id="read", name="Read", input={"file_path": "/tmp/sample"},
    )], parent="paused-agent"))
    assert restored.events[0]["item_id"] == notice["item_id"]
    assert restored.events[0]["phase"] == "end"
    assert any(event["type"] == "tool_use" for event in restored.events)
    assert run.quota_notice is None
    assert not any(event.get("text") == _QUOTA_TEXT for event in run.events)


def test_agent_detail_returns_current_quota_state_outside_its_history_page(monkeypatch):
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("session", "session")
        machine.sessions[ctx.key] = ctx
        registry = ctx.claude_agents = ClaudeAgentRegistry(64 * 1024)
        monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: None)
        for index in range(2):
            registry.route(AssistantMessage(
                content=[TextBlock(text=f"Earlier output {index}")],
                model="claude-test", parent_tool_use_id="launcher",
                stop_reason="end_turn", uuid=f"earlier-{index}",
            ))
        registry.route(AssistantMessage(
            content=[TextBlock(text=_QUOTA_TEXT)], model="<synthetic>",
            parent_tool_use_id="launcher", error="rate_limit",
        ))
        command = SimpleNamespace(
            session_id=ctx.key, run_id=public_agent_run_id("launcher"),
            request_id="detail", client_id="web", limit=1,
        )
        blocked = await machine._handle_get_agent_detail(command)
        [notice] = [event for event in blocked.events if event.get("tool") == "agent_rate_limit"]
        assert notice["summary"] == _QUOTA_TEXT and notice["phase"] == "snapshot"
        assert blocked.has_more and blocked.oldest_cursor is not None
        older = await machine._handle_get_agent_detail(SimpleNamespace(
            **vars(command), before=blocked.oldest_cursor,
        ))
        assert older.error is None
        assert any(event.get("text") == "Earlier output 0" for event in older.events)
        assert not any(event.get("tool") == "agent_rate_limit" for event in older.events)

        recovery = registry.route(StreamEvent(
            uuid="resumed", session_id=ctx.key, parent_tool_use_id="launcher",
            event={
                "type": "content_block_delta", "index": 0,
                "delta": {"type": "thinking_delta", "thinking": "Working again"},
            },
        ))
        assert recovery.events[0]["phase"] == "end"
        assert recovery.through_seq > blocked.through_seq
        reopened = await machine._handle_get_agent_detail(command)
        assert not any(event.get("tool") == "agent_rate_limit" for event in reopened.events)
        assert any(event.get("text") == "Working again" for event in reopened.events)

    asyncio.run(run())


@pytest.mark.parametrize("resumed", [False, True])
def test_source_agent_quota_notice_only_shows_while_blocked(monkeypatch, resumed):
    location = SourceAgentLocation(
        run_id=public_agent_run_id("launcher"), title="Review", parent_run_id=None,
        status="running", agent_id="native-agent", source_path=None,
    )
    messages = [SimpleNamespace(
        uuid="quota", type="assistant", message={
            "role": "assistant", "model": "<synthetic>", "stop_reason": "end_turn",
            "content": [{"type": "text", "text": _QUOTA_TEXT}],
        },
    )]
    if resumed:
        messages.append(SimpleNamespace(
            uuid="resumed", type="assistant", message={
                "role": "assistant", "model": "claude-test", "stop_reason": "tool_use",
                "content": [{"type": "tool_use", "id": "read", "name": "Read", "input": {}}],
            },
        ))
    monkeypatch.setattr(agent_module, "get_subagent_messages", lambda *_a, **_kw: messages)
    events = translate_source_agent("session", location, None, 64 * 1024).events
    assert not any(event.get("text") == _QUOTA_TEXT for event in events)
    if resumed:
        assert not any(event.get("tool") == "agent_rate_limit" for event in events)
        assert any(event["type"] == "tool_use" for event in events)
    else:
        [notice] = events
        assert notice["status"] == "pending" and notice["summary"] == _QUOTA_TEXT


def test_agent_detail_fails_closed_for_missing_codex_and_work():
    async def run():
        machine, _transport = _mk_machine()
        command = SimpleNamespace(
            session_id="session", run_id="agent-run", request_id="request",
            client_id="browser", revision=None, detail_revision=None,
            before=None, limit=192,
        )

        codex = _mk_ctx("session", "session")
        codex.engine = "codex"
        machine.sessions["session"] = codex
        rejected_codex = await machine._handle_get_agent_detail(command)
        assert rejected_codex.authoritative is False
        assert "尚未生成" in rejected_codex.error

        work = _mk_ctx("session", "session")
        work.engine = "claude"
        work.space = "work"
        machine.sessions["session"] = work
        rejected_work = await machine._handle_get_agent_detail(command)
        assert rejected_work.authoritative is False
        assert "Work" in rejected_work.error

    asyncio.run(run())


def test_agent_tool_owner_index_is_strictly_bounded():
    registry = ClaudeAgentRegistry(64 * 1024)
    run = registry._ensure_run("root-agent")
    for index in range(_MAX_AGENT_TOOL_OWNERS + 17):
        registry._remember_tool_owner(f"tool-{index}", run)
    assert len(registry.tool_owner) == _MAX_AGENT_TOOL_OWNERS
    assert len(run.owned_tool_ids) == _MAX_AGENT_TOOL_OWNERS
    assert "tool-0" not in registry.tool_owner


def test_cold_agent_resolution_reads_sidecars_not_transcript_payloads(
    monkeypatch, tmp_path,
):
    main = tmp_path / "session.jsonl"
    main.write_text("")
    root = tmp_path / "session" / "subagents"
    root.mkdir(parents=True)
    transcript = root / "agent-private-a.jsonl"
    transcript.write_text('{"private":"payload"}\n')
    (root / "agent-private-a.meta.json").write_text(json.dumps({
        "toolUseId": "root-agent",
        "description": "检查边界",
        "spawnDepth": 1,
    }))
    monkeypatch.setattr(agent_module, "transcript_path", lambda _sid: str(main))
    monkeypatch.setattr(
        agent_module,
        "get_subagent_messages",
        lambda *_args, **_kwargs: pytest.fail(
            "identity lookup must not read an Agent transcript"),
    )
    monkeypatch.setattr(
        agent_module, "translate_subagent_history", lambda *_args: [])

    location = resolve_source_agent(
        "session", public_agent_run_id("root-agent"), str(tmp_path))

    assert location is not None
    assert location.agent_id == "private-a"
    assert location.title == "检查边界"
    assert location.source_path == str(transcript)


def test_cold_agent_translation_rejects_unbounded_sdk_read(
    monkeypatch, tmp_path,
):
    transcript = tmp_path / "agent-private.jsonl"
    with transcript.open("wb") as target:
        target.truncate(_MAX_AGENT_SOURCE_BYTES + 1)
    location = SourceAgentLocation(
        run_id=public_agent_run_id("root-agent"),
        title="大代理",
        parent_run_id=None,
        status="succeeded",
        agent_id="private",
        source_path=str(transcript),
    )
    monkeypatch.setattr(
        agent_module,
        "get_subagent_messages",
        lambda *_args, **_kwargs: pytest.fail(
            "oversized transcript must fail before the SDK whole-file read"),
    )

    with pytest.raises(AgentSourceTooLarge):
        translate_source_agent("session", location, str(tmp_path), 64 * 1024)


def test_agent_detail_distinguishes_nested_agent_from_background_bash(
    monkeypatch,
):
    location = SourceAgentLocation(
        run_id=public_agent_run_id("root-agent"),
        title="根代理",
        parent_run_id=None,
        status="succeeded",
        agent_id="private-root",
        source_path=None,
    )
    background_notification = """<task-notification>
<task-id>bash-task</task-id>
<tool-use-id>background-bash</tool-use-id>
<status>completed</status>
<summary>checks passed</summary>
</task-notification>"""
    nested_notification = """<task-notification>
<task-id>nested-task</task-id>
<tool-use-id>nested-agent</tool-use-id>
<status>completed</status>
<summary>review passed</summary>
</task-notification>"""
    messages = [
        SimpleNamespace(
            uuid="tools", type="assistant", message={
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "background-bash",
                     "name": "Bash", "input": {
                         "command": "make check", "run_in_background": True,
                     }},
                    {"type": "tool_use", "id": "nested-agent",
                     "name": "Agent", "input": {
                         "description": "Review", "subagent_type": "reviewer",
                         "prompt": "PRIVATE NESTED PROMPT",
                     }},
                ],
            },
        ),
        SimpleNamespace(
            uuid="bash-notification", type="user",
            message={"role": "user", "content": background_notification},
        ),
        SimpleNamespace(
            uuid="agent-notification", type="user",
            message={"role": "user", "content": nested_notification},
        ),
    ]
    monkeypatch.setattr(
        agent_module, "get_subagent_messages",
        lambda *_args, **_kwargs: messages,
    )

    detail = translate_source_agent(
        "session", location, "/tmp/project", 64 * 1024)
    processes = {
        event["item_id"]: event
        for event in detail.events if event["type"] == "process"
    }

    assert processes["bash-task"]["kind"] == "task"
    assert processes["bash-task"]["parent_id"] == "background-bash"
    nested_run_id = public_agent_run_id("nested-agent")
    assert processes[nested_run_id]["kind"] == "agent"
    assert processes[nested_run_id]["parent_id"] == "nested-agent"
    assert "PRIVATE NESTED PROMPT" not in json.dumps(
        detail.events, ensure_ascii=False)


@pytest.mark.parametrize("sidecar", ["present", "missing", "symlink"])
def test_agent_resumed_after_restart_keeps_its_original_card(tmp_path, monkeypatch, sidecar):
    async def run():
        machine, _transport = _mk_machine()
        ctx = _mk_ctx("session", "session")
        ctx.sdk = SimpleNamespace(observe_goal_message=lambda *_: (False, None))
        machine.sessions[ctx.key] = ctx
        main = tmp_path / "session.jsonl"
        monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: str(main))
        # A new wrapper process: nothing has been observed for this session.
        ctx.claude_agents = None
        machine._configure_claude_sdk_callbacks(ctx, ctx.sdk)
        child = tmp_path / "session" / "subagents" / "agent-native.jsonl"
        child.parent.mkdir(parents=True)
        child.write_text(json.dumps({
            "type": "assistant", "agentId": "native", "sessionId": "session",
            "isSidechain": True, "uuid": "reply", "effort": "high",
            "message": {"model": "claude-test"},
        }) + "\n")
        meta = child.with_suffix(".meta.json")
        target = tmp_path / "elsewhere.json" if sidecar == "symlink" else meta
        if sidecar != "missing":
            target.write_text(json.dumps({"toolUseId": "launcher"}))
        if sidecar == "symlink":
            meta.symlink_to(target)

        async def receive(message):
            await machine._on_claude_background_message(ctx, message, "turn")

        await receive(TaskStartedMessage(
            subtype="task_started", data={}, task_id="native",
            description="Review", task_type="local_agent", uuid="started",
            session_id=ctx.key, tool_use_id="send-message",
        ))
        await receive(AssistantMessage(
            content=[TextBlock(text="Continuing")], model="claude-test",
            parent_tool_use_id="launcher", stop_reason="end_turn", uuid="reply",
        ))
        original, resumed = map(public_agent_run_id, ("launcher", "send-message"))
        if sidecar != "present":
            assert set(ctx.claude_background_processes) == {resumed}
            return
        assert set(ctx.claude_background_processes) == {original}
        assert set(ctx.claude_agents.runs) == {original}
        settings = await machine._handle_get_agent_settings(SimpleNamespace(
            session_id=ctx.key, client_id="web", request_id="settings",
            owner_id=None, route_id=None, run_ids=[original],
        ))
        assert settings.items[original].model_dump() == {
            "model": "claude-test", "effort": "high"}
        detail = await machine._handle_get_agent_detail(SimpleNamespace(
            session_id=ctx.key, run_id=original, request_id="detail", client_id="web",
        ))
        assert detail.status == "running" and detail.title == "Review"
        assert any(event.get("text") == "Continuing" for event in detail.events)

        # The resumed run also settles by the SendMessage call id.
        await receive(TaskNotificationMessage(
            subtype="task_notification", data={}, task_id="native", status="completed",
            output_file="", summary="Done", uuid="done", session_id=ctx.key,
            tool_use_id="send-message",
        ))
        assert not ctx.claude_background_processes
        assert ctx.claude_agents.snapshot(original).status == "succeeded"

    asyncio.run(run())


def test_live_agent_cursors_freeze_an_append_only_prefix(monkeypatch):
    async def check():
        machine, _ = _mk_machine()
        ctx = _mk_ctx("session", "session")
        machine.sessions[ctx.key] = ctx
        registry = ctx.claude_agents = ClaudeAgentRegistry(64000)
        monkeypatch.setattr(machine, "_claude_transcript_path", lambda *_a, **_kw: None)
        run = registry._ensure_run("launch")
        def tool(i):
            return {"type": "tool_use", "tool_use_id": str(i), "tool": "mock", "input": {}}
        run.append([tool(i) for i in range(193)])
        cmd = SimpleNamespace(session_id=ctx.key, run_id=run.run_id, request_id="r", client_id="web", limit=192)
        page = await machine._handle_get_agent_detail(cmd)
        assert page.events[0]["agent_step"] == 2
        cmd.before, cmd.detail_revision = page.oldest_cursor, page.detail_revision
        run.append([tool(193)])
        first = await machine._handle_get_agent_detail(cmd)
        assert first.authoritative and not first.has_more and first.has_newer
        assert [e["agent_step"] for e in first.events] == [1]
        cmd.before = first.newer_cursor
        tail = await machine._handle_get_agent_detail(cmd)
        assert tail.events == page.events
        run.revision_epoch += 1
        assert not (await machine._handle_get_agent_detail(cmd)).authoritative
    asyncio.run(check())
