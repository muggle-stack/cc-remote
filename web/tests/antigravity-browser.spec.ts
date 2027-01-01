import { openAppearanceFromMenu } from "./fixtures/settings";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { PROTOCOL_VERSION, type AntigravityOption, type NativeCommandInfo } from "../src/protocol";
import { mockPinnedTurnsApi } from "./fixtures/pinned-turns-api";
import { APPEARANCE_STORAGE_KEY } from "../src/appearance";

async function useClassicProcess(page: Page) {
  await page.addInitScript(key => {
    localStorage.setItem(key, JSON.stringify({ antigravity: { processStyle: "classic" } }));
  }, APPEARANCE_STORAGE_KEY);
}

const sid = "agy@native-session";
const messageReceiver = "codex-receiver";
const commands: NativeCommandInfo[] = [
  { name: "compact", description: "Compress native context", attachments: false },
  { name: "plan", description: "Enter native planning", attachments: false },
  { name: "goal", description: "Run until the goal is complete", attachments: false },
];
const options = (model: string, mode: string, effort = "low"): AntigravityOption[] => [
  { category: "model", current: model, choices: [
    { value: "neon", name: "Gemini 4 Neon (High)", description: "" },
    { value: "pro", name: "Gemini Pro", description: "" },
  ] },
  { category: "mode", current: mode, choices: [
    { value: "default", name: "Default", description: "" },
    { value: "plan", name: "Plan", description: "" },
  ] },
  ...(model === "pro" ? [{ category: "thought_level", current: effort, choices: [
    { value: "low", name: "Low", description: "" },
    { value: "extra", name: "Extra", description: "" },
  ] } satisfies AntigravityOption] : []),
];

async function mockRelay(page: Page, enabled: boolean | undefined, withSessionMessage = false, emptyGeminiHistory = false, multi = false) {
  const profiles = multi ? [{ id: "default", label: "default" }, { id: "backup", label: "Backup" }] : undefined;
  const sid = multi ? "agy@backup@native-session" : "agy@native-session";
  const seen: Record<string, unknown>[] = [];
  let emit = (_event: Record<string, unknown>) => {};
  let created = withSessionMessage || emptyGeminiHistory;
  let workspaceTrusted = true;
  let hidden = false;
  let forked = false;
  const childSid = "agy@backup@child";
  let holdForkFocus = false;
  let childPrompt: string | null = "子会话中的历史";
  let closeSocket: () => Promise<void>;
  let title = "Gemini session";
  let pendingDelete: Record<string, unknown> | undefined;
  let state = "idle";
  let childRunning = false;
  let longRunningHistory = false;
  let orderedHistory: Record<string, unknown>[] | undefined;
  let orderedDetail: Record<string, Record<string, unknown>> | undefined;
  let historyBuild = 0;
  let seedLiveSeq: number | undefined;
  let finishFollowup: (() => void) | undefined;
  let model = "neon";
  let mode = "default";
  let effort = "low";
  let seq = 0;
  let quotaPlan: "Starter" | "Pro" = "Starter";
  let quotaHeld = false;
  let pendingQuota: Record<string, unknown> | undefined;
  const missingLocalCli = new Set<"codex" | "claude">();
  let codexCatalogError = false;
  let gatewayError = "";
  let geminiSetupCode = "gemini_unavailable";
  await page.addInitScript(() => {
    localStorage.setItem("cc_remote_engine", "codex");
    localStorage.setItem("cc_remote_machine", "gemini-machine");
    localStorage.setItem("cc_remote_theme", "dark");
  });
  await page.route("**/api/**", route => route.fulfill({ status: 404 }));
  await page.route("**/api/session", route => route.fulfill({ json: { ok: true, username: "gemini-browser-fixture" } }));
  await page.route("**/api/viewers/pages", route => route.fulfill({ json: { pages: [] } }));
  await page.route("**/api/devices", route => route.fulfill({ json: {
    devices: [{ machine_id: "gemini-machine", label: "Development", online: true }],
  } }));
  // A socket reconnect alone does not replace the Wrapper.
  let wrapperAnnounced = false;
  await page.routeWebSocket(/\/ws(?:\?|$)/, socket => {
    closeSocket = () => socket.close({ code: 1012 });
    emit = event => socket.send(JSON.stringify({ v: PROTOCOL_VERSION, ts: Date.now() / 1000, ...event }));
    const controls = () => {
      emit({ type: "antigravity_state", sid, connected: true, options: options(model, mode, effort), commands, seq: ++seq });
      emit({ type: "model", sid, model, seq: ++seq });
      emit({ type: "perm", sid, mode, seq: ++seq });
      emit({ type: "effort", sid, effort: model === "pro" ? effort : "", seq: ++seq });
      emit({ type: "context_report", sid, available: true, source: "native_estimate",
        total_tokens: 1024, max_tokens: 1048576, percentage: .1, categories: [] });
    };
    const snapshot = () => emit({ type: "snapshot", sid, state, cc_session_id: sid,
      tail_text: "", cwd: "/tmp", generation: "current-wrapper", seq });
    socket.onMessage(raw => {
      const cmd = JSON.parse(String(raw)) as Record<string, unknown>;
      seen.push(cmd);
      if (cmd.type === "hello") {
        if (!wrapperAnnounced) {
          wrapperAnnounced = true;
          emit({ type: "wrapper_reconnected", generation: "current-wrapper" });
        }
        if (cmd.discover_engines && enabled !== undefined) emit({ type: "antigravity_availability", enabled, antigravity_profiles: profiles });
        if (created) { snapshot(); controls(); }
      }
      if (cmd.type === "list_sessions") {
        emit({ type: "session_list", engine: cmd.engine ?? "claude", space: cmd.space ?? "code",
          antigravity_profiles: cmd.engine === "antigravity" ? profiles : undefined,
          request_id: cmd.cmd_id, sessions: cmd.engine === "antigravity" && created
            ? [{ session_id: sid, engine: "antigravity", space: "code", state: "idle", cwd: "/tmp",
              summary: title, tag: hidden ? "archived" : null,
              antigravity_can_fork: multi || undefined, antigravity_can_fork_turn: multi || undefined,
              antigravity_profile_id: multi ? "backup" : undefined },
              ...(forked ? [{ session_id: childSid, summary: "Gemini child", engine: "antigravity",
                antigravity_profile_id: "backup", state: "idle", cwd: "/tmp", forked_from_id: sid }] : []),
              ...(multi ? [{ session_id: "agy@native-session", engine: "antigravity", state: "idle",
                cwd: "/tmp", summary: "Original Gemini" }] : [])]
            : withSessionMessage && cmd.engine === "codex"
              ? [{ session_id: messageReceiver, engine: "codex", space: "code", state: "idle", cwd: "/tmp",
                summary: "Codex receiver" }] : [],
          ...(cmd.engine === "codex" && codexCatalogError ? {
            default_codex_profile_id: "primary",
            codex_profiles: [{ id: "primary", label: "Primary", error: "会话列表暂不可用" }],
          } : {}) });
        if (cmd.engine === "antigravity" && enabled === false) {
          emit({ type: "error", code: geminiSetupCode,
            message: "此设备未启用 Gemini 或没有安装 agy。", request_id: cmd.cmd_id });
        }
      }
      if (cmd.type === "get_models" && (cmd.engine === "codex" || cmd.engine === "claude")
          && missingLocalCli.has(cmd.engine)) {
        emit({ type: "error", code: `${cmd.engine}_cli_missing`,
          message: "CLI unavailable", request_id: cmd.cmd_id });
      }
      if (gatewayError && cmd.engine === "antigravity" && cmd.antigravity_profile_id) {
        const target = { engine: cmd.engine, sid: cmd.sid, cwd: cmd.cwd, antigravity_profile_id: cmd.antigravity_profile_id };
        if (cmd.type === "get_models") {
          emit({ ...target, type: "models", antigravity_model: cmd.antigravity_model, models: [], error: gatewayError });
          return;
        }
        if (cmd.type === "get_engine_capabilities") {
          emit({ ...target, type: "engine_capabilities", space: cmd.space, request_id: cmd.cmd_id,
            skills_only: cmd.skills_only, items: [], errors: [gatewayError] });
          return;
        }
      }
      if (cmd.type === "get_models" && cmd.engine === "antigravity") {
        const selected = String(cmd.antigravity_model ?? (cmd.sid ? model : cmd.antigravity_profile_id ? "pro" : "neon"));
        emit({ type: "models", engine: cmd.engine, antigravity_profile_id: cmd.antigravity_profile_id, sid: cmd.sid, cwd: cmd.cwd, antigravity_model: cmd.antigravity_model,
          default_model: cmd.antigravity_profile_id ? "pro" : "neon", antigravity_options: options(selected, mode, cmd.sid ? effort : "low"), antigravity_commands: commands,
          models: [{ id: "neon", display_name: "Gemini 4 Neon (High)", efforts: [] },
            { id: "pro", display_name: "Gemini Pro", efforts: selected === "pro" ? ["low", "extra"] : [],
              effort_names: { low: "Low", extra: "Extra" } }] });
      }
      if (cmd.type === "get_antigravity_quota") {
        const weekly = { id: "gemini-weekly", window: "weekly", name: "Weekly Limit Remaining",
          remaining_fraction: .9419, resets_at: Math.floor(Date.now() / 1000) + 3600 };
        const fiveHour = { id: "gemini-5h", window: "5h", name: "Five Hour Limit Remaining",
          remaining_fraction: .8 };
        const result = { type: "antigravity_quota", request_id: cmd.cmd_id,
          plan: quotaPlan === "Starter" ? "Antigravity Starter Quota" : "Pro",
          observed_at: Math.floor(Date.now() / 1000), groups: [
            { name: "Gemini Models", models: ["Gemini 4 Neon"], buckets: quotaPlan === "Starter"
              ? [weekly] : [weekly, fiveHour] },
            { name: "Claude and GPT models", models: ["Claude Sonnet 4.6"], buckets: [
              { ...weekly, id: "3p-weekly", remaining_fraction: 1, resets_at: null },
              { ...fiveHour, id: "3p-5h", remaining_fraction: 1 },
            ] },
          ] };
        if (quotaHeld) pendingQuota = result;
        else emit(result);
      }
      if (cmd.type === "new_session" && cmd.engine === "antigravity") {
        if (!workspaceTrusted) {
          emit({ type: "error", code: "gemini_workspace_untrusted", message: "Gemini workspace needs trust",
            request_id: cmd.request_id, msg_id: cmd.msg_id });
          return;
        }
        created = true;
        model = String(cmd.model ?? "neon");
        mode = String(cmd.antigravity_mode ?? "default");
        effort = String(cmd.antigravity_effort ?? "low");
        emit({ type: "session_focus", session_id: sid, cwd: "/tmp", request_id: cmd.request_id });
        snapshot();
        controls();
        emit({ type: "session_list_invalidated", engine: "antigravity", space: "code" });
      }
      if (cmd.type === "fork_session") {
        forked = true;
        emit({ type: "session_forked", parent_session_id: sid, session_id: childSid,
          cwd: "/tmp", target: "same_cwd", last_turn_id: cmd.last_turn_id ?? null, request_id: cmd.request_id });
      }
      if (cmd.type === "get_history" && cmd.session_id === childSid && childPrompt) {
        emit({ type: "history", session_id: childSid, sid: childSid, detail: "summary", revision: "copy-" + childPrompt,
          has_more: false, events: [], turns: [{ id: "child-replay", prompt: childPrompt, done: true, blocks: [] }] });
      }
      if (cmd.type === "switch_session") {
        if (!(holdForkFocus && cmd.session_id === childSid)) {
          emit({ type: "session_focus", session_id: cmd.session_id, cwd: "/tmp" });
        }
        if (cmd.session_id === sid) controls();
      }
      if (cmd.type === "get_history" && cmd.session_id === messageReceiver) {
        emit({ type: "history", sid: messageReceiver, session_id: messageReceiver, detail: "summary",
          generation: "current-wrapper", revision: "receiver-history", build_seq: 1, events: [], turns: [
            { id: "forwarded-message", sourceThreadId: "ccr:antigravity:native-session",
              prompt: "Gemini 发送的消息", done: true, blocks: [] },
          ] });
      }
      if (cmd.type === "get_history" && cmd.session_id === sid) {
        if (orderedHistory) {
          emit({ type: "history", sid, session_id: sid, detail: "summary", generation: "current-wrapper",
            revision: "native-history", build_seq: ++historyBuild, live_seq: seq, events: [],
            turns: orderedHistory, has_more: false, in_progress: state !== "idle" });
          return;
        }
        if (longRunningHistory) {
          const turns = Array.from({ length: 24 }, (_, index) => ({
            id: `engine-switch-${index}`, prompt: `历史消息 ${index}`,
            done: true, blocks: [{ kind: "text", channel: "final", done: true,
              message_id: `engine-switch-response-${index}`, text: "已完成历史检查。".repeat(28) }],
          }));
          emit({ type: "history", sid, session_id: sid, detail: "summary",
            generation: "current-wrapper", revision: "native-history", build_seq: ++historyBuild,
            newest_id: "engine-switch-active", live_seq: seq, in_progress: true, events: [],
            turns: [...turns, { id: "engine-switch-active", prompt: "检查长会话切换",
              done: false, detailLoaded: false, detailEventCount: 3, processDetailState: "present",
              blocks: [{ kind: "text", channel: "thinking", done: false,
                message_id: "engine-switch-thinking", text: "实时检查还在继续。" }] }] });
          return;
        }
        // A delayed refresh of this fixed snapshot cannot include any of the
        // subsequent live turns. Advertising their sequence erases them.
        seedLiveSeq ??= seq;
        emit({ type: "history", sid, session_id: sid, detail: "summary", generation: "current-wrapper",
          revision: "native-history", build_seq: 1, live_seq: seedLiveSeq, in_progress: state !== "idle", events: [], turns: emptyGeminiHistory ? [] : [{ id: "test-turn", prompt: "验证 Gemini 接入",
            done: true, doneTs: Date.now(),
            tokenUsage: { input_tokens: 17, output_tokens: 9, cache_read_tokens: 5, thought_tokens: 3 },
            blocks: [{ kind: "text", channel: "final", text: "Gemini 已就绪。", message_id: "test-response", done: true }] }] });
      }
      if (cmd.type === "get_turn_detail" && cmd.session_id === sid && orderedDetail) {
        const detail = orderedDetail[String(cmd.before ?? "")];
        if (detail) emit({ type: "turn_detail", sid, session_id: sid, turn_id: cmd.turn_id,
          revision: "native-history", before: cmd.before, ...detail });
      }
      if (cmd.type === "get_agent_detail") {
        emit({ type: "agent_detail", sid, session_id: sid, request_id: cmd.request_id,
          run_id: cmd.run_id, revision: "native-history", detail_revision: "browser-worker",
          title: "浏览器子代理", status: childRunning ? "running" : "succeeded",
          authoritative: true, events: [
            { type: "delta", channel: "final", message_id: "child-intro", text: "先检查预览页面。", v: PROTOCOL_VERSION },
            { type: "tool_use", message_id: "child-read", tool_use_id: "child-read", tool: "read",
              category: "file", input: { Path: "preview.html" }, v: PROTOCOL_VERSION },
            { type: "tool_result", tool_use_id: "child-read", content: "ok", is_error: false, v: PROTOCOL_VERSION },
            { type: "delta", channel: "final", message_id: "child-report", text: "子代理记录", v: PROTOCOL_VERSION },
          ] });
      }
      if (cmd.type === "antigravity_auth") {
        emit({ type: "antigravity_auth_result", request_id: cmd.cmd_id, methods: ["oauth-personal", "oauth-business"], signed_in: !!cmd.method });
      }
      if (cmd.type === "get_engine_capabilities" && cmd.engine === "antigravity") {
        emit({ type: "engine_capabilities", engine: "antigravity", space: "code", cwd: cmd.cwd,
          antigravity_profile_id: cmd.antigravity_profile_id,
          request_id: cmd.cmd_id, skills_only: cmd.skills_only, items: [
            { kind: "skill", id: "review", name: "Fixture Review" },
          ] });
      }
      if (cmd.type === "rename_session" && cmd.engine === "antigravity") {
        title = String(cmd.title);
        emit({ type: "session_list_invalidated", engine: "antigravity", space: "code" });
      }
      if (cmd.type === "set_antigravity_option") {
        if (cmd.category === "mode") mode = String(cmd.value);
        if (cmd.category === "model") { model = String(cmd.value); effort = "low"; }
        if (cmd.category === "thought_level") effort = String(cmd.value);
        controls();
      }
      if (cmd.type === "answer_question") {
        emit({ type: "ask_user_closed", sid, ask_id: cmd.ask_id, reason: "answered", seq: ++seq });
      }
      if (cmd.type === "delete_session") pendingDelete = cmd;
      if (cmd.type === "archive_session") {
        hidden = cmd.archived === true;
        emit({ type: "session_list_invalidated", engine: "antigravity", space: "code" });
      }
      if (cmd.type === "interrupt") {
        if (finishFollowup) {
          finishFollowup();
          finishFollowup = undefined;
        } else {
          state = "idle";
          emit({ type: "state", state, sid, seq: ++seq });
        }
      }
      if (cmd.cmd_id) emit({ type: "command_ack", cmd_id: cmd.cmd_id, client_id: cmd.client_id });
    });
  });
  return {
    seen,
    reconnectSocket: () => closeSocket(),
    holdForkFocus() {
      holdForkFocus = true;
      return (prompt: string | null) => {
        childPrompt = prompt;
        holdForkFocus = false;
        emit({ type: "session_focus", session_id: childSid, cwd: "/tmp" });
      };
    },
    setLocalCliMissing: (engine: "codex" | "claude") => { missingLocalCli.add(engine); },
    restoreLocalCli: (engine: "codex" | "claude") => {
      missingLocalCli.delete(engine);
      emit({ type: "models", engine, models: [] });
    },
    failGatewayCatalog: (message: string) => { gatewayError = message; },
    failCodexCatalog: () => { codexCatalogError = true; },
    setGeminiSetupCode: (code: string) => { geminiSetupCode = code; },
    setAvailability: (value: boolean, profile_warning?: string) => {
      enabled = value;
      emit({ type: "antigravity_availability", enabled, antigravity_profiles: profiles, profile_warning });
    },
    reconnectWrapper: () => {
      enabled = undefined;
      emit({ type: "wrapper_reconnected", generation: "replacement-wrapper" });
    },
    readyCodexReceiver: () => emit({
      type: "snapshot", sid: messageReceiver, cc_session_id: messageReceiver, state: "idle",
      tail_text: "", cwd: "/tmp", generation: "current-wrapper", seq: ++seq,
    }),
    startThinking: () => {
      const turn = "gemini-thinking-turn";
      const thought = { sid, turn_id: turn, message_id: "gemini-thought", channel: "thinking" };
      state = "running";
      emit({ type: "user_msg", sid, seq: ++seq, msg_id: turn, prompt: "检查项目设置" });
      emit({ type: "turn_binding", sid, seq: ++seq, msg_id: turn, turn_id: turn });
      emit({ type: "state", sid, seq: ++seq, state, msg_id: turn });
      emit({ type: "assistant_msg_start", seq: ++seq, ...thought });
      return (text: string) => emit({ type: "delta", seq: ++seq, ...thought, text });
    },
    waitForSubagent: () => {
      const turn = "browser-launch";
      state = "running";
      childRunning = true;
      emit({ type: "user_msg", sid, seq: ++seq, msg_id: turn, prompt: "交给浏览器检查" });
      emit({ type: "turn_binding", sid, seq: ++seq, msg_id: turn, turn_id: turn });
      emit({ type: "background_process_sync", sid, seq: ++seq, generation: "current-wrapper",
        items: [{ kind: "agent", item_id: "browser-worker", title: "浏览器子代理",
          status: "running", turn_id: turn }] });
      emit({ type: "state", sid, seq: ++seq, state, msg_id: turn,
        phase: "waiting", detail: "等待子代理" });
      return () => {
        childRunning = false;
        emit({ type: "background_process_sync", sid, seq: ++seq, generation: "current-wrapper", items: [] });
        emit({ type: "turn_end", sid, seq: ++seq, turn_id: turn,
          result: { subtype: "success", duration_ms: 50, is_error: false } });
        state = "idle";
        emit({ type: "state", sid, seq: ++seq, state });
      };
    },
    queuedAfterSubagentReturn: (msgId: string, prompt: string) => {
      emit({ type: "state", sid, seq: ++seq, state: "running", msg_id: "browser-launch" });
      emit({ type: "query_queue", sid, seq: ++seq, total_count: 1, total_bytes: 10,
        items: [{ msg_id: msgId, kind: "queue", prompt_preview: prompt,
          image_count: 0, file_count: 0, retained_bytes: 10 }] });
      return () => {
        emit({ type: "query_queue", sid, seq: ++seq, total_count: 0, total_bytes: 0, items: [] });
        emit({ type: "state", sid, seq: ++seq, state: "running", msg_id: msgId });
        emit({ type: "user_msg", sid, seq: ++seq, msg_id: msgId, prompt });
        emit({ type: "turn_binding", sid, seq: ++seq, msg_id: msgId, turn_id: msgId });
      };
    },
    followup: (awaitingConfirmation = true) => {
      const turn = "agy-automatic-followup";
      const message = "agy-automatic-result";
      emit({ type: "turn_binding", sid, seq: ++seq, autonomous: true, msg_id: turn, turn_id: turn });
      state = "running";
      emit({ type: "state", sid, seq: ++seq, state, msg_id: turn });
      emit({ type: "assistant_msg_start", sid, seq: ++seq, message_id: message, turn_id: turn, channel: "unknown" });
      emit({ type: "delta", sid, seq: ++seq, message_id: message, turn_id: turn, text: "后台检查完成，结果已保存。" });
      const finish = (subtype: "interrupted" | "background_followup") => {
        emit({ type: "assistant_msg_end", sid, seq: ++seq, message_id: message, turn_id: turn });
        emit({ type: "turn_end", sid, seq: ++seq, turn_id: turn,
          result: { subtype, duration_ms: 40, is_error: false } });
        state = "idle";
        emit({ type: "state", sid, seq: ++seq, state });
      };
      if (awaitingConfirmation) {
        emit({ type: "state", sid, seq: ++seq, state, msg_id: turn,
          detail: "Gemini 尚未确认续写结束，可点停止继续处理排队消息" });
        finishFollowup = () => finish("interrupted");
      }
      return () => finish("background_followup");
    },
    confirmDelete: () => {
      if (!pendingDelete) throw new Error("No Gemini deletion to confirm");
      created = false;
      emit({ type: "session_list", engine: "antigravity", space: "code",
        sessions: [], request_id: pendingDelete.cmd_id });
      emit({ type: "command_ack", cmd_id: pendingDelete.cmd_id });
      pendingDelete = undefined;
    },
    requireWorkspaceTrust: () => { workspaceTrusted = false; },
    setQuotaPlan: (value: "Starter" | "Pro") => { quotaPlan = value; },
    holdQuota: () => { quotaHeld = true; },
    releaseQuota: () => {
      quotaHeld = false;
      if (pendingQuota) emit(pendingQuota);
      pendingQuota = undefined;
    },
    draining: () => {
      state = "draining";
      emit({ type: "state", state, sid, seq: ++seq });
    },
    useLongRunningHistory: () => { longRunningHistory = true; state = "running"; },
    replayNarrative: (...events: Record<string, unknown>[]) => {
      for (const event of events) {
        if (typeof event.state === "string") state = event.state;
        emit({ sid, seq: ++seq, ...event });
      }
    },
    useOrderedHistory: (
      turns: Record<string, unknown>[], pages: Record<string, Record<string, unknown>>,
    ) => {
      orderedHistory = turns;
      orderedDetail = pages;
    },
    ask: () => {
      const question = { header: "Gemini 工具权限", question: "File note.txt\n\n/tmp/fixture/note.txt",
        options: [{ label: "Allow once" }, { label: "Deny" }], allow_text: false };
      emit({ type: "ask_user", sid, seq: ++seq, ask_id: "agy-approval",
        ...question, questions: [question], dismiss_actions: ["cancel"],
        approval_diff: "--- a//tmp/fixture/note.txt\n+++ b//tmp/fixture/note.txt\n@@ -1 +1 @@\n-before\n+after\n" });
    },
  };
}

