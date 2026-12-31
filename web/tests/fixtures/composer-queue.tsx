import { lazy, Suspense, useState } from "react";
import { createRoot } from "react-dom/client";
import { NewChatView } from "../../src/components/NewChatView";
import { Composer } from "../../src/components/Composer";
import { BtwPanel } from "../../src/components/BtwPanel";
import { AudioMessageAttachment } from "../../src/components/ChatMediaAttachment";
import { ComposerDraftStore, composerDraftKey } from "../../src/composer-drafts";
import { createRuntime, type PendingQuery, type Turn } from "../../src/reducer";
import type { QueryFile, State } from "../../src/protocol";
import "../../src/index.css";
import "../../src/App.css";

const params = new URLSearchParams(location.search);
const engine = params.get("engine") as "claude" | "codex" | "dsh" || "claude";
const side = params.has("side");
const work = params.has("work");
const fresh = params.has("new");
const voice = params.has("voice");
const media = params.has("media");
const editTurn = params.has("edit-turn");
const ChatView = lazy(() => import("../../src/components/ChatView").then(({ ChatView }) => ({ default: ChatView })));
const profiles = [
  { id: "cc_remote_work", allowed: true },
  { id: ":read-only", allowed: true },
  { id: ":workspace", allowed: true },
  { id: ":danger-full-access", allowed: true },
];
const sid = "queue-fixture";
const mediaMachine = "test-device";
export function Fixture() {
  const [activeSid, setActiveSid] = useState(sid);
  const [audioSource, setAudioSource] = useState("first");
  const draftKey = media ? composerDraftKey(mediaMachine, "code", "codex", fresh ? "new" : activeSid) : sid;
  const [visible, setVisible] = useState(true);
  const [state, setState] = useState<State>(voice || media || editTurn ? "idle" : "running");
  const [mediaTurn, setMediaTurn] = useState<Turn | null>(null);
  const [perm, setPerm] = useState(engine === "codex" ? "never" : work ? "acceptEdits" : "bypassPermissions");
  const [profile, setProfile] = useState<string | null>(work ? "cc_remote_work" : null);
  const [search, setSearch] = useState<"cached" | "live">("cached");
  const [queue, setQueue] = useState<PendingQuery[]>([]);
  const [failed, setFailed] = useState<PendingQuery[]>(params.has("failed-media") ? [{
    msg_id: "failed", prompt: "review these", queueState: "failed", reselectMedia: true,
    files: [{ filename: "notes.txt", data: "aGk=" }, { filename: "old.mp4", upload_id: "a".repeat(32) }],
  }] : []);
  const [events, setEvents] = useState<{ kind: string; prompt: string }[]>([]);
  const [drafts] = useState(() => {
    const store = new ComposerDraftStore();
    if (params.has("attachment")) store.set(sid, {
      input: "", images: [], pastes: [],
      files: [{ filename: "notes.txt", data: "aGk=" }],
    });
    return store;
  });
  const record = (kind: string, prompt = "") => {
    if (params.has("reject") && kind === "queue") return false;
    setEvents(current => [...current, { kind, prompt }]);
    return true;
  };
  const recordMedia = (prompt: string, files?: QueryFile[]) => {
    setMediaTurn({ id: "sent-media", prompt, blocks: [], done: true,
      files: files?.map(({ upload_id, ...file }) => ({ ...file, media_id: upload_id })) });
    return record("media", JSON.stringify(files));
  };
  const common = {
    draftKey, draftStore: drafts, engine, catalog: {},
    unconfirmedQueued: [], unconfirmedReplaceable: [],
    queueCapacity: params.has("full") ? { maxCount: 0 } : {}, replaceQueueCapacity: {},
    onInterrupt: () => record("stop"),
    onEnqueue: (query: PendingQuery) => {
      if (!record("queue", query.prompt)) return false;
      setQueue(current => [...current, { ...query, msg_id: String(current.length), queueKind: "queue", queueState: "queued" }]);
      return true;
    },
    onSetPending: (query: PendingQuery) => record("replace", query.prompt),
    onRemoveQueued: (query: PendingQuery) => (query.queueState === "failed" ? setFailed : setQueue)(
      current => current.filter(item => item !== query)),
    onInspectQueued: (query: PendingQuery) => record("inspect", query.prompt),
    onSetModel: () => record("model"), onSetEffort: () => {},
    onSetServiceTier: () => record("speed"), onSetAutoCompact: () => true,
  };
  const runtime = { ...createRuntime(), state, queue, model: "opus", effort: "high" };
  if (editTurn) {
    runtime.turns = [{ id: "edit-turn", prompt: "之前发过的侧聊消息", blocks: [], done: true }];
    runtime.external = params.has("read-only");
  }
  if (params.has("player")) return <>
    <button data-testid="swap-audio" onClick={() => setAudioSource("second")}>换源</button>
    <AudioMessageAttachment
      src={`/api/media/test-device/${audioSource}`}
      file={{ filename: "sample.wav", media_type: "audio/wav" }} />
  </>;
  return <>
    {params.has("switch-draft") && <button data-testid="switch-draft"
      onClick={() => setActiveSid(activeSid === sid ? "second-session" : sid)}>切会话</button>}
    <button data-testid="state" onClick={() => setState(state === "running" ? "idle" : "running")}>Toggle state</button>
    <output data-testid="events">{JSON.stringify(events)}</output>
    {params.has("reply") && <div style={{ height: 300, display: "flex" }}>
      <Suspense fallback={null}><ChatView sid={sid} voiceSpeech turns={[{
        id: "voice-reply", prompt: "说一句话", done: true, doneTs: Date.now(),
        blocks: [{ kind: "text", message_id: "answer", text: "你好，测试朗读。", done: true }],
      }]} /></Suspense>
    </div>}
    {mediaTurn && <div style={{ height: 240, display: "flex" }}>
      <Suspense fallback={null}><ChatView sid={sid} machineId={mediaMachine} turns={[mediaTurn]} /></Suspense>
    </div>}
    {fresh && <button data-testid="auth-remount" onClick={() => setVisible(value => !value)}>Toggle login</button>}
    {fresh ? visible && <NewChatView engine={engine} space={work ? "work" : "code"}
      voiceEnabled={voice}
      draftKey={draftKey} draftStore={drafts}
      cwd="/tmp" controlScopeKey={`${engine}:${work}:new`} onPickCwd={() => {}}
      onGetPermissionProfiles={() => record("catalog")} permissionProfiles={profiles}
      onSend={(prompt, _images, files, _collaboration, permission, permissionProfile, webSearch) =>
        media ? recordMedia(prompt, files) : record("create", JSON.stringify({ prompt, permission, permissionProfile, webSearch }))} />
      : side ? <BtwPanel {...common} voiceEnabled={voice} sid={sid} rt={runtime}
      chats={[{ sid, engine, title: "Test", state, needsAnswer: false }]}
      active="btw" hasArtifact={false} onTab={() => {}} onNew={() => {}}
      onSelect={() => {}} onCloseChat={() => {}}
      onSend={prompt => record("send", prompt)} onSteer={prompt => record("steer", prompt)}
      onAnswerQuestion={() => {}} onCollapse={() => {}} onDismissNotice={() => {}} />
      : <Composer {...common} voiceEnabled={voice} state={state} connState="connected" wrapperOnline
        queue={queue} pendingSend={null} failedDeferred={failed}
        surface={work ? "work" : undefined}
        model="opus" effort="high" perm={perm}
        permissionProfile={profile} permissionProfiles={profiles} webSearch={search}
        collaborationMode="default" editPrompt={null} onEditConsumed={() => {}}
        onSendQuery={(prompt, _images, files) => media ? recordMedia(prompt, files) : record("send", prompt)}
        onSteerQuery={prompt => record("steer", prompt)}
        onSetPerm={value => { record("permission", value); if (!params.has("reject-control")) setPerm(value); }}
        onSetPermissionProfile={value => { record("profile", value); if (!params.has("reject-control")) setProfile(value); }}
        onGetPermissionProfiles={() => record("catalog")}
        onSetWebSearch={value => { record("search", value); setSearch(value); }} onSetCollaborationMode={() => {}}
        onClear={() => {}} onContext={() => {}} contextReport={null}
        skills={[{ kind: "skill", id: "review", name: "review", description: "Review changes", enabled: true }]}
      />}
  </>;
}
createRoot(document.getElementById("root")!).render(<Fixture />);
