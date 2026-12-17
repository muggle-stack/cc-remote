import { useEffect, useReducer, useRef, useState } from "react";
import { Composer } from "../../src/components/Composer";
import { ChatView } from "../../src/components/ChatView";
import BackgroundTaskControl from "../../src/components/BackgroundTaskControl";
import { ComposerDraftStore } from "../../src/composer-drafts";
import { createRuntime, initialState, reduce, type AppState } from "../../src/reducer";
import { PROTOCOL_VERSION, type ServerEvent } from "../../src/protocol";
import { useMobileViewport } from "../../src/use-mobile-viewport";

function event(sid: string, payload: Record<string, unknown>): ServerEvent {
  return { v: PROTOCOL_VERSION, ts: Date.now() / 1000, sid, ...payload } as ServerEvent;
}

function initial(engine: "claude" | "codex"): AppState {
  let state: AppState = { ...initialState, runtimes: {} };
  for (const sid of ["background-a", "background-b"]) {
    state.runtimes[sid] = createRuntime();
    for (const payload of [
      { type: "user_msg", msg_id: "parent", prompt: "检查构建进度和板载温度" },
      { type: "state", state: "running" },
      { type: "process", item_id: "build", kind: "task", phase: "start", status: "running",
        turn_id: "parent", title: "检查构建进度和板载温度", command: "make verify",
        background: true, ts: Date.now() / 1000 - 154 },
      { type: "process", item_id: "agent", kind: "agent", phase: "start", status: "running",
        turn_id: "parent", title: "核对构建产物", summary: "后台检查仍在继续", background: true },
      { type: "assistant_msg_start", message_id: "answer", turn_id: "parent", channel: "final" },
      { type: "delta", message_id: "answer", turn_id: "parent", channel: "final",
        text: "构建还在后台运行，我会在完成后继续核对结果。" },
      { type: "assistant_msg_end", message_id: "answer", turn_id: "parent", channel: "final" },
    ]) {
      if (engine === "codex" && payload.type === "process") continue;
      if (location.search.includes("busy-codex") && payload.channel === "final") continue;
      state = reduce(state, { type: "event", event: event(sid, payload) });
    }
    if (engine === "codex") state = reduce(state, { type: "event", event: event(sid, {
      type: "background_process_sync", items: [{
        item_id: "build", kind: "task", status: "running", title: "检查构建进度和板载温度",
        summary: "后台执行中", started_at: Date.now() / 1000 - 154,
      }],
    }) });
  }
  return state;
}