test("Gemini reports a malformed account registry without blocking the default draft", async ({ page }) => {
  const relay = await mockRelay(page, true);
  await page.goto("/");
  await page.getByRole("button", { name: "切换新会话引擎" }).click();
  await page.getByRole("menuitemradio", { name: "Gemini" }).click();
  const input = page.locator(".newchat-input");
  await input.fill("保留草稿");
  relay.setAvailability(true, "请检查 antigravity-profiles.json 的格式和权限。");
  const warning = page.getByText(/antigravity-profiles[.]json/);
  await expect(warning).toBeVisible();
  await expect(page.getByRole("button", { name: "开始", exact: true })).toBeEnabled();
  relay.setAvailability(true);
  await expect(warning).toHaveCount(0);
  await expect(input).toHaveValue("保留草稿");
});

test("Gemini accounts handle scoped model and extension errors after a downgrade", async ({ page }) => {
  const relay = await mockRelay(page, true, false, false, true);
  const error = "请先升级这台设备的 Wrapper，再使用 Gemini 多账号。";
  relay.failGatewayCatalog(error);
  await page.goto("/");
  await page.getByRole("button", { name: "切换新会话引擎" }).click();
  await page.getByRole("menuitemradio", { name: "Gemini" }).click();
  await page.getByRole("button", { name: "选择 Gemini 账号" }).click();
  await page.getByRole("dialog", { name: "选择 Gemini 账号" }).getByRole("button", { name: "backup" }).click();
  await expect(page.getByText(error)).toBeVisible();
  const input = page.locator(".newchat-input");
  await input.fill("/extensions");
  await input.press("Enter");
  const dialog = page.getByRole("dialog", { name: "Extensions" });
  await expect(dialog.getByText("部分目录暂不可用")).toBeVisible();
  await expect(dialog.getByText("正在读取扩展目录…")).toHaveCount(0);
  expect(relay.seen.filter(cmd => cmd.type === "get_engine_capabilities" && !cmd.skills_only)
    .at(-1)?.antigravity_profile_id).toBe("backup");
  expect(relay.seen.some(cmd => cmd.type === "new_session")).toBe(false);
});

test("Gemini accounts keep drafts and gateway requests separate", async ({ page, hasTouch }, info) => {
  const relay = await mockRelay(page, true, false, false, true);
  await page.goto("/");
  await page.getByRole("button", { name: "切换新会话引擎" }).click();
  await page.getByRole("menuitemradio", { name: "Gemini" }).click();
  const picker = page.getByRole("button", { name: "选择 Gemini 账号" });
  const input = page.locator(".newchat-input");
  const select = async (account: string) => {
    await picker.click();
    const menu = page.getByRole("dialog", { name: "选择 Gemini 账号" });
    await expect(menu).toBeVisible();
    if (account === "default") await page.screenshot({ path: info.outputPath("gemini-picker.png") });
    await menu.getByRole("button", { name: account }).click();
    await expect(picker).toContainText(account);
  };
  await expect(picker).toContainText("default");
  await input.fill("private draft");
  await select("backup");
  await expect(input).toHaveValue("");
  await expect.poll(() => relay.seen.filter(m => m.type === "get_models").at(-1))
    .toMatchObject({ engine: "antigravity", antigravity_profile_id: "backup" });
  await input.fill("gateway draft");
  await select("default");
  await expect(input).toHaveValue("private draft");
  await select("backup");
  await expect(input).toHaveValue("gateway draft");
  await expect(page.getByText("Gemini Pro", { exact: true })).toBeVisible();
  await expect(page.getByText("网关", { exact: true })).toBeVisible();
  await page.screenshot({ path: info.outputPath("gemini-accounts.png") });
  await page.getByRole("button", { name: "开始", exact: true }).click();
  await expect.poll(() => relay.seen.filter(m => m.type === "new_session")).toMatchObject([
    { engine: "antigravity", antigravity_profile_id: "backup", prompt: "gateway draft" },
  ]);
  await expect(page.locator(".newchat-input")).toHaveCount(0);
  await expect(page.getByText("网关", { exact: true })).toBeVisible();
  expect(relay.seen.filter(m => m.type === "get_status" && String(m.sid).startsWith("agy@"))).toHaveLength(0);
  if (!hasTouch) {
    await page.getByRole("button", { name: "显示会话侧栏" }).click();
    const filters = page.getByRole("group", { name: "筛选 Gemini 账号" });
    await filters.getByRole("button", { name: "backup" }).click();
    await expect(page.locator(".scard", { hasText: "Gemini session" })).toBeVisible();
    await expect(page.locator(".scard", { hasText: "Original Gemini" })).toHaveCount(0);
    await page.locator(".newbtn").click();
    await expect(picker).toContainText("backup");
  }
});

async function openGatewaySidebar(page: Page) {
  await page.goto("/");
  await page.getByRole("button", { name: "切换新会话引擎" }).click();
  await page.getByRole("menuitemradio", { name: "Gemini" }).click();
  const openSidebar = async () => {
    const toggle = page.getByLabel("显示会话侧栏");
    if (await toggle.getAttribute("role") === "switch") {
      if (!await toggle.isChecked()) await toggle.locator("..").tap();
    } else if (await toggle.getAttribute("aria-expanded") !== "true") await toggle.click();
  };
  await openSidebar();
  return openSidebar;
}

test("Gemini turn fork sends only the selected reply reference in its own account", async ({ page }, info) => {
  const relay = await mockRelay(page, true, false, true, true);
  const point = "agy-point-" + "e".repeat(32);
  relay.useOrderedHistory([point, "agy-local-turn-unconfirmed"].map((forkPointId, index) => ({
    id: "q-" + index, prompt: "再次检查", done: true, forkPointId,
    blocks: [{ kind: "text", channel: "final", done: true, message_id: "answer-" + index,
      text: index ? "旧记录没有可验证的派生位置。" : "第一轮核查完成。" }],
  })), {});
  await openGatewaySidebar(page);
  await page.locator(".scard", { hasText: "Gemini session" }).click();
  await expect(page.getByText("旧记录没有可验证的派生位置。")).toBeVisible();
  const fork = page.getByRole("button", { name: "派生", exact: true });
  await expect(fork).toHaveCount(1);
  await expect(fork).toBeEnabled();
  await page.screenshot({ path: info.outputPath("gemini-turn-fork.png"), animations: "disabled" });
  await fork.click();
  await expect(page.getByText("子会话中的历史", { exact: true })).toBeVisible();
  expect(relay.seen.filter(m => m.type === "fork_session")).toMatchObject([
    { session_id: "agy@backup@native-session", last_turn_id: point, request_id: expect.any(String) },
  ]);
});

test("Gemini whole fork opens the selected gateway conversation in the same account", async ({ page }, info) => {
  const relay = await mockRelay(page, true, false, true, true);
  const openSidebar = await openGatewaySidebar(page);
  const card = page.locator(".scard", { hasText: "Gemini session" });
  const menu = card.getByRole("button", { name: "更多操作" });
  if (info.project.use.hasTouch) await menu.tap();
  else await menu.click();
  const fork = page.getByRole("button", { name: "派生新会话", exact: true });
  await expect(fork).toBeEnabled();
  await page.screenshot({ path: info.outputPath("gemini-fork.png"), animations: "disabled" });
  await fork.click();
  await expect.poll(() => relay.seen.filter(m => m.type === "fork_session")).toMatchObject([
    { session_id: "agy@backup@native-session", request_id: expect.any(String) },
  ]);
  expect(relay.seen.find(m => m.type === "fork_session")).not.toHaveProperty("last_turn_id");
  await expect.poll(() => relay.seen.filter(m => m.type === "switch_session").at(-1)?.session_id)
    .toBe("agy@backup@child");
  await expect(page.getByText("子会话中的历史", { exact: true })).toBeVisible();
  await expect(page.getByText("网关", { exact: true })).toBeVisible();

  await openSidebar();
  // Empty snapshots can request an additional confirmation page after switching.
  const firstRequests = (start: number, id: string) => relay.seen.slice(start)
    .filter(m => m.session_id === id && (m.type === "switch_session" || m.type === "get_history"))
    .slice(0, 2).map(m => m.type);
  const parentStart = relay.seen.length;
  await card.click();
  await expect.poll(() => firstRequests(parentStart, "agy@backup@native-session"))
    .toEqual(["get_history", "switch_session"]);
  await openSidebar();
  for (const stage of ["select", "wrapper reconnect", "socket reconnect"]) {
    const start = relay.seen.length;
    const release = relay.holdForkFocus();
    if (stage === "select") await page.locator(".scard", { hasText: "Gemini child" }).click();
    else if (stage === "wrapper reconnect") relay.reconnectWrapper();
    else await relay.reconnectSocket();
    const requests = () => firstRequests(start, "agy@backup@child");
    await expect.poll(requests).toContain("switch_session");
    // Leave the native load pending through the next-paint history effect.
    await page.evaluate(() => new Promise<void>(resolve => {
      const start = performance.now();
      const paint = () => performance.now() - start >= 100 ? resolve() : requestAnimationFrame(paint);
      requestAnimationFrame(paint);
    }));
    expect.soft(requests(), stage).toEqual(["switch_session"]);
    // Drop the first response. The replacement Wrapper must not coalesce its
    // replay with the old generation's pending read.
    const prompt = stage === "select" ? null : "派生会话恢复 " + stage;
    release(prompt);
    await expect.poll(requests, { message: stage }).toEqual(["switch_session", "get_history"]);
    if (prompt) await expect(page.getByText(prompt, { exact: true })).toBeVisible();
  }
  expect(relay.seen.filter(m => m.type === "fork_session")).toHaveLength(1);
});

test("Gemini deletes a conversation after the wrapper confirms the updated list", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 });
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await page.getByRole("button", { name: "显示会话侧栏" }).click();
  const card = page.locator(".scard").filter({ hasText: "Gemini session" });
  await card.getByRole("button", { name: "更多操作" }).click();
  await expect(page.getByRole("button", { name: "派生新会话", exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "删除会话", exact: true }).click();
  const confirmation = page.getByRole("dialog", { name: "删除这条会话？" });
  await expect(confirmation).toContainText("Gemini session");
  expect(relay.seen.filter(cmd => cmd.type === "delete_session")).toHaveLength(0);
  await confirmation.getByRole("button", { name: "删除会话", exact: true }).click();
  await expect.poll(() => relay.seen.filter(cmd => cmd.type === "delete_session")).toMatchObject([{
    engine: "antigravity", space: "code", session_id: sid,
  }]);
  await expect(card).toBeVisible();
  relay.confirmDelete();
  await expect(card).toHaveCount(0);
  await expect(page.locator(".newchat-input")).toBeVisible();
});

test("Gemini stays selectable while the device needs setup", async ({ page }) => {
  const relay = await mockRelay(page, false);
  relay.setGeminiSetupCode("gemini_cli_missing");
  await page.goto("/");
  await expect(page.locator(".newchat-input")).toBeVisible();
  await page.getByRole("button", { name: "切换新会话引擎" }).click();
  const gemini = page.getByRole("menuitemradio", { name: "Gemini", exact: true });
  await expect(gemini).toBeVisible();
  await gemini.click();
  await expect(page.locator("html")).toHaveAttribute("data-engine", "antigravity");
  await expect(page.locator(".newchat-greet .engine-brand-icon.antigravity")).toBeVisible();
  const setup = page.getByRole("alert").filter({ hasText: /此设备找不到 Antigravity CLI/ });
  await expect(setup).toBeVisible();
  await expect(page.getByRole("button", { name: "状态详情：操作未完成" })).toHaveCount(0);
  const input = page.locator(".newchat-input");
  const start = page.getByRole("button", { name: "开始", exact: true });
  const draft = "保留 Gemini 草稿";
  await input.fill(draft);
  await expect(start).toBeDisabled();
  await input.press("Enter");
  await expect(input).toHaveValue(draft);
  expect(relay.seen.filter(cmd => cmd.type === "new_session" || cmd.type === "get_antigravity_quota"
    || (cmd.type === "get_models" && cmd.engine === "antigravity"))).toEqual([]);

  relay.setAvailability(true);
  await expect(setup).toHaveCount(0);
  await expect(start).toBeEnabled();
  await expect(input).toHaveValue(draft);
  await input.press("Enter");
  await expect.poll(() => relay.seen.filter(cmd => cmd.type === "new_session")).toMatchObject([
    { engine: "antigravity", prompt: draft },
  ]);
});

for (const [engine, label, cli] of [
  ["codex", "Codex", "Codex CLI"],
  ["claude", "Claude", "Claude Code CLI"],
] as const) {
  test(`${label} describes the missing CLI and keeps the new conversation draft`, async ({ page }) => {
    const relay = await mockRelay(page, true);
    relay.setLocalCliMissing(engine);
    if (engine === "codex") relay.failCodexCatalog();
    await page.goto("/");
    if (engine === "claude") {
      await page.getByRole("button", { name: "切换新会话引擎" }).click();
      await page.getByRole("menuitemradio", { name: label, exact: true }).click();
    }
    await expect(page.locator("html")).toHaveAttribute("data-engine", engine);
    const setup = page.getByRole("alert").filter({ hasText: `此设备找不到 ${cli}` });
    await expect(setup).toBeVisible();
    const catalogError = page.locator(".newchat-context").getByText("会话列表暂不可用", { exact: true });
    await expect(catalogError).toHaveCount(0);
    const input = page.getByRole("textbox", { name: "新会话消息" });
    const start = page.getByRole("button", { name: "开始", exact: true });
    const draft = `等 ${label} 安装好以后继续`;
    await input.fill(draft);
    await expect(start).toBeDisabled();
    await input.press("Enter");
    expect(relay.seen.filter(cmd => cmd.type === "new_session")).toEqual([]);

    relay.restoreLocalCli(engine);
    await expect(setup).toHaveCount(0);
    await expect(start).toBeEnabled();
    await expect(input).toHaveValue(draft);
    if (engine === "codex") {
      await expect(catalogError).toBeVisible();
    }
  });
}

test("Gemini waits for a fresh availability check after Wrapper reconnect", async ({ page }) => {
  const relay = await mockRelay(page, true);
  await page.goto("/");
  await page.getByRole("button", { name: "切换新会话引擎" }).click();
  const gemini = page.getByRole("menuitemradio", { name: "Gemini", exact: true });
  const shortcuts = await gemini.getAttribute("aria-keyshortcuts");
  await page.keyboard.press(shortcuts === "Alt+4" ? "Alt+4" : "Control+4");
  const input = page.locator(".newchat-input");
  const start = page.getByRole("button", { name: "开始", exact: true });
  await expect(page.locator(".newchat-greet .engine-brand-icon.antigravity")).toBeVisible();
  await input.fill("在重连后继续写");
  await expect(start).toBeEnabled();

  relay.reconnectWrapper();
  await expect(page.getByRole("status").filter({ hasText: "正在检查此设备的 Gemini 状态" })).toBeVisible();
  await expect(start).toBeDisabled();
  await input.press("Enter");
  expect(relay.seen.filter(cmd => cmd.type === "new_session")).toEqual([]);

  relay.setAvailability(false);
  await expect(page.getByRole("alert").filter({ hasText: /Antigravity CLI.*Wrapper/ })).toBeVisible();
  await expect(start).toBeDisabled();
  await expect(input).toHaveValue("在重连后继续写");
});

test("Gemini preserves a goal draft when the selected workspace refuses a new session", async ({ page, hasTouch }) => {
  const relay = await mockRelay(page, true);
  relay.requireWorkspaceTrust();
  await page.goto("/");
  await page.getByRole("button", { name: "切换新会话引擎" }).click();
  await page.getByRole("menuitemradio", { name: "Gemini" }).click();
  const input = page.locator(".newchat-input");
  await input.fill("/go");
  const command = page.getByRole("listbox", { name: "命令" }).getByRole("button", { name: /\/goal/ });
  await (hasTouch ? command.tap() : command.click());
  const goal = page.getByRole("dialog", { name: "Gemini Goal" });
  await goal.getByRole("textbox", { name: "目标内容" }).fill("Run the project checks");
  const start = goal.getByRole("button", { name: "开始目标" });
  await (hasTouch ? start.tap() : start.click());
  const error = page.getByText(/CC_REMOTE_ANTIGRAVITY_TRUSTED_WORKSPACES/);
  await expect(error).toBeVisible();
  await expect(error).toContainText('["*"]');
  await expect(input).toHaveValue("/goal Run the project checks");
  expect(relay.seen.filter(cmd => cmd.type === "new_session")).toMatchObject([{ prompt: "/goal Run the project checks" }]);
});