export function BackgroundTasksFixture() {
  useMobileViewport();
  const engine = new URLSearchParams(location.search).get("engine") === "codex" ? "codex" : "claude";
  const [state, dispatch] = useReducer(reduce, engine, initial);
  const [sid, setSid] = useState("background-a");
  const [opened, setOpened] = useState("");
  const [restoredDetail, setRestoredDetail] = useState(false);
  const compact = new URLSearchParams(location.search).has("compact");
  const agentReturns = new URLSearchParams(location.search).has("agent-returns");
  const drafts = useRef(new ComposerDraftStore());
  const runtime = state.runtimes[sid];
  useEffect(() => {
    document.documentElement.dataset.engine = engine;
    document.documentElement.dataset.theme = new URLSearchParams(location.search).get("theme") ?? "dark";
  }, [engine]);
  const emit = (payload: Record<string, unknown>) => dispatch({ type: "event", event: event(sid, payload) });
  const complete = (itemId: string, kind: "task" | "agent") => emit({
    type: "process", item_id: itemId, kind, phase: "end", status: "succeeded",
    turn_id: "parent", title: itemId === "build" ? "检查构建进度和板载温度" : "核对构建产物",
    summary: "任务已完成", background: true,
  });
  return <main className="pane" style={{ height: "100dvh", display: "flex", flexDirection: "column" }}>
    <div data-testid="background-test-actions" style={{ flex: "none", display: "flex", flexWrap: "wrap", gap: 12 }}>
      <button onClick={() => {
        emit({ type: "turn_end", turn_id: "parent",
          result: { subtype: "success", duration_ms: 12000, is_error: false } });
        emit({ type: "state", state: "idle" });
      }}>回复结束</button>
      <button onClick={() => complete("build", "task")}>构建完成</button>
      <button onClick={() => complete("agent", "agent")}>代理完成</button>
      {location.search.includes("busy-codex") && <>
        <button onClick={() => emit({ type: "process", item_id: "work", kind: "command",
          phase: "start", status: "running", turn_id: "parent", title: "运行检查",
          ts: Date.now() / 1000 - 120 })}>开始检查</button>
        <button onClick={() => emit({ type: "process", item_id: "busy-result", kind: "task",
          phase: "end", status: "succeeded", turn_id: "parent", title: "检查已返回",
          server: "cc_remote_tasks", tool: "task_result", detail: "Checks passed" })}>收到结果</button>
      </>}
      {agentReturns && <>
        <button onClick={() => emit({ type: "process", item_id: "return-child", kind: "agent",
          phase: "end", status: "succeeded", turn_id: "parent", title: "核对构建产物",
          server: "cc_remote", tool: "agent_return", background: true,
          input: { agent_run_id: "native-child" } })}>代理回执</button>
        <button onClick={() => {
          if (engine === "codex") emit({ type: "process", item_id: "native-callback", kind: "task",
            phase: "end", status: "succeeded", turn_id: "parent", title: "后台消息",
            server: "cc_remote_tasks", tool: "task_result" });
          emit({ type: "assistant_msg_start", message_id: "agent-continued", turn_id: "parent", channel: "final", background: true });
          emit({ type: "delta", message_id: "agent-continued", turn_id: "parent", channel: "final", background: true,
            text: "已核对后台代理的审查结果。" });
          emit({ type: "assistant_msg_end", message_id: "agent-continued", turn_id: "parent", channel: "final", background: true });
        }}>后台继续</button>
      </>}
      {engine === "codex" && <button onClick={() => {
        emit({ type: "background_process_sync", items: [] });
        emit({ type: "turn_binding", msg_id: "callback-turn", turn_id: "callback-turn" });
        emit({ type: "state", state: "running", msg_id: "callback-turn" });
        emit({ type: "process", item_id: "native-receipt", kind: "task", phase: "end",
          status: "succeeded", turn_id: "callback-turn", title: "检查构建进度和板载温度",
          server: "cc_remote_tasks", tool: "task_result", summary: "任务已完成", detail: "Build passed" });
        emit({ type: "assistant_msg_start", message_id: "continued", turn_id: "callback-turn", channel: "final" });
        emit({ type: "delta", message_id: "continued", turn_id: "callback-turn", channel: "final", text: "已收到构建结果，验证通过。" });
        emit({ type: "assistant_msg_end", message_id: "continued", turn_id: "callback-turn", channel: "final" });
        emit({ type: "turn_end", turn_id: "callback-turn", result: { subtype: "success", is_error: false } });
        emit({ type: "state", state: "idle" });
      }}>接收 Codex 回调</button>}
      <button onClick={() => emit({ type: "background_process_sync", items: [] })}>空快照</button>
      <button onClick={() => setSid(value => value === "background-a" ? "background-b" : "background-a")}>切换会话</button>
      <button onClick={() => emit({ type: "background_process_sync", items: Array.from({ length: 12 }, (_, i) => ({
        item_id: `task-${i}`, kind: "task", status: "running", title: `后台任务 ${i + 1}：${"正在检查构建输出与温度。".repeat(4)}`,
        command: "make verify", started_at: Date.now() / 1000 - 60,
      })) })}>多个任务</button>
      <output data-testid="background-opened">{opened}</output>
    </div>
    <header className="c-head" style={{ flex: "none" }}>Code</header>
    <ChatView sid={sid} turns={compact && !restoredDetail ? runtime.turns.map(turn => ({
      ...turn, detailLoaded: false, detailEventCount: 1, processDetailState: "present" as const,
      blocks: turn.blocks.map(block => block.kind === "process" ? { ...block, detail: undefined } : block),
    })) : runtime.turns} engine={engine}
      onLoadDetail={() => { setRestoredDetail(true); return true; }}
      historyScopeKey={sid} onOpenAgent={id => setOpened(id)} />
    <Composer draftKey={sid} draftStore={drafts.current} state={runtime.state}
      backgroundTasks={runtime.backgroundProcesses.length > 0
        ? <BackgroundTaskControl key={sid} processes={runtime.backgroundProcesses}
            onOpenAgent={id => setOpened(id)} /> : null}
      connState="connected" wrapperOnline
      queue={[]} pendingSend={null} failedDeferred={[]}
      unconfirmedQueued={[]} unconfirmedReplaceable={[]}
      queueCapacity={{}} replaceQueueCapacity={{}}
      model={engine === "codex" ? "gpt-6-sol" : "claude-fable-5-1"} effort="max" perm="bypassPermissions"
      permissionProfile={null} permissionProfiles={null} webSearch={null}
      collaborationMode="default" engine={engine} editPrompt={null}
      onEditConsumed={() => {}} onSendQuery={() => false} onSteerQuery={() => false}
      onInterrupt={() => {}} onEnqueue={() => false} onSetPending={() => false}
      onRemoveQueued={() => {}} onInspectQueued={() => {}} onSetModel={() => {}}
      onSetEffort={() => {}} onSetPerm={() => {}} onSetPermissionProfile={() => {}}
      onGetPermissionProfiles={() => {}} onSetWebSearch={() => {}}
      onSetCollaborationMode={() => {}} onClear={() => {}} onContext={() => {}}
      contextReport={null} />
  </main>;
}