test("a session message opens its original Gemini Code session", async ({ page }) => {
  const relay = await mockRelay(page, true, true);
  await mockPinnedTurnsApi(page);
  await page.goto("/");
  const source = page.getByRole("button", { name: /来自会话.*Gemini session/ });
  await expect(source).toBeEnabled();
  await source.click();
  await expect(page.locator("html")).toHaveAttribute("data-engine", "antigravity");
  await expect.poll(() => relay.seen.some(cmd => cmd.type === "switch_session" && cmd.session_id === sid)).toBe(true);
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const replyFooter = page.locator(".ai-meta").last();
  await expect(replyFooter.locator(".ubub-time")).toHaveCount(1);
  await expect(replyFooter.getByRole("button", { name: "复制" })).toBeVisible();
  await expect(replyFooter.getByText(/输入|输出/)).toHaveCount(0);
  await replyFooter.getByRole("button", { name: "置顶这轮问答", exact: true }).click();
  await page.getByRole("button", { name: "更多设置", exact: true }).click();
  const settings = page.getByRole("dialog", { name: "应用设置", exact: true });
  await expect(settings.getByRole("button", { name: "Gemini 登录", exact: true })).toBeVisible();
  await settings.getByRole("button", { name: "置顶问答，1 条", exact: true }).click();
  const pins = page.getByRole("region", { name: "置顶问答", exact: true });
  await expect(pins.getByRole("button", { name: "验证 Gemini 接入", exact: true })).toBeVisible();
  await expect(pins.locator("[data-pinned-reply]")).toHaveText("Gemini 已就绪。");
});

test("Gemini classic expands streaming thoughts by default and honors manual collapse", async ({ page, hasTouch }) => {
  await useClassicProcess(page);
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();

  const appendThought = relay.startThinking();
  appendThought("先检查项目。");
  const reasoning = page.locator(".process-reasoning");
  const body = reasoning.locator(".process-reasoning-body");
  await expect(reasoning).toHaveAttribute("open", "");
  await expect(body).toBeVisible();
  await expect(page.locator(".thread .turn-process")).toHaveCSS("border-top-width", "0px");

  const toggle = reasoning.locator(":scope > summary");
  await (hasTouch ? toggle.tap() : toggle.click());
  appendThought("接着读取配置。");
  await expect(body).toContainText("接着读取配置。");
  await expect(reasoning).not.toHaveAttribute("open", "");
  await (hasTouch ? toggle.tap() : toggle.click());
  await expect(body).toBeVisible();
});

for (const style of ["classic", "compact"]) test(`Gemini ${style} orders replies as later thinking and tools stream`, async ({ page }) => {
  const classic = style === "classic";
  if (classic) await useClassicProcess(page);
  await page.setViewportSize({ width: 1024, height: 960 });
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const turnId = "gemini-interleaved-turn";
  const turn = page.locator(`[data-turn-id="${turnId}"]`);
  const replay = (...events: Record<string, unknown>[]) =>
    relay.replayNarrative(...events.map(event => ({ turn_id: turnId, ...event })));
  const text = (id: string, channel: "unknown" | "thinking", value: string) => [
    { type: "assistant_msg_start", message_id: id, channel },
    { type: "delta", message_id: id, channel, text: value },
    { type: "assistant_msg_end", message_id: id, channel },
  ];
  const tool = (id: string, title: string) => ({
    type: "tool_use", tool_use_id: id, message_id: id, tool: "read", category: "file", title, input: {},
  });
  const displayedOrder = () => turn
    .locator(".assistant-answer-segment, .turn-process")
    .evaluateAll(nodes => nodes.map(node =>
      node.getAttribute("data-message-id") ?? node.getAttribute("data-process-detail-key")));
  replay({ type: "user_msg", msg_id: turnId, prompt: "检查 Web 构建" },
    { type: "turn_binding", msg_id: turnId },
    { type: "state", msg_id: turnId, state: "running" },
    ...text("first-reply", "unknown", "我先看看构建脚本。"));
  const first = turn.locator('[data-message-id="first-reply"]');
  const paragraph = first.locator("p");
  await expect(first).toBeVisible();
  await expect(turn.locator(".turn-process")).toHaveCount(0);
  const original = await first.elementHandle();
  const originalTop = (await paragraph.boundingBox())!.y;

  replay(...text("first-thought", "thinking", "先核对配置。"), tool("read-config", "读取配置"));
  if (!classic) {
    const process = turn.locator(".turn-process");
    const heading = process.locator(".turn-process-head");
    const answers = turn.locator(".assistant-answer-segment");
    const steps = process.locator(".process-commentary, .tool-h");
    await expect(heading).toHaveAttribute("aria-expanded", "true");
    await expect(answers).toHaveCount(0);
    await expect(steps).toHaveText(["我先看看构建脚本。", /读取.*进行中/]);
    const originalHeading = await heading.elementHandle();
    replay(...text("second-reply", "unknown", "配置已确认。我再运行检查。"));
    await expect(answers).toHaveText("配置已确认。我再运行检查。");
    // A late update to an existing tool cannot displace the latest text.
    replay({ type: "tool_result", tool_use_id: "read-config", content: "配置读取完成",
      status: "succeeded", is_error: false, background: true });
    await expect(steps).toHaveText(["我先看看构建脚本。", /读取/]);
    await expect(process.locator(".flow-busy")).toHaveCount(0);
    await expect(answers).toHaveText("配置已确认。我再运行检查。");
    replay(tool("check-build", "核对产物"));
    await expect(answers).toHaveCount(0);
    await expect(process.locator(".process-commentary")).toHaveText([
      "我先看看构建脚本。", "配置已确认。我再运行检查。",
    ]);
    replay({ type: "tool_result", tool_use_id: "check-build", content: "检查完成", status: "succeeded", is_error: false },
      ...text("last-reply", "unknown", "核对完成。"),
      { type: "turn_end", result: { subtype: "success", duration_ms: 62_000, is_error: false } },
      { type: "state", state: "idle" });
    await expect(heading).toHaveAttribute("aria-expanded", "false");
    await expect(process.locator(".turn-process-label")).toHaveText("已处理 1m 2s");
    await expect(answers).toHaveText("核对完成。");
    await expect(turn.getByText("我先看看构建脚本。")).toBeHidden();
    expect(await originalHeading!.evaluate(node => node.isConnected)).toBe(true);
    return;
  }
  const firstProcess = turn.locator('[data-process-detail-key="after:first-reply"]');
  await expect(firstProcess).toContainText("先核对配置。");
  await expect(firstProcess).toHaveCSS("border-top-width", "1px");
  expect(await displayedOrder()).toEqual(["first-reply", "after:first-reply"]);
  expect(Math.abs((await paragraph.boundingBox())!.y - originalTop)).toBeLessThan(1);

  replay(...text("second-reply", "unknown", "配置已确认。我再运行检查。"),
    ...text("second-thought", "thinking", "还要核对产物。"), tool("check-build", "核对产物"));
  const secondProcess = turn.locator('[data-process-detail-key="after:second-reply"]');
  await expect(secondProcess).toContainText("还要核对产物。");
  const beforeResult = ["first-reply", "after:first-reply", "second-reply", "after:second-reply"];
  expect(await displayedOrder()).toEqual(beforeResult);

  // This result arrives during the newer group. Its tool belongs to the
  // earlier group even if Antigravity now identifies it as background work.
  replay({ type: "tool_result", tool_use_id: "read-config", content: "配置读取完成",
    status: "succeeded", is_error: false, background: true });
  await expect(firstProcess.locator(".tool-group-nm")).toContainText("个工具调用");
  await expect(secondProcess.locator(".turn-process-label")).toContainText("正在处理");
  await expect(firstProcess.locator(".turn-process-head")).toHaveAttribute("aria-expanded", "true");
  expect(await displayedOrder()).toEqual(beforeResult);

  replay({ type: "tool_result", tool_use_id: "check-build", content: "检查完成", status: "succeeded", is_error: false },
    ...text("last-reply", "unknown", "核对完成。"),
    { type: "turn_end", result: { subtype: "success", duration_ms: 62_000, is_error: false } },
    { type: "state", state: "idle" });
  await expect(turn.locator(".ai-meta").getByRole("button", { name: "复制", exact: true })).toBeVisible();
  expect(await displayedOrder()).toEqual([...beforeResult, "last-reply"]);
  await expect(firstProcess.locator(".turn-process-head")).toHaveAttribute("aria-expanded", "false");
  await expect(secondProcess.locator(".turn-process-head")).toHaveAttribute("aria-expanded", "false");
  await expect(firstProcess.locator(".turn-process-label")).toHaveText("已处理");
  await expect(secondProcess.locator(".turn-process-label")).toHaveText("已处理 1m 2s");
  await expect(firstProcess).toHaveCSS("border-top-width", "1px");
  await expect(secondProcess).toHaveCSS("border-top-width", "1px");
  expect(await original!.evaluate(node => node.isConnected)).toBe(true);
  expect(Math.abs((await paragraph.boundingBox())!.y - originalTop)).toBeLessThan(1);
});

test("Gemini classic completion holds the reading paragraph and honors a manually reopened process", async ({ page, hasTouch }) => {
  await useClassicProcess(page);
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const turnId = "gemini-fold-process";
  const turn = page.locator(`[data-turn-id="${turnId}"]`);
  const replay = (...events: Record<string, unknown>[]) =>
    relay.replayNarrative(...events.map(event => ({ turn_id: turnId, ...event })));
  const text = (id: string, channel: "unknown" | "thinking", value: string) => [
    { type: "assistant_msg_start", message_id: id, channel },
    { type: "delta", message_id: id, channel, text: value },
    { type: "assistant_msg_end", message_id: id, channel },
  ];
  const paragraphs = (label: string) => Array.from({ length: 36 },
    (_, index) => `${label} ${index + 1}。`).join("\n\n");
  replay(
    { type: "user_msg", msg_id: turnId, prompt: "检查构建记录" },
    { type: "turn_binding", msg_id: turnId },
    { type: "state", msg_id: turnId, state: "running" },
    ...text("intro", "unknown", "我先检查日志。"),
    ...text("long-thought", "thinking", paragraphs("核对构建记录")),
    ...text("reading", "unknown", "已经找到对应的构建记录。"),
    ...text("manual-thought", "thinking", "还要确认交付文件。"),
  );
  const auto = turn.locator('[data-process-detail-key="after:intro"]');
  const manual = turn.locator('[data-process-detail-key="after:reading"] .turn-process-head');
  await expect(auto.locator(".turn-process-head")).toHaveAttribute("aria-expanded", "true");
  await expect(manual).toHaveAttribute("aria-expanded", "true");
  await (hasTouch ? manual.tap() : manual.click());
  await expect(manual).toHaveAttribute("aria-expanded", "false");
  await (hasTouch ? manual.tap() : manual.click());
  await expect(manual).toHaveAttribute("aria-expanded", "true");

  replay(...text("details", "unknown", paragraphs("检查结果")));
  await expect(turn.getByText("检查结果 36。", { exact: true })).toBeAttached();
  const viewport = page.locator(".thread");
  const returnToLatest = page.locator(".scroll-bottom-btn");
  const gap = () => viewport.evaluate(node => node.scrollHeight - node.clientHeight - node.scrollTop);
  await expect.poll(async () => await returnToLatest.isVisible() || (await gap()) < 3).toBe(true);
  if (await returnToLatest.isVisible()) await (hasTouch ? returnToLatest.tap() : returnToLatest.click());
  await expect.poll(gap).toBeLessThan(3);
  const paragraph = turn.getByText("已经找到对应的构建记录。", { exact: true });
  const offset = () => paragraph.evaluate(node => node.getBoundingClientRect().top
    - node.closest(".thread")!.getBoundingClientRect().top);
  const targetOffset = 120;
  const delta = await offset() - targetOffset;
  expect(delta).toBeLessThan(-100);
  if (hasTouch) {
    await viewport.evaluate((node, distance) => {
      for (const [type, y] of [["touchstart", 140], ["touchmove", 220], ["touchend", 220]] as const) {
        if (type === "touchmove") node.scrollTop += distance;
        const touch = { identifier: 1, clientX: 160, clientY: y, target: node };
        const event = new Event(type, { bubbles: true, cancelable: true });
        Object.defineProperties(event, {
          touches: { value: type === "touchend" ? [] : [touch] },
          changedTouches: { value: [touch] },
        });
        node.dispatchEvent(event);
      }
    }, delta);
  } else {
    await viewport.hover();
    await page.mouse.wheel(0, delta);
  }
  await expect(returnToLatest).toBeVisible();
  await expect.poll(async () => Math.abs(await offset() - targetOffset)).toBeLessThan(3);
  const before = await offset();
  const samples = paragraph.evaluate(node => new Promise<number[]>(resolve => {
    const viewport = node.closest(".thread")!;
    const positions: number[] = [];
    const sample = () => {
      positions.push(node.getBoundingClientRect().top - viewport.getBoundingClientRect().top);
      if (positions.length >= 30) resolve(positions);
      else requestAnimationFrame(() => setTimeout(sample, 0));
    };
    sample();
  }));
  replay({ type: "turn_end", result: { subtype: "success", duration_ms: 1200, is_error: false } },
    { type: "state", state: "idle" });
  await expect(auto).toHaveAttribute("data-process-auto-collapsed", "true");
  await expect(manual).toHaveAttribute("aria-expanded", "true");
  await expect(manual).toContainText("已处理");
  const frames = [...await samples, await offset()];
  expect(Math.max(...frames.map(value => Math.abs(value - before))),
    JSON.stringify({ before, frames })).toBeLessThan(3);
});

test("Gemini earlier and latest completed turns keep their own history duration", async ({ page }, info) => {
  const relay = await mockRelay(page, true, true);
  relay.useOrderedHistory([227, 347].map((seconds, index) => {
    const ts = 1_790_000_000_000 + index * 86_400_000;
    const blocks = Array.from({ length: 24 }, (_, i) => ({
      message_id: `m-${index}-${i}`, done: true, sourceOrder: i,
      ...(i % 5 === 0 ? { kind: "text", text: "检查进度", channel: "thinking" }
        : { kind: "tool", tool_use_id: `t-${index}-${i}`, tool: "read",
          category: "file", title: "读取文件", input: {}, result: { content: "ok", is_error: false } }),
    }));
    return { id: `completed-${index}`, prompt: `核查第 ${index + 1} 组`,
      done: true, processDetailState: "present", detailEventCount: 116, detailLoaded: false,
      ts, doneTs: ts + seconds * 1000, durationMs: 0,
      blocks: [...blocks, { kind: "text", message_id: `a-${index}`, text: "核查完毕",
        sourceOrder: 100, channel: "final", done: true }] };
  }), {});
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.locator(".turn-process-label")).toHaveText(["已处理 3m 47s", "已处理 5m 47s"]);
  await page.screenshot({ path: info.outputPath("gemini-duration.png"), animations: "disabled" });
});

for (const style of ["classic", "compact"]) test(`Gemini ${style} restores source order when detail pages add work around retained replies`, async ({ page, hasTouch }) => {
  const classic = style === "classic";
  if (classic) await useClassicProcess(page);
  const relay = await mockRelay(page, true, true);
  const turnId = "gemini-ordered-history";
  const prompt = "回看一次交错的构建检查";
  const historyText = (id: string, text: string, sourceOrder: number) => ({
    kind: "text", message_id: id, text, sourceOrder, channel: "final", done: true,
  });
  const historyTool = { kind: "tool", message_id: "verify", tool_use_id: "verify",
    tool: "read", category: "file", title: "检查产物", input: {}, sourceOrder: 21, done: true };
  const envelope = { v: PROTOCOL_VERSION, sid, turn_id: turnId };
  const startedAt = 1_790_000_000, finishedAt = startedAt + 5;
  const delta = (message_id: string, text: string, channel: string, source_order: number) => ({
    ...envelope, type: "delta", message_id, text, channel, source_order,
  });
  const withUser = (...events: Record<string, unknown>[]) => [
    { ...envelope, type: "user_msg", msg_id: turnId, prompt, ts: startedAt },
    ...events,
    { ...envelope, type: "turn_end", ts: finishedAt, result: { subtype: "success", duration_ms: 0, is_error: false } },
  ];
  relay.useOrderedHistory([
    { id: turnId, prompt, done: true, processDetailState: "present", detailEventCount: 5,
      ts: startedAt * 1000, doneTs: finishedAt * 1000, durationMs: 0,
      blocks: [
        historyText("a", "已经读过配置。", 2),
        historyText("b", "找到输出目录了。", 10), ...(classic ? [historyTool] : []),
        historyText("c", "核对完成。", 30),
      ] },
  ], {
    "": { has_more: true, oldest_cursor: "3", events: withUser(
      delta("thought-late", "第二段之后的检查", "thinking", 15),
      { ...envelope, ...historyTool, type: "tool_use", source_order: 21 },
      { ...envelope, type: "tool_result", tool_use_id: "verify", content: "确认存在", is_error: false, source_order: 21 },
      delta("c", "核对完成。", "unknown", 30),
    ) },
    "3": { has_more: false, has_newer: true, newer_cursor: "6", events: withUser(
      delta("a", "已经读过配置。", "unknown", 2),
      delta("thought-early", "第一段之后的检查", "thinking", 6),
      delta("b", "找到输出目录了。", "unknown", 10),
    ) },
  });
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  const turn = page.locator(`[data-turn-id="${turnId}"]`);
  const displayedOrder = () => turn.locator(".assistant-answer-segment, .turn-process")
    .evaluateAll(nodes => nodes.map(node =>
      node.getAttribute("data-message-id") ?? node.getAttribute("data-process-detail-key")));
  if (!classic) {
    const process = turn.locator(".turn-process");
    const heading = process.locator(".turn-process-head");
    const answer = turn.locator(".assistant-answer-segment");
    await expect(heading).toHaveAttribute("aria-expanded", "false");
    await expect(answer).toHaveText("核对完成。");
    await expect(process.locator(".turn-process-label")).toHaveText("已处理 5s");
    const original = await heading.elementHandle();
    await (hasTouch ? heading.tap() : heading.click());
    await expect(process.locator(".process-commentary, .process-reasoning > summary, .tool-h"))
      .toHaveText(["已经读过配置。", /思考/, "找到输出目录了。", /读取/, /思考/]);
    await expect(process.getByText("加载更早过程")).toHaveCount(0);
    await expect(answer).toHaveText("核对完成。");
    expect(await original!.evaluate(node => node.isConnected)).toBe(true);
    await page.reload();
    await expect(heading).toHaveAttribute("aria-expanded", "false");
    await expect(answer).toHaveText("核对完成。");
    return;
  }
  const second = turn.locator('[data-process-detail-key="after:b"]');
  const head = second.locator(".turn-process-head");
  await expect(head).toHaveAttribute("aria-expanded", "false");
  await expect(second.locator(".turn-process-label")).toHaveText("已处理 5s");
  expect(await displayedOrder()).toEqual(["a", "b", "after:b", "c"]);
  const openedHeading = await head.elementHandle();
  await (hasTouch ? head.tap() : head.click());
  const earlier = second.getByRole("button", { name: "加载更早过程", exact: true });
  await expect(second).toContainText("第二段之后的检查");
  expect(await displayedOrder()).toEqual(["a", "b", "after:b", "c"]);
  await (hasTouch ? earlier.tap() : earlier.click());
  await expect(turn.locator('[data-process-detail-key="after:a"]')).toHaveCount(1);
  expect(await displayedOrder()).toEqual(["a", "after:a", "b", "after:b", "c"]);
  await expect(turn.locator('[data-process-detail-key="after:a"] .turn-process-label')).toHaveText("已处理");
  await expect(second.locator(".turn-process-label")).toHaveText("已处理 5s");
  await expect(second).toContainText("第二段之后的检查");
  await expect(head).toHaveAttribute("aria-expanded", "true");
  expect(await openedHeading!.evaluate(node => node.isConnected)).toBe(true);

  // The selected Gemini route survives a reload, including on phones with
  // the session drawer closed. No second session selection is required.
  await page.reload();
  await expect(second).toHaveCount(1);
  await expect(second.locator(".turn-process-label")).toHaveText("已处理 5s");
  expect((await displayedOrder()).filter(item => item !== "after:a")).toEqual(["a", "b", "after:b", "c"]);
});

test("Gemini replays the completion spark once on click or tap", async ({ page, hasTouch }) => {
  const relay = await mockRelay(page, true, true);
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();

  const completion = page.locator('[data-turn-id="test-turn"] .turn-done-mark');
  const spark = completion.getByRole("button", { name: "Gemini 已完成" });
  const resting = completion.locator(".engine-brand-icon.antigravity");
  const replay = completion.locator(".gemini-working-spark");
  await expect(resting).toBeVisible();
  await expect(spark).toBeVisible();
  await (hasTouch ? spark.tap() : spark.click());
  await expect(replay.locator("linearGradient")).toHaveCount(3);
  await expect.poll(() => replay.locator(":scope > use").count()).toBe(2);
  await expect(resting).toBeVisible();

  await (hasTouch ? spark.tap() : spark.press("Enter"));
  await expect(replay).toBeVisible();
  await expect(resting).toBeVisible();
  await page.emulateMedia({ reducedMotion: "reduce" });
  await (hasTouch ? spark.tap() : spark.click());
  await expect(resting).toBeVisible();
  await expect(replay).toHaveCount(0);
  expect(relay.seen.filter(cmd => ["query", "steer", "interrupt"].includes(String(cmd.type)))).toEqual([]);
});

test("Gemini keeps a background follow-up active until Stop is acknowledged", async ({ page, hasTouch }) => {
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  relay.followup();
  await expect(page.getByText("后台检查完成，结果已保存。")).toBeVisible();
  await expect(page.locator(".composer textarea")).toHaveAttribute("placeholder", /补充/);
  await expect(page.getByText(/Gemini 尚未确认续写结束/)).toBeVisible();
  const spark = page.locator(".turn-working .gemini-working-spark");
  await expect(spark).toHaveAttribute("width", "24");
  await expect(spark.locator("linearGradient")).toHaveCount(3);
  await expect.poll(() => spark.locator(":scope > use").count()).toBe(2);
  const stop = page.getByRole("button", { name: "停止", exact: true });
  await (hasTouch ? stop.tap() : stop.click());
  await expect.poll(() => relay.seen.some(cmd => cmd.type === "interrupt" && cmd.sid === sid)).toBe(true);
  await expect(page.locator(".composer textarea")).toHaveAttribute("placeholder", /输入/);
  await expect(spark).toHaveCount(0);
  await expect(page.getByText(/Gemini 尚未确认续写结束/)).toHaveCount(0);
  await expect(page.getByText("后台检查完成，结果已保存。")).toHaveCount(1);
  expect(relay.seen.some(cmd => cmd.type === "query")).toBe(false);
});

test("Gemini returns to idle after a native background completion", async ({ page }) => {
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const finish = relay.followup(false);
  await expect(page.locator(".composer textarea")).toHaveAttribute("placeholder", /补充/);
  finish();
  await expect(page.locator(".composer textarea")).toHaveAttribute("placeholder", /输入/);
  await expect(page.getByText("后台检查完成，结果已保存。")).toHaveCount(1);
  expect(relay.seen.some(cmd => cmd.type === "interrupt")).toBe(false);
});

test("Gemini accepts a normal message while waiting for a subagent", async ({ page, hasTouch }) => {
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const finish = relay.waitForSubagent();
  await expect(page.getByRole("status", { name: "会话状态：等待子代理" })).toBeVisible();
  await expect(page.locator(".thread .turn-working")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "停止", exact: true })).toHaveCount(0);
  const tasks = page.getByRole("button", { name: "后台任务，1 项进行中" });
  await (hasTouch ? tasks.tap() : tasks.click());
  await page.getByRole("dialog", { name: "后台任务" }).getByText("浏览器子代理").click();
  const detail = page.getByRole("complementary", { name: "协作代理详情" });
  await expect(detail.getByText("子代理记录")).toBeVisible();
  await expect(detail.locator(".turn-process .process-commentary")).toHaveText("先检查预览页面。");
  await expect(detail.locator(".turn-process")).not.toContainText("子代理记录");
  await expect.poll(() => relay.seen.filter(cmd => cmd.type === "get_agent_detail"))
    .toMatchObject([{ session_id: sid, run_id: "browser-worker" }]);
  await detail.getByRole("button", { name: "关闭协作代理详情" }).click();
  const draft = page.locator(".composer textarea");
  await expect(draft).toHaveAttribute("placeholder", /输入/);
  await draft.fill("再问一个问题");
  await draft.press("Enter");
  await expect.poll(() => relay.seen.filter(cmd => ["query", "steer", "interrupt"].includes(String(cmd.type))))
    .toMatchObject([{ type: "query", sid, prompt: "再问一个问题" }]);
  await expect(tasks).toBeVisible();
  finish();
  await expect(tasks).toHaveCount(0);
});

test("Gemini folds its process on a native background wait and shows new work on resume", async ({ page }) => {
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const turnId = "gemini-background-wait";
  const turn = page.locator(`[data-turn-id="${turnId}"]`);
  const replay = (...events: Record<string, unknown>[]) =>
    relay.replayNarrative(...events.map(event => ({ turn_id: turnId, ...event })));
  const text = (id: string, channel: "unknown" | "thinking", value: string) => [
    { type: "assistant_msg_start", message_id: id, channel },
    { type: "delta", message_id: id, channel, text: value },
    { type: "assistant_msg_end", message_id: id, channel },
  ];
  const child = { kind: "agent", item_id: "browser-wait-child", title: "浏览器子代理", turn_id: turnId };
  replay(
    { type: "user_msg", msg_id: turnId, prompt: "检查预览页面" },
    { type: "turn_binding", msg_id: turnId },
    { type: "state", state: "running", msg_id: turnId },
    ...text("before-wait", "unknown", "我把预览检查交给后台，等它回报。"),
    { type: "tool_use", tool_use_id: "preview-command", message_id: "preview-command", tool: "execute",
      category: "command", title: "启动预览进程", input: { CommandLine: "npm run preview", IsDaemon: true } },
    { type: "process", ...child, phase: "start", status: "running", background: true },
    { type: "background_process_sync", generation: "current-wrapper", items: [{ ...child, status: "running" }] },
  );
  const previous = turn.locator(".turn-process");
  const heading = previous.locator(".turn-process-head");
  const tasks = page.getByRole("button", { name: "后台任务，1 项进行中" });
  const waiting = page.getByRole("status", { name: "会话状态：等待子代理" });
  await expect(tasks).toBeVisible();
  await expect(heading).toContainText("正在处理");
  await expect(heading).toHaveAttribute("aria-expanded", "true");

  replay({ type: "state", state: "running", msg_id: turnId, phase: "waiting", detail: "等待子代理" });
  await expect(waiting).toBeVisible();
  await expect(heading).toHaveAttribute("aria-expanded", "false");
  await expect(heading).toContainText("已处理");
  await expect(tasks).toBeVisible();
  await expect(turn.locator(".ai-meta")).toHaveCount(0);

  replay(
    { type: "process", ...child, phase: "end", status: "succeeded", background: true },
    { type: "background_process_sync", generation: "current-wrapper", items: [] },
  );
  await expect(tasks).toHaveCount(0);
  await expect(waiting).toBeVisible();
  await expect(heading).toHaveAttribute("aria-expanded", "false");

  replay(
    { type: "state", state: "running", msg_id: turnId },
    { type: "tool_result", tool_use_id: "preview-command", status: "succeeded", content: "预览已结束", is_error: false },
    ...text("after-wait", "unknown", "收到检查结果，我再核对一次。"),
    ...text("resumed-thought", "thinking", "确认入口和静态资源都正常。"),
  );
  await expect(waiting).toHaveCount(0);
  await expect(heading).toHaveAttribute("aria-expanded", "true");
  await expect(previous.locator(".process-commentary")).toHaveText([
    "我把预览检查交给后台，等它回报。", "收到检查结果，我再核对一次。",
  ]);
  replay({ type: "turn_end", result: { subtype: "success", duration_ms: 1500, is_error: false } },
    { type: "state", state: "idle" });
  await expect(heading).toHaveAttribute("aria-expanded", "false");
});

test("snow effect persists across the Code composers and respects reduced motion", async ({ page }, info) => {
  const relay = await mockRelay(page, true, true);
  await page.route("**/api/voice-config", route => route.fulfill({ json: { transcription: true, speech: false } }));
  await page.emulateMedia({ reducedMotion: "no-preference", colorScheme: "dark" });
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const row = page.locator(".composer .inrow");
  const voice = row.locator(".voice-input");
  await expect(voice).toBeVisible();
  const surface = async () => {
    const box = (await row.boundingBox())!;
    return page.screenshot({ scale: "css", animations: "disabled", clip: {
      x: Math.round(box.x + box.width * .35), y: Math.round(box.y + box.height - 12),
      width: Math.round(box.width * .30), height: 7,
    } });
  };
  const shoulder = async (side: "left" | "right") => {
    const box = (await row.boundingBox())!;
    const png = await page.screenshot({ scale: "css", animations: "disabled", clip: {
      x: Math.round(side === "left" ? box.x + 4 : box.x + box.width - 17),
      y: Math.round(box.y + 4), width: 13, height: 9,
    } });
    return page.evaluate(async data => {
      const image = new Image();
      image.src = "data:image/png;base64," + data;
      await image.decode();
      const canvas = document.createElement("canvas");
      canvas.width = image.width;
      canvas.height = image.height;
      const context = canvas.getContext("2d")!;
      context.drawImage(image, 0, 0);
      const rgba = context.getImageData(0, 0, canvas.width, canvas.height).data;
      return Array.from(rgba).filter((_, index) => index % 4 === 0);
    }, png.toString("base64"));
  };
  const voiceBackground = () => voice.evaluate(button => getComputedStyle(button).backgroundColor);
  const originalSurface = await surface();
  const originalShoulders = { left: await shoulder("left"), right: await shoulder("right") };
  const originalVoice = await voiceBackground();
  const toggle = async () => {
    await page.getByRole("button", { name: "更多设置", exact: true }).click();
    await openAppearanceFromMenu(page, "阅读与输入");
    return page.getByRole("switch", { name: "雪景" });
  };
  const closeAppearance = () => page.getByRole("button", { name: "关闭设置", exact: true }).click();
  const toggleOn = await toggle();
  await expect(toggleOn).not.toBeChecked();
  await expect(page.locator(".composer-snow")).toHaveCount(0);
  await toggleOn.click();
  await closeAppearance();
  const snow = page.locator(".composer-snow");
  await expect(snow).toBeVisible();
  expect.soft((await surface()).equals(originalSurface), "snow preserves Gemini's painted gradient").toBe(true);
  for (const side of ["left", "right"] as const) {
    const wrappedPixels = (await shoulder(side))
      .filter((red, index) => red >= 170 && red >= originalShoulders[side][index] + 24);
    expect.soft(wrappedPixels.length, `snow follows the upper-${side} curve below the top edge`).toBeGreaterThan(5);
  }
  expect.soft(await voiceBackground()).toBe(originalVoice);
  expect.soft(await snow.locator("img").count()).toBe(0);
  await expect(snow.locator(".upper .composer-snow-rim-crystal")).toHaveCount(5);
  await expect(snow.locator(".lower .composer-snow-rim-crystal")).toHaveCount(4);
  const measureSnow = () => snow.evaluate(overlay => {
    const frame = overlay.parentElement!.getBoundingClientRect();
    const cap = overlay.querySelector(".composer-snow-cap")!.getBoundingClientRect();
    const field = overlay.querySelector(".composer-snow-field")!.getBoundingClientRect();
    const flakes = Array.from(overlay.querySelectorAll<HTMLElement>(".composer-snow-dot"))
      .filter(dot => getComputedStyle(dot).display !== "none");
    const left = Math.max(0, frame.left - 8);
    const right = Math.min(innerWidth, frame.right + 8);
    return {
      capHeight: frame.top - cap.top,
      horizontalOffset: Math.max(Math.abs(frame.left - cap.left), Math.abs(frame.right - cap.right)),
      flakeCount: flakes.length,
      rightmostFlake: Math.max(...flakes.map(dot => parseFloat(dot.style.getPropertyValue("--flake-x")))),
      clip: { x: left, y: field.top, width: right - left, height: frame.bottom - field.top + 4 },
    };
  });
  const frame = await measureSnow();
  await page.screenshot({ path: info.outputPath("snow-gemini.png"), clip: frame.clip });
  expect.soft(frame.capHeight).toBeCloseTo(4, 0);
  expect.soft(frame.horizontalOffset).toBeCloseTo(1, 0);
  expect.soft(frame.flakeCount).toBe(page.viewportSize()!.width <= 660 ? 24 : 48);
  expect.soft(frame.rightmostFlake).toBeGreaterThan(95);
  const input = page.locator(".inrow textarea");
  await input.fill("保留这段草稿。\n\n继续输入。");
  await expect(snow).toHaveAttribute("data-compact", "false");
  await expect(snow).toHaveAttribute("data-typing", "true");
  await expect(snow).not.toHaveAttribute("data-typing", "true");
  expect((await measureSnow()).capHeight).toBeCloseTo(4, 0);

  await input.fill("");
  await expect(voice).toBeVisible();
  const lightToggle = await toggle();
  await page.getByRole("button", { name: "配色与字体" }).click();
  await page.getByRole("button", { name: "浅色", exact: true }).click();
  await page.getByRole("button", { name: "阅读与输入" }).click();
  await lightToggle.click();
  await closeAppearance();
  await expect(snow).toHaveCount(0);
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  const lightSurface = await surface();
  const lightVoice = await voiceBackground();
  await (await toggle()).click();
  await closeAppearance();
  await expect(snow.locator(".composer-snow-dot").first()).toHaveCSS("background-color", "rgb(139, 181, 228)");
  expect.soft((await surface()).equals(lightSurface), "snow preserves Gemini's light gradient").toBe(true);
  expect.soft(await voiceBackground()).toBe(lightVoice);
  await page.screenshot({ path: info.outputPath("snow-gemini-light.png"), clip: (await measureSnow()).clip });

  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(snow.locator(".composer-snow-field")).toBeHidden();
  await expect(snow.locator(".composer-snow-cap")).toBeVisible();
  await page.reload();
  await expect(snow).toBeVisible();
  await page.getByRole("button", { name: "切换新会话引擎" }).click();
  await page.getByRole("menuitemradio", { name: "Codex", exact: true }).click();
  await expect(page.getByText("Gemini 发送的消息")).toBeVisible();
  relay.readyCodexReceiver();
  await expect(row.locator(".composer-snow")).toBeVisible();
  await expect(page.locator("html")).toHaveAttribute("data-engine", "codex");
  await expect(voice).toBeVisible();
  await page.emulateMedia({ reducedMotion: "no-preference", colorScheme: "dark" });
  await page.screenshot({ path: info.outputPath("snow-codex.png"), clip: (await measureSnow()).clip });
  await page.getByRole("button", { name: "切换新会话引擎" }).click();
  await page.getByRole("menuitemradio", { name: "Claude", exact: true }).click();
  await expect(page.locator(".newchat-inputbar .composer-snow")).toBeVisible();
  await expect(snow).toHaveCSS("--snow-white", "#f2f0ec");
  const toggleOff = await toggle();
  await expect(toggleOff).toBeChecked();
  await toggleOff.click();
  await expect(snow).toHaveCount(0);
});

test("Gemini moves a racing message into the confirmed queue once", async ({ page }) => {
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const finish = relay.waitForSubagent();
  const draft = page.locator(".composer textarea");
  await expect(page.getByRole("status", { name: "会话状态：等待子代理" })).toBeVisible();
  await draft.fill("等回报后再答");
  await draft.press("Enter");
  await expect.poll(() => relay.seen.some(cmd => cmd.type === "query")).toBe(true);
  const msgId = String(relay.seen.find(cmd => cmd.type === "query")!.msg_id);
  const launch = relay.queuedAfterSubagentReturn(msgId, "等回报后再答");
  await expect(page.locator(".queued").getByText("等回报后再答")).toBeVisible();
  await expect(page.getByText("等回报后再答", { exact: true })).toHaveCount(1);
  finish();
  launch();
  await expect(page.locator(".queued")).toHaveCount(0);
  await expect(page.getByText("等回报后再答", { exact: true })).toHaveCount(1);
  expect(relay.seen.filter(cmd => cmd.type === "query" && cmd.msg_id === msgId)).toHaveLength(1);
});

test("Gemini exposes its sign-in, read-only catalog and local clear command", async ({ page, hasTouch }) => {
  const relay = await mockRelay(page, true, false, true);
  const press = (control: Locator) => hasTouch ? control.tap() : control.click();
  await page.goto("/");
  await press(page.getByRole("button", { name: "切换新会话引擎" }));
  await press(page.getByRole("menuitemradio", { name: "Gemini" }));
  await expect(page.locator("html")).toHaveAttribute("data-engine", "antigravity");
  await press(page.getByRole("button", { name: "更多设置", exact: true }));
  await press(page.getByRole("button", { name: /^Gemini 登录/ }));
  const auth = page.getByRole("dialog", { name: "Gemini 登录" });
  await press(auth.getByRole("button", { name: "Google 个人账号" }));
  await expect(auth.getByText("Gemini 登录成功。")).toBeVisible();
  await expect.poll(() => relay.seen.find(cmd => cmd.type === "antigravity_auth" && cmd.method)).toMatchObject({
    engine: "antigravity", method: "oauth-personal",
  });
  await press(auth.getByRole("button", { name: "关闭Gemini 登录" }));
  const input = page.locator(".composer textarea");
  await input.fill("/extensions");
  await input.press("Enter");
  const extensions = page.getByRole("dialog", { name: "Extensions" });
  await expect(extensions.getByText("Fixture Review")).toBeVisible();
  await expect(extensions.getByRole("button", { name: "新建 Skill" })).toHaveCount(0);
  await press(extensions.getByRole("button", { name: "关闭" }));
  await input.fill("/clear");
  await input.press("Enter");
  await expect(page.locator(".newchat-input")).toBeVisible();
  expect(relay.seen.filter(cmd => cmd.type === "new_session" || cmd.type === "query")).toHaveLength(0);
});

test("Gemini slash controls open existing panels and use only advertised choices", async ({ page }) => {
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const input = page.locator(".composer textarea");
  const command = async (value: string) => {
    await input.fill(value);
    await input.press("Enter");
  };
  await command("/model");
  const models = page.getByRole("dialog", { name: "选择模型" });
  await expect(models.getByText("Gemini Pro", { exact: true })).toBeVisible();
  await models.getByRole("button", { name: "关闭选择模型" }).click();
  await command("/permissions");
  const permissions = page.getByRole("dialog", { name: "选择权限模式" });
  await expect(permissions.getByText("Plan", { exact: true })).toBeVisible();
  await permissions.getByRole("button", { name: "关闭选择权限模式" }).click();
  await command("/context");
  await expect(page.getByRole("dialog", { name: "上下文占用" })).toBeVisible();
  await expect(page.getByRole("button", { name: "上下文占用" })).toHaveAttribute("aria-expanded", "true");

  await command("/model unavailable-model");
  await expect(page.getByText("当前 Gemini 模型目录没有这个模型或思考档位。")).toBeVisible();
  await expect(input).toHaveValue("/model unavailable-model");
  expect(relay.seen.filter(cmd => cmd.type === "set_antigravity_option" || cmd.type === "query")).toHaveLength(0);

  await command("/model pro");
  await expect(page.getByTitle("选择模型", { exact: true })).toHaveText("Gemini Pro");
  await command("/model Extra");
  await expect(page.getByTitle("思考强度", { exact: true })).toHaveText("Extra");
  await command("/permissions acceptEdits");
  await expect(page.getByText("当前 Gemini 会话没有这个权限模式。")).toBeVisible();
  await command("/permissions plan");
  await expect(page.getByTitle("点击切换权限模式")).toContainText("Plan");
  expect(relay.seen.filter(cmd => cmd.type === "set_antigravity_option")
    .map(cmd => [cmd.sid, cmd.category, cmd.value])).toEqual([
    [sid, "model", "pro"], [sid, "thought_level", "extra"], [sid, "mode", "plan"],
  ]);
  expect(relay.seen.filter(cmd => cmd.type === "query")).toHaveLength(0);
});

test("Gemini opens its goal panel from the suggestion and submits the native command once", async ({ page, hasTouch }) => {
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const input = page.locator(".composer textarea");
  await input.fill("/go");
  const command = page.getByRole("listbox", { name: "命令" }).getByRole("button", { name: /\/goal/ });
  await (hasTouch ? command.tap() : command.click());
  const goal = page.getByRole("dialog", { name: "Gemini Goal" });
  await expect(goal.getByText("新目标", { exact: true })).toBeVisible();
  await expect(goal.locator("img.antigravity")).toBeVisible();
  const start = goal.getByRole("button", { name: "开始目标" });
  await expect(start).toBeDisabled();
  expect(relay.seen.filter(cmd => cmd.type === "query" || cmd.type === "set_goal")).toHaveLength(0);
  await goal.getByRole("textbox", { name: "目标内容" }).fill("修复预览\n桌面和手机端都通过");
  await (hasTouch ? start.tap() : start.click());
  await expect(goal).toHaveCount(0);
  await expect.poll(() => relay.seen.filter(cmd => cmd.type === "query")).toMatchObject([
    { sid, prompt: "/goal 修复预览\n桌面和手机端都通过" },
  ]);
  expect(relay.seen.some(cmd => cmd.type === "set_goal")).toBe(false);
});

test("Gemini colors carry through empty sessions, appearance and question dialogs", async ({ page, hasTouch }) => {
  const relay = await mockRelay(page, true, false, true);
  const press = (control: Locator) => hasTouch ? control.tap() : control.click();
  await page.goto("/");
  await press(page.getByRole("button", { name: "切换新会话引擎" }));
  await press(page.getByRole("menuitemradio", { name: "Gemini" }));
  await expect(page.locator(".thread-shell .empty .glyph img.antigravity")).toBeVisible();
  await expect(page.locator(".thread-shell .empty")).toContainText("查看 Gemini 命令");

  await press(page.getByRole("button", { name: "更多设置", exact: true }));
  await openAppearanceFromMenu(page);
  const picker = page.getByRole("dialog", { name: "设置", exact: true });
  const done = picker.getByRole("button", { name: "关闭设置", exact: true });
  await expect(picker.locator(".theme-picker-intro button[aria-pressed=true]")).toHaveCSS("border-bottom-color", "rgb(168, 199, 250)");
  await expect(picker.locator(".appearance-miniature.dark")).toHaveCSS("background-color", "rgb(17, 18, 22)");
  await press(picker.getByRole("button", { name: "浅色", exact: true }));
  await expect(picker.locator(".theme-picker-intro button[aria-pressed=true]")).toHaveCSS("border-bottom-color", "rgb(57, 95, 168)");
  await expect(page.locator(".centered-sheet-scrim")).toHaveCSS("background-color", "rgba(30, 43, 70, 0.34)");
  await press(done);

  relay.ask();
  const question = page.getByRole("dialog", { name: "操作确认" });
  await expect(question.locator(".question-dialog-title img.antigravity")).toBeVisible();
  await expect(question.getByText("Gemini 想确认一下")).toBeVisible();
  const submit = question.getByRole("button", { name: "提交回答" });
  const cancel = question.getByRole("button", { name: "取消请求" });
  await expect(submit).toHaveCSS("background-color", "rgb(57, 95, 168)");
  await expect(question.locator(".qa-footer")).toHaveCount(1);
  await expect(cancel).toBeVisible();
  expect((await cancel.boundingBox())?.y).toBeCloseTo((await submit.boundingBox())?.y ?? -1, 0);
  expect(await question.evaluate(node => getComputedStyle(node, "::backdrop").backgroundColor))
    .toBe("rgba(30, 43, 70, 0.34)");
  await press(cancel);
  await expect.poll(() => relay.seen.find(cmd => cmd.type === "answer_question")).toMatchObject({
    ask_id: "agy-approval", action: "cancel",
  });
});

for (const plan of ["Starter", "Pro"] as const) {
  test(`Gemini quota displays ${plan} native windows with a subscription badge`, async ({ page, hasTouch }) => {
    const relay = await mockRelay(page, true);
    relay.setQuotaPlan(plan);
    relay.holdQuota();
    const press = (control: Locator) => hasTouch ? control.tap() : control.click();
    await page.goto("/");
    await press(page.getByRole("button", { name: "切换新会话引擎" }));
    await press(page.getByRole("menuitemradio", { name: "Gemini" }));
    const pending = page.getByRole("button", { name: /账户额度：.*尚未同步/ });
    await expect(pending.locator(".usage-meter-line b")).toHaveText(["5h", "周"]);
    await expect.poll(() => relay.seen.some(cmd => cmd.type === "get_antigravity_quota")).toBe(true);
    relay.releaseQuota();
    const meter = page.getByRole("button", { name: /账户额度：.*每周额度剩余94%/ });
    await expect(meter).toBeVisible();
    await expect(meter.locator(".usage-meter-line")).toHaveCount(plan === "Starter" ? 1 : 2);
    await press(meter);
    const panel = page.getByRole("region", { name: "Gemini 账户额度" });
    await expect(panel.getByText(plan, { exact: true })).toBeVisible();
    await expect(panel.getByRole("button", { name: "刷新", exact: true })).toHaveCount(0);
    const groups = panel.locator(".usage-pop-group");
    await expect(groups.first().getByText("剩余 94%")).toBeVisible();
    await expect(groups.first().getByText("5 小时额度", { exact: true })).toHaveCount(plan === "Starter" ? 0 : 1);
    await expect(groups.last().getByText("剩余 100%")).toHaveCount(2);
    await expect(groups.last().locator(".usage-pop-window small")).toHaveCount(0);
  });
}

test("Gemini uses native model, effort, permission and slash options on desktop and mobile", async ({ page, hasTouch }, info) => {
  const relay = await mockRelay(page, true);
  if (!hasTouch) await page.setViewportSize({ width: 1280, height: 800 });
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.goto("/");
  await expect.poll(() => relay.seen.some(cmd => cmd.type === "hello")).toBe(true);
  await page.getByRole("button", { name: "切换新会话引擎" }).click();
  await page.getByRole("menuitemradio", { name: "Gemini" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-engine", "antigravity");
  await expect(page.locator(".engine-toggle")).toContainText("Gemini");
  await expect(page.locator(".engine-toggle img.antigravity")).toBeVisible();
  await expect(page.locator(".brand-mark img.antigravity")).toHaveCount(1);
  await expect(page.locator(".space-switch [role=tab]").first()).toBeDisabled();
  const newComposer = page.locator(".newchat-input");
  if (!(await newComposer.isVisible())) {
    const newButton = page.getByRole("button", { name: "新会话", exact: true });
    if (!(await newButton.isVisible())) await page.getByRole("button", { name: "打开会话列表" }).click();
    await newButton.click();
  }
  await expect(page.getByTitle("选择模型", { exact: true })).toContainText("Gemini 4 Neon (High)");
  await expect(page.getByTitle("选择思考强度", { exact: true })).toHaveCount(0);
  await newComposer.fill("/model Gemini Pro");
  await newComposer.press("Enter");
  await expect(page.getByTitle("选择思考强度", { exact: true })).toHaveText("默认");
  await newComposer.fill("/model extra");
  await newComposer.press("Enter");
  await expect(page.getByTitle("选择思考强度", { exact: true })).toHaveText("Extra");
  await newComposer.fill("/permissions Plan");
  await newComposer.press("Enter");
  await expect(page.getByTitle("选择权限模式", { exact: true })).toContainText("Plan");
  await newComposer.fill("/comp");
  await expect(page.getByRole("listbox", { name: "命令" }).getByText("/compact", { exact: true })).toBeVisible();
  const send = page.getByRole("button", { name: "开始", exact: true });
  await newComposer.fill("/goal");
  if (hasTouch) await send.tap();
  else await send.click();
  const goal = page.getByRole("dialog", { name: "Gemini Goal" });
  await expect(goal.getByRole("button", { name: "开始目标" })).toBeDisabled();
  await goal.getByRole("button", { name: "取消", exact: true }).click();
  expect(relay.seen.filter(cmd => cmd.type === "new_session")).toHaveLength(0);
  await newComposer.fill("/goal Verify the build");
  if (hasTouch) await send.tap();
  else await send.click();
  await expect.poll(() => relay.seen.filter(cmd => cmd.type === "new_session")).toMatchObject([{
    engine: "antigravity", model: "pro", antigravity_effort: "extra", antigravity_mode: "plan",
    prompt: "/goal Verify the build",
  }]);
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  await expect(page.locator(".composer .inrow")).toHaveCSS("background-image", /radial-gradient/);
  expect(relay.seen.some(cmd => cmd.engine === "antigravity" && cmd.space === "work")).toBe(false);

  relay.ask();
  await expect(page.locator(".qa-question")).toContainText("/tmp/fixture/note.txt");
  await expect(page.locator(".qa-approval-diff pre")).toBeVisible();
  await expect(page.locator(".qa-approval-diff pre")).toContainText("-before\n+after");
  await page.getByRole("button", { name: "Allow once" }).click();
  expect(relay.seen.some(cmd => cmd.type === "answer_question")).toBe(false);
  await page.getByRole("button", { name: "提交回答", exact: true }).click();
  await expect.poll(() => relay.seen.find(cmd => cmd.type === "answer_question")).toMatchObject({
    ask_id: "agy-approval", answers: ["Allow once"],
  });
  await expect(page.locator(".question-dialog")).toHaveCount(0);
  relay.draining();
  await page.getByRole("button", { name: "强制停止 Gemini" }).click();
  await expect.poll(() => relay.seen.find(cmd => cmd.type === "interrupt")).toMatchObject({ sid });
  expect(errors).toEqual([]);
  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 800 });
    if (width === 1280) {
      await page.getByRole("button", { name: "显示会话侧栏" }).click();
      await expect(page.locator(".brand-mark img.antigravity")).toBeVisible();
      const card = page.locator(".scard").filter({ hasText: "Gemini session" });
      const menuButton = card.getByRole("button", { name: "更多操作" });
      if (hasTouch) await menuButton.tap();
      else await menuButton.click();
      await page.getByRole("button", { name: "隐藏会话", exact: true }).click();
      await expect(card).toHaveCount(0);
      await page.getByRole("button", { name: /已隐藏/ }).click();
      await expect(menuButton).toHaveAttribute("aria-expanded", "false");
      if (hasTouch) await menuButton.tap();
      else await menuButton.click();
      await page.getByRole("button", { name: "恢复显示", exact: true }).click();
      await expect(page.getByRole("button", { name: /已隐藏/ })).toHaveCount(0);
      if (hasTouch) await menuButton.tap();
      else await menuButton.click();
      await page.getByRole("button", { name: "重命名", exact: true }).click();
      const rename = page.locator(".scard input");
      await rename.fill("Gemini renamed");
      await rename.press("Enter");
      await expect(page.locator(".scard").filter({ hasText: "Gemini renamed" })).toBeVisible();
    } else {
      await page.getByRole("button", { name: "cc-remote，收起会话列表" }).click();
    }
    await expect(page.locator(".engine-toggle")).toBeVisible();
    expect(await page.locator(".composer").evaluate(node => node.scrollWidth <= innerWidth)).toBe(true);
    await page.screenshot({ path: info.outputPath(`gemini-${width}.png`), animations: "disabled" });
  }
});

for (const style of ["classic", "compact"]) test(`returning to a running engine keeps the live tail and process visible (${style})`, async ({ page }) => {
  if (style === "classic") await useClassicProcess(page);
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const selectEngine = async (name: string) => {
    await page.getByRole("button", { name: "切换新会话引擎" }).click();
    await page.getByRole("menuitemradio", { name, exact: true }).click();
  };
  await selectEngine("Codex");
  await expect(page.getByText("Gemini 发送的消息")).toBeVisible();
  relay.useLongRunningHistory();
  await selectEngine("Gemini");
  const progress = style === "classic" ? page.getByText("实时检查还在继续。")
    : page.locator('[data-turn-id="engine-switch-active"] .process-reasoning > summary');
  await expect(progress).toBeVisible();
  await expect.poll(() => relay.seen.some(cmd => cmd.type === "get_turn_detail")).toBe(true);
  await selectEngine("Codex");
  await expect(page.getByText("Gemini 发送的消息")).toBeVisible();
  await page.evaluate(() => {
    // Exercise the first paint before the browser delivers the restored
    // scroll offset to the virtualizer, as can happen during a fast switch.
    let deferred = false;
    const delayOffsetNotification = (event: Event) => {
      const thread = event.target;
      if (document.documentElement.dataset.engine !== "antigravity"
          || !(thread instanceof HTMLElement) || !thread.classList.contains("thread")) return;
      event.stopImmediatePropagation();
      if (deferred) return;
      deferred = true;
      window.setTimeout(() => {
        window.removeEventListener("scroll", delayOffsetNotification, true);
        thread.dispatchEvent(new Event("scroll"));
      }, 75);
    };
    window.addEventListener("scroll", delayOffsetNotification, true);
    const frames: Array<{ gap: number; tail: boolean; spinner: boolean }> = [];
    Object.assign(window, { switchFrames: frames });
    const sample = () => {
      const thread = document.querySelector<HTMLElement>(".thread");
      if (document.documentElement.dataset.engine === "antigravity" && thread
          && thread.querySelector("[data-turn-id]") && getComputedStyle(thread).visibility === "visible") {
        const end = thread.querySelector('[data-turn-id="engine-switch-active"]')?.getBoundingClientRect();
        const viewport = thread.getBoundingClientRect();
        frames.push({ gap: thread.scrollHeight - thread.clientHeight - thread.scrollTop,
          tail: !!end && end.bottom > viewport.top && end.top < viewport.bottom,
          spinner: !!thread.querySelector(".process-detail-loading .process-spin") });
      }
      if (frames.length < 12) requestAnimationFrame(sample);
    };
    requestAnimationFrame(sample);
  });
  const previousReads = relay.seen.filter(cmd => cmd.type === "get_turn_detail").length;
  await selectEngine("Gemini");
  await expect(progress).toBeVisible();
  await expect.poll(() => relay.seen.filter(cmd => cmd.type === "get_turn_detail").length).toBeGreaterThan(previousReads);
  const frames = await page.waitForFunction(() => {
    const value = (window as Window & { switchFrames: { gap: number; tail: boolean; spinner: boolean }[] }).switchFrames;
    return value.length >= 12 ? value : null;
  }).then(handle => handle.jsonValue());
  expect.soft(frames.filter(frame => frame.spinner)).toHaveLength(0);
  expect.soft(frames.filter(frame => !frame.tail)).toHaveLength(0);
  expect(Math.max(...frames.map(frame => frame.gap))).toBeLessThan(2);
});

async function mockAnswerClipboard(page: Page) {
  await page.addInitScript(() => {
    let copied = "";
    Object.defineProperty(navigator, "clipboard", { value: {
      writeText: async (text: string) => { copied = text; }, readText: async () => copied,
    } });
  });
}

for (const style of ["compact", "classic"]) test(`Gemini ${style} compaction keeps the answer and its actions at every arrival position`, async ({ page }) => {
  if (style === "classic") await useClassicProcess(page);
  await mockAnswerClipboard(page);
  const relay = await mockRelay(page, true, true, false, true);
  await openGatewaySidebar(page);
  await page.locator(".scard", { hasText: "Gemini session" }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  for (const position of ["before", "between", "after", "legacy"]) {
    const id = "checkpoint-" + position;
    const turn = page.locator('[data-turn-id="' + id + '"]');
    const replay = (...events: Record<string, unknown>[]) =>
      relay.replayNarrative(...events.map(event => ({ turn_id: id, ...event })));
    const checkpoint = { type: "process", item_id: id + "-compact", kind: "compaction",
      phase: "end", status: "succeeded", title: "压缩上下文", summary: "请求输入 258,428 → 23,869 tokens" };
    const message = { message_id: id + "-answer", channel: "unknown" };
    const answer = turn.locator(".assistant-answer-segment");
    replay({ type: "user_msg", msg_id: id, prompt: "再审查一下修复" },
      { type: "turn_binding", msg_id: id }, { type: "state", state: "running", msg_id: id },
      { type: "tool_use", tool_use_id: id + "-read", message_id: id + "-read", tool: "read",
        category: "file", title: "Read example.ts", input: {} },
      { type: "tool_result", tool_use_id: id + "-read", status: "succeeded", is_error: false, content: "ok" });
    if (position === "before") replay(checkpoint);
    replay({ type: "assistant_msg_start", ...message }, { type: "delta", ...message, text: "两项修复" });
    await expect(answer).toHaveText("两项修复");
    if (position === "legacy") {
      // Older Wrappers closed the message as soon as they found a checkpoint.
      replay({ type: "assistant_msg_end", ...message }, checkpoint);
      message.message_id += "-suffix";
      replay({ type: "assistant_msg_start", ...message });
    } else if (position === "between") replay(checkpoint);
    replay({ type: "delta", ...message, text: "均通过。" });
    await expect(answer).toHaveText("两项修复均通过。");
    if (position === "after") replay(checkpoint);
    replay({ type: "assistant_msg_end", ...message },
      { type: "turn_end", result: { subtype: "success", duration_ms: 79000, is_error: false,
        antigravity_fork_point: position === "legacy" ? undefined : "agy-point-" + "e".repeat(32) } },
      { type: "state", state: "idle" });
    const head = turn.locator(".turn-process-head").last();
    await expect(head).toHaveAttribute("aria-expanded", "false");
    await expect(answer).toHaveText("两项修复均通过。");
    await page.evaluate(() => navigator.clipboard.writeText(""));
    await turn.locator(".ai-meta").getByRole("button", { name: "复制" }).click();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe("两项修复均通过。");
    await expect(turn.locator(".ai-meta").getByRole("button", { name: "派生" })).toHaveCount(position === "legacy" ? 0 : 1);
    await head.click();
    await expect(turn.locator(".turn-process").getByText("压缩上下文", { exact: true })).toHaveCount(1);
    await expect(turn.locator(".turn-process").getByText(/两项修复/)).toHaveCount(0);
  }
});

test("Gemini classic compaction joins legacy fragments on both sides of a tool without crossing gaps", async ({ page }) => {
  await useClassicProcess(page);
  await mockAnswerClipboard(page);
  const relay = await mockRelay(page, true, true);
  const text = (message_id: string, text: string, sourceOrder: number) =>
    ({ kind: "text", channel: "final", done: true, message_id, text, sourceOrder });
  const checkpoint = (item_id: string, sourceOrder: number) => ({ kind: "process", processKind: "compaction",
    phase: "end", status: "succeeded", done: true, title: "压缩上下文", item_id, sourceOrder });
  relay.useOrderedHistory([{ id: "legacy-classic", prompt: "检查配置", done: true, blocks: [
    text("intro", "先确认目录。", 0), checkpoint("gap", 1), // Omitted step at position 2.
    text("a", "我先检", 3), checkpoint("before", 4), text("b", "查配置。", 5),
    { kind: "tool", message_id: "read", tool_use_id: "read", tool: "read",
      category: "file", title: "读取配置", input: {}, sourceOrder: 6, done: true },
    text("c", "检查", 7), checkpoint("after", 8), text("d", "完毕。", 9),
  ] }], {});
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  const turn = page.locator('[data-turn-id="legacy-classic"]');
  const expected = ["先确认目录。", "我先检查配置。", "检查完毕。"];
  const replies = turn.locator(".assistant-answer-segment");
  await expect(replies).toHaveText(expected);
  await expect(replies.nth(1)).toHaveAttribute("data-message-id", "a");
  await turn.locator(".ai-meta").getByRole("button", { name: "复制" }).click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(expected.join("\n\n"));
});

test("Gemini compaction joins only adjacent fragments when replaying a history summary", async ({ page }) => {
  const relay = await mockRelay(page, true, true);
  const text = (message_id: string, text: string, sourceOrder: number) =>
    ({ kind: "text", channel: "final", done: true, message_id, text, sourceOrder });
  const checkpoint = (item_id: string, sourceOrder: number) => ({ kind: "process", processKind: "compaction",
    phase: "end", status: "succeeded", done: true, title: "压缩上下文", item_id, sourceOrder });
  relay.useOrderedHistory([{ id: "legacy-summary", prompt: "检查一下", done: true, processDetailState: "present",
    blocks: [
      text("intro", "先检查文件。", 0), // Omitted tool at position 1.
      checkpoint("before", 2), text("part1", "检查", 3), checkpoint("between", 4),
      text("part2", "完毕。", 5), checkpoint("after", 6),
    ] }], {});
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  const turn = page.locator('[data-turn-id="legacy-summary"]');
  await expect(turn.locator(".turn-process-head")).toHaveAttribute("aria-expanded", "false");
  await expect(turn.locator(".assistant-answer-segment")).toHaveText("检查完毕。");
  await expect(turn.getByText("先检查文件。")).toBeHidden();
});

test("Gemini compact activity keeps replies in order, collapses thinking and shows ACP actions", async ({ page }, info) => {
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const turnId = "gemini-compact";
  const turn = page.locator('[data-turn-id="gemini-compact"]');
  const replay = (...events: Record<string, unknown>[]) =>
    relay.replayNarrative(...events.map(event => ({ turn_id: turnId, ...event })));
  const text = (message_id: string, channel: string, text: string) => [
    { type: "assistant_msg_start", message_id, channel },
    { type: "delta", message_id, channel, text },
    { type: "assistant_msg_end", message_id, channel },
  ];
  const path = "/workspace/export/src/markdown/export.ts";
  const command = "npm test -- export --fixtures";
  const process = turn.locator(".turn-process");
  replay({ type: "user_msg", msg_id: turnId, prompt: "检查 Markdown 导出时标题重复的问题。" },
    { type: "turn_binding", msg_id: turnId }, { type: "state", msg_id: turnId, state: "running" },
    ...text("intro", "unknown", "我先检查导出逻辑，再验证样例。"),
    ...text("check", "thinking", "核对模板和正文。"),
    { type: "tool_use", tool_use_id: "read", message_id: "read", tool: "read", category: "file",
      title: "Read export.ts", input: { Path: path, file_paths: [path] } },
    { type: "tool_result", tool_use_id: "read", status: "succeeded", is_error: false, content: "return [header(title), body]" },
    { type: "tool_use", tool_use_id: "run", message_id: "run", tool: "execute", category: "command",
      title: "run_command", input: { CommandLine: command, toolSummary: "验证 8 组 Markdown 导出样例" } });
  await expect(process).toBeVisible();
  await expect(process.locator(".turn-process-head")).toHaveAttribute("aria-expanded", "true");
  await expect(process.locator(".claude-process-viewport")).toHaveCSS("max-height", "none");
  await expect(process.locator(".turn-process-controls")).toHaveCSS("position", "sticky");
  await expect(process.locator(".flow-busy")).toHaveText("进行中");
  await expect(process.locator(".process-reasoning-body")).toHaveCount(0);
  await expect(process).toHaveCSS("border-top-width", "0px");
  await expect(process.locator(".tool-h").last()).toContainText("正在运行命令");
  await expect(process.locator(".process-reasoning-body")).toHaveCount(0);
  replay({ type: "tool_result", tool_use_id: "run", content: "{output: PASS  markdown/export.test.ts\n8 passed, 8 total, exit_code: 0}", status: "succeeded", is_error: false, exit_code: 0 },
    ...text("final", "unknown", "修复了重复标题，8 组样例全部通过。"),
    { type: "turn_end", result: { subtype: "success", duration_ms: 62_000, is_error: false } },
    { type: "state", state: "idle" });
  await expect(process.locator(".turn-process-head")).toHaveAttribute("aria-expanded", "false");
  await expect(process.locator(".turn-process-label")).toHaveText("已处理 1m 2s");
  await expect(turn.locator(".assistant-answer-segment")).toHaveText("修复了重复标题，8 组样例全部通过。");
  await expect(turn.getByText("我先检查导出逻辑，再验证样例。")).toBeHidden();
  await page.screenshot({ path: info.outputPath("gemini-folded.png"), animations: "disabled", scale: "css" });
  await process.locator(".turn-process-head").click();
  await expect(process.locator(".process-commentary")).toHaveText("我先检查导出逻辑，再验证样例。");
  await page.screenshot({ path: info.outputPath("gemini-process.png"), animations: "disabled", scale: "css" });
  await expect(process.locator(".process-reasoning-body")).toHaveCount(0);
  await expect(process.locator(".tool-h").first()).toContainText("export.ts");
  await expect(process.locator(".tool-h").last()).toContainText("验证 8 组 Markdown 导出样例");
  await process.locator(".tool-h").last().click();
  await expect(process.locator(".dsh-command")).toContainText(command);
  await expect(process.locator(".dsh-command-output")).toContainText("8 passed");
  await expect(process.locator(".dsh-command-output")).not.toContainText("exit_code");
  await expect(process.locator(".tool-raw")).toHaveCount(0);
  expect(await process.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
  await process.locator(".dsh-command").scrollIntoViewIfNeeded();
  await page.screenshot({ path: info.outputPath("gemini-compact.png"), animations: "disabled", scale: "css" });
  await process.locator(".tool-h").first().click();
  await expect(process.locator(".activity-file")).toContainText("return [header(title), body]");
  await expect(process.locator(".activity-file-head bdi")).toHaveText(path);
  await page.getByRole("button", { name: "更多设置", exact: true }).click();
  await openAppearanceFromMenu(page, "会话与过程");
  const picker = page.getByRole("dialog", { name: "设置", exact: true });
  await expect(picker.getByRole("button", { name: "简洁", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(picker.getByRole("button", { name: "不限高" })).toHaveAttribute("aria-pressed", "true");
  await expect(picker.getByRole("switch", { name: "标题吸顶" })).toHaveAttribute("aria-checked", "true");
  await expect(picker.getByRole("switch", { name: "在顶栏显示提问记录" })).toHaveCount(0);
  await picker.locator(".proc-look").screenshot({ path: info.outputPath("gemini-appearance.png"), animations: "disabled", scale: "css" });
  await picker.getByRole("button", { name: "经典", exact: true }).click();
  await expect(picker.locator(".proc-sample .dsh-process")).toHaveCount(0);
  await expect(turn.locator(".turn-process:not(.dsh-process)")).toHaveCount(1);
  await expect(turn.locator(".assistant-answer-segment")).toHaveCount(2);
  await page.reload();
  await page.getByRole("button", { name: "更多设置", exact: true }).click();
  await openAppearanceFromMenu(page, "会话与过程");
  await expect(picker.getByRole("button", { name: "经典", exact: true })).toHaveAttribute("aria-pressed", "true");
});

test("Gemini compact renders single file edits, search results and failed commands", async ({ page }) => {
  const relay = await mockRelay(page, true, true);
  await page.goto("/");
  await page.getByRole("button", { name: /来自会话.*Gemini session/ }).click();
  await expect(page.getByText("Gemini 已就绪。")).toBeVisible();
  const id = "gemini-native-tools";
  const turn = page.locator('[data-turn-id="gemini-native-tools"]');
  const tool = (tool: string, category: string, input: object, result: object) => [
    { type: "tool_use", tool_use_id: tool, message_id: tool, tool, category, input },
    { type: "tool_result", tool_use_id: tool, status: "succeeded", is_error: false, content: "", ...result },
  ];
  relay.replayNarrative(...[
    { type: "user_msg", msg_id: id, prompt: "修改标题并检查" },
    { type: "turn_binding", msg_id: id }, { type: "state", msg_id: id, state: "running" },
    ...tool("edit", "file", { Path: "src/export.ts" }, { diff: "@@ -1 +1 @@\n-oldTitle\n+newTitle" }),
    { type: "assistant_msg_start", message_id: "next", channel: "unknown" },
    { type: "delta", message_id: "next", channel: "unknown", text: "再检查标题引用。" },
    { type: "assistant_msg_end", message_id: "next", channel: "unknown" },
    ...tool("search", "tool", { Query: "newTitle" }, { content: "src/export.ts:1:newTitle" }),
    ...tool("execute", "command", { CommandLine: "npm test", toolSummary: "运行测试" },
      { is_error: true, status: "failed", exit_code: 23, content: "{output: no access, exit_code: 23}" }),
    { type: "turn_end", result: { subtype: "success", is_error: false } }, { type: "state", state: "idle" },
  ].map(event => ({ turn_id: id, ...event })));
  const processes = turn.locator(".dsh-process");
  await expect(processes).toHaveCount(1);
  await expect(processes).toContainText("再检查标题引用。");
  await processes.locator(".turn-process-head").click();
  await processes.locator(".tool-h").first().click();
  await expect(turn.locator(".diff-add")).toContainText("newTitle");
  await processes.locator(".dsh-activity .tool-h").nth(1).click();
  await expect(turn.locator(".search-hit mark")).toHaveText("newTitle");
  await processes.locator(".tool-h").last().click();
  await expect(turn.locator(".claude-command-state")).toContainText("退出码 23");
  await expect(turn.locator(".dsh-command-output")).toHaveText("no access");
  await expect(turn.locator(".tool-raw")).toHaveCount(0);
});
