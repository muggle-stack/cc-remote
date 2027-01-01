import { ENGINE_LABELS, type Engine } from "../protocol";
import { btwActivity } from "../use-btw-activity";
import { safeDisplayName } from "../turn-notification";
import AsyncQuestionHost from "./AsyncQuestionDialog";
import { AsyncQuestionStore } from "../async-question-state";
import type { AsyncQuestionSource } from "../use-async-question-dismissals";
import { PanelFrame, PanelExpandButton } from "./RightPanelPresentation";
import { RightPanelPresentation } from "../right-panel-presentation";
import {
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ClipboardEvent,
  type RefObject,
  type SetStateAction,
} from "react";
import { PanelVisible, RetainedPanelData } from "../right-panel-presentation";
import { ChatView, type ChatViewHandle } from "./ChatView";
import type { useChatReadingMemory } from "../chat-reading-memory";
import { useTurnNavigationMarks } from "../use-turn-navigation";
import type { QueryAcceptanceResult } from "../outbox";
import { CommandSheet } from "./CommandSheet";
import { Icon } from "../icons";
import { SideChatIcon } from "./SideChatIcon";
import { SpeedPicker } from "./SpeedPicker";
import { PanelTabs, type RightPanelView } from "./PanelTabs";
import { NoticeStack } from "./NoticeStack";
import type {
  AppState,
  Artifact,
  PendingQuery,
  PreviewAuthorizationState,
  SessionRuntime,
} from "../reducer";
import { QuoteCard } from "./QuoteCard";
import { useDraftQuote } from "../use-draft-quote";
import type { ComposerDraft, ComposerDraftStore } from "../composer-drafts";
import { ImeSubmitGuard } from "../ime-submit";
import {
  classifyBusySubmit,
  shouldQueueOnTab,
  isComposerBusy,
  isInterruptSettling,
  isSettlingStopDisabled,
  type SendMode,
} from "../composer-submit";
import { canEnqueueQuery, type QueueCapacity } from "../runtime-drain";
import {
  effortNameForDisplay, modelsFor, parseSlash, type Catalog,
} from "../data";
import { QueuedQueryChip } from "./QueuedQueryChip";
import BackgroundTaskControl, { type RequestTaskParameters } from "./BackgroundTaskControl";
import type { InlineImageAsset } from "../inline-image-assets";
import {
  composePastePrompt,
  LONG_PASTE_THRESHOLD,
  makeComposerPaste,
} from "../composer-pastes";
import { PasteCards } from "./PasteCards";
import { uuid } from "../util";
import {
  activeTurnCandidateIds,
  displayActiveTurnOwnerId,
} from "../process-blocks";
import { PanelResizer } from "./PanelResizer";
import {
  autoCompactSelectionLabel,
  parseAutoCompactArgument,
  type AutoCompactSelection,
} from "../auto-compact";
import { AutoCompactControl } from "./AutoCompactControl";
import { QuestionSheet, type QuestionDraft } from "./QuestionSheet";
import { sessionControlLocksInput } from "../protocol";
import type { QueryImg, QueryFile } from "../protocol";
import { AttachmentPicker } from "./AttachmentPicker";
import { VoiceInputButton, VoiceInputStatus } from "./VoiceInputButton";
import { voiceInputAvailable } from "../use-voice-input";
import { useEditableVoiceDraft } from "../use-editable-voice-draft";
import { PendingImageAttachments } from "./PendingImageAttachments";
import { attachmentBytes, snapshotAttachmentFiles } from "../img";
import {
  readClipboardImport, resolveClipboardImport, insertClipboardText,
  type ClipboardImport,
} from "../clipboard-import";
import { useAttachmentDrop } from "../use-attachment-drop";
import { useClipboardPasteGuard } from "../use-clipboard-paste-guard";
import type { PasteReceipt } from "../clipboard-paste-guard";
import DshQuestions from "./DshQuestions";
import { DshWhale } from "./DshWhale";
import type { SavedSidechat } from "../use-dsh-sidechats";
import type { DshApiClient } from "../dsh-api";
import "./BtwPanel.css";
import "./DshSidechat.css";

interface Props {
  onOpenArtifacts?: () => void;
  voiceEnabled?: boolean;
  parentSid?: string | null;
  directory?: Pick<AppState, "btwByParentSid" | "btwCatalogReady" | "runtimes" | "sessions">;
  sid?: string;
  rt: SessionRuntime | undefined;
  engine: Engine;
  chats: Array<{
    sid: string;
    engine: Engine;
    title: string;
    readOnly?: boolean;
    state: "idle" | "running" | "interrupting" | "draining";
    needsAnswer: boolean;
  }>;
  opening?: boolean;
  openingError?: string;
  onDismissOpeningError?: () => void;
  focusRequested?: boolean;
  onFocusConsumed?: () => void;
  chatViewRef?: RefObject<ChatViewHandle | null>;
  navigation?: ReturnType<typeof useChatReadingMemory>;
  active: RightPanelView;
  hasArtifact: boolean;
  artifactKind?: Artifact["kind"];
  catalog: Catalog;
  draftKey: string;
  taskAlertScope?: string;
  draftStore: ComposerDraftStore;
  questionDrafts?: Map<string, QuestionDraft>;
  asyncQuestions?: AsyncQuestionStore;
  asyncQuestionSource?: AsyncQuestionSource;
  questionErrorRevision?: string | number;
  unconfirmedQueued: PendingQuery[];
  unconfirmedReplaceable: PendingQuery[];
  queueCapacity: QueueCapacity;
  replaceQueueCapacity: QueueCapacity;
  onTab: (v: RightPanelView) => void;
  onNew: () => void;
  saved?: SavedSidechat[];
  onRestore?: (sid: string) => void;
  onQuoteMain?: (text: string) => void;
  dshApi?: DshApiClient;
  onSelect: (sid: string) => void;
  onCloseChat: (sid: string) => void;
  onSend: (prompt: string, images?: QueryImg[], files?: QueryFile[]) => boolean;
  onSteer: (prompt: string, images?: QueryImg[], files?: QueryFile[]) => boolean;
  onReplyAsyncQuestion?: (prompt: string) => Promise<QueryAcceptanceResult> | null;
  onInterrupt: () => void;
  onEnqueue: (query: PendingQuery) => boolean;
  onSetPending: (query: PendingQuery) => boolean;
  onRemoveQueued: (query: PendingQuery) => void;
  onInspectQueued: (query: PendingQuery) => void;
  onSetModel: (model: string) => void;
  onRequestModels?: () => void;
  onSetEffort: (effort: string) => void;
  onSetServiceTier: (tier: string) => boolean;
  onSetAutoCompact: (selection: AutoCompactSelection) => boolean;
  onContext?: () => void;
  onOpenFile?: (path: string, line?: number) => void;
  onRequestTaskParameters?: RequestTaskParameters;
  imageAssets?: Record<string, InlineImageAsset>;
  onLoadImage?: (path: string, previewId?: string) => boolean;
  onAuthorizeImage?: (
    authorization: PreviewAuthorizationState,
    decision: "allow" | "deny",
  ) => boolean;
  onAnswerQuestion: (askId: string, answer: string | string[] | undefined,
    answers?: (string | string[])[]) => boolean | void;
  onCollapse: () => void;
  onDismissNotice: (noticeId: string) => void;
}

/** /btw side panel: a private mini-chat over an ephemeral session fork.
 *
 * Its draft, busy-send intent, queue and controls are all keyed by the explicit
 * fork sid supplied by App. Nothing here is allowed to follow the main
 * session's current focus.
 */
export function BtwPanel(props: Props) {
  const visible = useContext(PanelVisible);
  const live = useContext(RetainedPanelData);
  const p = live && props.sid ? { ...props, rt: live.runtimes[props.sid] } : props;
  const isDsh = p.engine === "dsh";
  const [managing, setManaging] = useState(false);
  const directory = p.parentSid ? p.directory : undefined;
  const otherGroups = Object.entries(directory?.btwByParentSid ?? {})
    .filter(([parent, group]) => parent !== p.parentSid && group.chats.length);
  const otherCount = otherGroups.reduce((n, [, group]) => n + group.chats.length, 0);
  const [showSaved, setShowSaved] = useState(false);
  const hasSaved = isDsh && !!p.saved?.length;
  const showHistory = hasSaved && (showSaved || (!p.sid && !p.opening));
  const [questionStore] = useState(() => p.asyncQuestions ?? new AsyncQuestionStore());
  const { expanded } = useContext(RightPanelPresentation);
  const draftKeyRef = useRef(p.draftKey);
  const [draft, setDraft] = useState<ComposerDraft>(
    () => p.draftStore.get(p.draftKey));
  const [sheetKind, setSheetKind] =
    useState<"models" | "efforts" | null>(null);
  const [autoCompactOpen, setAutoCompactOpen] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [importing, setImporting] = useState(false);
  const importingRef = useRef(false);
  const noticeTimerRef = useRef<number | null>(null);
  const taRef = useRef<HTMLTextAreaElement>(null);
  const composerWasFocused = useRef(false);
  useDraftQuote(p, setDraft);
  const pasteGuard = useClipboardPasteGuard(taRef, p.draftKey);
  const imeSubmitRef = useRef(new ImeSubmitGuard());
  const buttonSendTimerRef = useRef<number | null>(null);
  const input = draft.input;
  const { images, files, pastes } = draft;
  const chats = p.chats;
  const record = chats.some(chat => chat.sid === p.sid && chat.readOnly);
  const tabsRef = useRef<HTMLDivElement>(null);
  const selectedTabRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const strip = tabsRef.current;
    const tab = selectedTabRef.current;
    if (!visible || !strip || !tab) return;
    const reveal = () => {
      const viewport = strip.getBoundingClientRect();
      const selected = tab.getBoundingClientRect();
      if (selected.left < viewport.left) strip.scrollLeft += selected.left - viewport.left;
      else if (selected.right > viewport.right) strip.scrollLeft += selected.right - viewport.right;
    };
    reveal();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(reveal);
    observer.observe(strip);
    observer.observe(tab);
    return () => observer.disconnect();
  }, [visible, expanded, chats.length, p.sid]);
  const historyView = p.rt?.btwReplayView ?? p.rt;
  const turns = historyView?.turns ?? [];
  const marks = useTurnNavigationMarks(p.navigation ? historyView?.turns : undefined);
  const runtimeState = p.rt?.state ?? "idle";
  const inputLocked = record || (p.rt?.control
    ? sessionControlLocksInput(p.rt.control) : !!p.rt?.external);
  const lockReason = inputLocked
    ? p.rt?.control?.reason ?? "当前侧边对话仅供查看，暂时不能发送消息"
    : null;
  const inputLockedRef = useRef(inputLocked);
  inputLockedRef.current = inputLocked;
  // Keep an earlier tab's draft out of reach while the native fork is pending.
  const awaitingFirstChat = !!p.opening && (!p.sid || isDsh);
  const drafting = p.engine === "codex" && !p.sid && !!p.opening && !inputLocked;
  const composerDisabled = inputLocked || awaitingFirstChat || !p.sid;
  const activeTurnCandidates = activeTurnCandidateIds(
    turns,
    displayActiveTurnOwnerId(
      historyView?.liveOwner?.turnId,
      historyView?.acceptancePending,
    ),
    (historyView?.state ?? "idle") !== "idle" || historyView?.mirroredRunning === true
      || !!historyView?.acceptancePending,
  );
  const activeTurnId = activeTurnCandidates.length === 1
    ? activeTurnCandidates[0] : null;
  // The query outbox can be awaiting its first authoritative echo while the
  // last lifecycle frame still says idle. Treat that short acceptance window
  // as settling-busy so a second submit becomes pending/queued instead of
  // racing another Query against the same fork.
  const acceptancePending = !!p.rt?.acceptancePending;
  const submitState = runtimeState === "idle" && acceptancePending
    ? "draining" : runtimeState;
  const runtimeBusy = isComposerBusy(submitState);
  const busy = awaitingFirstChat || runtimeBusy;
  const hasText = input.trim().length > 0 || draft.pastes.length > 0;
  const hasAttachments = images.length > 0 || files.length > 0;
  const hasContent = hasText || hasAttachments;

  const { focusRequested, onFocusConsumed, opening, sid } = p;
  useEffect(() => {
    if (!visible || !focusRequested) return;
    // The first fork (or a new sibling) may arrive after the panel is visible.
    // If the user starts doing something else in that gap, discard the intent.
    if (opening && !drafting) {
      const cancel = () => onFocusConsumed?.();
      document.addEventListener("pointerdown", cancel);
      document.addEventListener("keydown", cancel);
      return () => {
        document.removeEventListener("pointerdown", cancel);
        document.removeEventListener("keydown", cancel);
      };
    }
    const textarea = taRef.current;
    const panel = textarea?.closest(".btw-panel");
    const otherOverlay = [...document.querySelectorAll<HTMLElement>(
      '[role="dialog"], [aria-modal="true"], dialog[open], [role="menu"]',
    )].some(node => node !== panel && !node.closest("[inert]") && node.getClientRects().length > 0);
    if (textarea && (sid || drafting) && !inputLocked && !otherOverlay) {
      // A reopened draft starts at its end; moving the mounted panel preserves
      // the user's existing caret/selection.
      if (!composerWasFocused.current) textarea.setSelectionRange(textarea.value.length, textarea.value.length);
      textarea.focus({ preventScroll: true });
    }
    onFocusConsumed?.();
  }, [visible, focusRequested, onFocusConsumed, opening, sid, inputLocked, drafting]);

  const updateDraft = useCallback((
    update: (current: ComposerDraft) => ComposerDraft,
  ) => {
    const key = draftKeyRef.current;
    setDraft((current) => {
      const next = update(current);
      p.draftStore.set(key, next);
      return next;
    });
  }, [p.draftStore]);
  const setInput = useCallback((next: SetStateAction<string>) => {
    updateDraft((current) => ({
      ...current,
      input: typeof next === "function" ? next(current.input) : next,
    }));
  }, [updateDraft]);
  const editPrompt = useCallback((prompt: string) => {
    updateDraft((current) => ({ ...current, input: prompt, quote: undefined, pastes: [] }));
    taRef.current?.focus({ preventScroll: true });
  }, [updateDraft]);

  useLayoutEffect(() => {
    if (draftKeyRef.current === p.draftKey) return;
    draftKeyRef.current = p.draftKey;
    setDraft(p.draftStore.get(p.draftKey));
    setSheetKind(null);
    setAutoCompactOpen(false);
    setNotice(null);
    if (noticeTimerRef.current !== null) {
      window.clearTimeout(noticeTimerRef.current);
      noticeTimerRef.current = null;
    }
  }, [p.draftKey, p.draftStore]);

  useEffect(() => {
    if (busy || inputLocked || !visible) setSheetKind(null);
    if (inputLocked || !visible) {
      setAutoCompactOpen(false);
      if (buttonSendTimerRef.current !== null) {
        window.clearTimeout(buttonSendTimerRef.current);
        buttonSendTimerRef.current = null;
      }
    }
  }, [busy, inputLocked, visible]);

  useEffect(() => () => {
    if (buttonSendTimerRef.current !== null) {
      window.clearTimeout(buttonSendTimerRef.current);
    }
    if (noticeTimerRef.current !== null) {
      window.clearTimeout(noticeTimerRef.current);
    }
  }, []);

  const flash = (message: string, duration = 2200) => {
    setNotice(message);
    if (noticeTimerRef.current !== null) {
      window.clearTimeout(noticeTimerRef.current);
    }
    noticeTimerRef.current = window.setTimeout(() => {
      noticeTimerRef.current = null;
      setNotice(null);
    }, duration);
  };
  const showVoice = !!p.voiceEnabled && !composerDisabled && voiceInputAvailable();
  const voice = useEditableVoiceDraft(showVoice && visible, p.draftKey, taRef, input, setInput, flash);
  const clearDraft = () => {
    voice.dismissAlternative();
    updateDraft(() => ({ input: "", images: [], files: [], pastes: [] }));
  };
  const onPickFiles = async (
    selected: FileList | File[] | null, clipboard?: ClipboardImport, paste?: PasteReceipt,
  ) => {
    if (composerDisabled) return;
    if (importingRef.current) { flash("附件正在导入，请稍候"); return; }
    const targetKey = draftKeyRef.current;
    importingRef.current = true;
    const finishImport = p.draftStore.beginImport();
    setImporting(true);
    try {
      // Capture the browser's FileList before the picker/drop event returns.
      const [{ pickFiles }, imported] = await Promise.all([
        import("../attachment-import"),
        clipboard ? resolveClipboardImport(clipboard)
          : Promise.resolve(snapshotAttachmentFiles(selected, images.length + files.length)),
      ]);
      const batch = await pickFiles(
        imported.files, images.length + files.length, attachmentBytes(images, files));
      if (paste && !pasteGuard.acceptAttachments(paste, batch)) return;
      const append = (current: ComposerDraft): ComposerDraft => ({
        ...current,
        images: [...current.images, ...batch.images],
        files: [...current.files, ...batch.files],
      });
      if (draftKeyRef.current === targetKey) updateDraft(append);
      else p.draftStore.set(targetKey, append(p.draftStore.get(targetKey)));
      const errors = [...imported.errors, ...batch.errors];
      if (errors.length && draftKeyRef.current === targetKey) flash(errors.join("；"), 10_000);
    } catch {
      if (draftKeyRef.current === targetKey) {
        flash("附件导入失败，请重新添加；已输入的文字会保留。", 10_000);
      }
    } finally {
      finishImport();
      importingRef.current = false;
      setImporting(false);
    }
  };
  const dragOver = useAttachmentDrop(visible ? taRef : null, composerDisabled || importing, onPickFiles);
  const onPaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    if (composerDisabled) return;
    const clipboard = readClipboardImport(event.clipboardData, images.length + files.length);
    const paste = pasteGuard.capture(event.currentTarget, clipboard);
    const { text } = clipboard;
    const attachments = clipboard.files.length || clipboard.images.length || clipboard.errors.length;
    if (!paste.acceptText) {
      event.preventDefault();
      if (!attachments) return;
    }
    if (!attachments && text.length <= LONG_PASTE_THRESHOLD) return;
    event.preventDefault();
    if (paste.acceptText && text.length > LONG_PASTE_THRESHOLD) {
      const paste = makeComposerPaste(text, uuid());
      updateDraft((current) => ({ ...current, pastes: [...current.pastes, paste] }));
    } else if (paste.acceptText && text) insertClipboardText(event.currentTarget, text, setInput);
    if (attachments) void onPickFiles(null, clipboard, paste);
  };
  const resetTaHeight = () => {
    if (taRef.current) taRef.current.style.height = "auto";
  };
  const grow = (element: HTMLTextAreaElement) => {
    element.style.height = "auto";
    element.style.height = Math.min(element.scrollHeight, 120) + "px";
  };
  useLayoutEffect(() => {
    if (visible && taRef.current) grow(taRef.current);
  }, [input, p.draftKey, lockReason, expanded, visible]);

  const submit = (value = taRef.current?.value ?? input, mode: SendMode = "steer") => {
    if (voice.active || awaitingFirstChat || !p.sid || inputLockedRef.current) return;
    if (importingRef.current) { flash("请等待附件导入完成"); return; }
    const command = parseSlash(value.trim());
    if (isDsh && (command?.slash === "side" || command?.slash === "btw")) {
      flash("请从主对话新建侧聊");
      return;
    }
    if (mode === "queue" && command
        && (["open", "autocompact"].includes(command.slash)
          || (command.slash === "fast" && p.engine === "codex"))) {
      flash("此命令请按 Enter 执行");
      return;
    }
    if (command?.slash === "fast" && p.engine === "codex") {
      if (p.onSetServiceTier("toggle")) {
        setInput("");
        resetTaHeight();
      } else flash("服务档位设置暂未发送，请稍后重试。");
      return;
    }
    if (command?.slash === "open") {
      flash("请在主会话打开文件目录。");
      setInput("");
      resetTaHeight();
      return;
    }
    if (command?.slash === "autocompact" && p.engine !== "dsh") {
      if (p.engine === "codex") {
        flash("请在 Codex 主会话设置压缩阈值。");
        setInput("");
        resetTaHeight();
        return;
      }
      if (!command.args) {
        p.onContext?.();
        setAutoCompactOpen(true);
        setInput("");
        resetTaHeight();
        return;
      }
      const parsed = parseAutoCompactArgument(command.args, p.rt?.contextReport?.model_max_tokens);
      if (!parsed.ok) {
        flash(parsed.error);
        return;
      }
      if (p.rt?.autoCompact && !p.rt.autoCompact.mutable) {
        flash("本机 Claude TUI 正在控制此会话，请在终端启动时设置。");
        return;
      }
      const queued = p.onSetAutoCompact(parsed.selection);
      flash(queued
        ? `正在应用自动压缩设置：${autoCompactSelectionLabel(parsed.selection)}`
        : "自动压缩设置暂未发送，请稍后重试。");
      setInput("");
      resetTaHeight();
      return;
    }
    if (!value.trim() && !draft.pastes.length && !hasAttachments) return;
    const composed = composePastePrompt(draft.pastes, value.trim(), false, draft.quote);
    if (!composed.ok) {
      flash(`消息内容超过上限（最多 ${composed.maxChars.toLocaleString()} 个字符）`);
      return;
    }
    const prompt = composed.prompt;
    const query: PendingQuery = {
      prompt, images: images.length ? images : undefined,
      files: files.length ? files : undefined,
    };
    if (runtimeBusy) {
      const action = classifyBusySubmit(
        submitState, mode,
        p.engine,
        prompt.length > 0 || hasAttachments);
      if (action === "noop") return;
      if (action === "steer") {
        if (p.onSteer(prompt, query.images, query.files)) {
          clearDraft();
          resetTaHeight();
        }
        return;
      }
      const unconfirmed = mode === "queue"
        ? p.unconfirmedQueued : p.unconfirmedReplaceable;
      const capacity = mode === "queue"
        ? p.queueCapacity : p.replaceQueueCapacity;
      if (!canEnqueueQuery(unconfirmed, query, capacity)) {
        flash("排队已满（最多 32 条 / 64 MiB），请先等待发送");
        return;
      }
      if (action === "enqueue") {
        if (!p.onEnqueue(query)) return;
      } else {
        if (!p.onSetPending(query)) return;
      }
      clearDraft();
      resetTaHeight();
      return;
    }
    if (!prompt && !hasAttachments) return;
    if (p.onSend(prompt, query.images, query.files)) {
      clearDraft();
      resetTaHeight();
    }
  };
  const requestButtonAction = () => {
    if (inputLockedRef.current || importingRef.current || buttonSendTimerRef.current !== null) return;
    buttonSendTimerRef.current = window.setTimeout(() => {
      buttonSendTimerRef.current = null;
      if (inputLockedRef.current || importingRef.current) return;
      const value = taRef.current?.value ?? input;
      // Stopping is an explicit button action. Empty Enter goes through submit
      // and remains a no-op.
      if (runtimeBusy && !value.trim() && pastes.length === 0 && !hasAttachments) {
        if (runtimeState === "running") p.onInterrupt();
        return;
      }
      submit(value);
    }, 0);
  };

  const modelList = modelsFor(p.engine, p.catalog);
  const model = p.rt?.model
    ? (modelList.find((candidate) => candidate.id === p.rt?.model)
      ?? { id: p.rt.model, name: p.rt.model, ds: "", ic: "cpu" })
    : null;
  const effortName = effortNameForDisplay(p.rt?.effort);
  const stopping = runtimeBusy && !hasContent;
  const interruptSettling = isInterruptSettling(submitState);
  const sendIcon = stopping ? "stop" : "send";
  const sendClass = "btw-send"
    + (stopping ? " interrupt" : "");
  const sendDisabled = composerDisabled || importing || voice.active
    || (!runtimeBusy && !hasContent)
    || isSettlingStopDisabled(submitState, hasContent);

  return (
    <PanelFrame className={"btw-panel" + (isDsh ? " dsh-sidechat" : "") + (expanded ? " btw-expanded" : "")}
      label="侧边对话" data-attachment-target="btw">
      <PanelResizer ariaLabel={isDsh ? "调整侧聊面板宽度" : "调整 BTW 面板宽度"} />
      <div className="btw-head">
        {p.hasArtifact
          ? <PanelTabs active={p.active} artifactKind={p.artifactKind}
              hasArtifact={p.hasArtifact} hasBtw dsh={isDsh}
              onTab={p.onTab} />
          : <div className="btw-titles">
              {isDsh ? <DshWhale size={20} playing={false} /> : <SideChatIcon />}
              <span className="btw-title">{isDsh ? "侧边对话" : "侧边聊天"}</span>
              {!isDsh && <span className="btw-engine-badge">
                {p.engine === "codex" ? "Codex" : "Claude"}
              </span>}
            </div>}
        {p.onOpenArtifacts && <button className="iconbtn" onClick={p.onOpenArtifacts}
          aria-label="打开侧聊 Artifacts" title="侧聊 Artifacts"><Icon name="archive" /></button>}
        {otherCount > 0 && <button className="iconbtn btw-manage"
          aria-label="管理侧聊" title="管理其他主会话的侧聊" aria-expanded={managing}
          onClick={() => setManaging(value => !value)}>
          <Icon name="layers" /><span>{otherCount}</span>
        </button>}
        {hasSaved && p.sid && <button className="iconbtn" aria-label="最近的侧聊" title="最近的侧聊"
          aria-expanded={showHistory} onClick={() => setShowSaved(value => !value)}>
          <Icon name="history" />
        </button>}
        <button className="iconbtn btw-new" onClick={() => { setShowSaved(false); p.onNew(); }}
          disabled={!!p.opening}
          aria-label="新建侧边对话" title="新建侧边对话"
          aria-keyshortcuts={isDsh ? "Meta+Alt+S Control+Alt+S" : undefined}>
          <Icon name="plus" />
        </button>
        <PanelExpandButton label="侧边对话" />
        <button className="iconbtn" onClick={p.onCollapse}
          aria-label="收起侧边对话" title="收起侧边对话">
          <Icon name="chevrons-right" />
        </button>
      </div>
      {managing && directory && otherCount > 0 && <section className="btw-directory" aria-label="管理侧聊">
        <strong>其他主会话的侧聊 · {otherCount}</strong>
        {otherGroups.map(([parent, { chats: siblings }]) => {
          const session = directory.sessions.find(item => item.session_id === parent);
          const name = safeDisplayName(session?.summary) ?? parent;
          return <div key={parent}>
            <div className="btw-directory-parent" title={parent}>
              {ENGINE_LABELS[siblings[0].engine]} · {name}
            </div>
            {siblings.map((chat, index) => {
              const rt = directory.runtimes[chat.sid];
              const prompt = (rt?.btwReplayView?.turns ?? rt?.turns)?.find(turn => turn.prompt.trim())?.prompt;
              const title = safeDisplayName(prompt) ?? `侧聊 ${index + 1}`;
              const active = btwActivity(chat, rt) !== "idle" || !!rt?.pendingSend || !!rt?.queue.length;
              const close = () => {
                const note = chat.engine === "dsh" ? "关闭后可从原会话重新打开，未发送的草稿将丢弃。"
                  : "此侧聊的内容和草稿将丢弃。";
                if (window.confirm(`确定关闭「${name}」中的「${title}」吗？\n${active ? "侧聊仍在工作。" : ""}${note}`)) {
                  p.onCloseChat(chat.sid);
                }
              };
              return <div className="btw-directory-row" key={chat.sid}>
                <span title={title}>{title}</span>
                {chat.readOnly && <small>只读</small>}
                {active && <small>运行中</small>}
                <button className="iconbtn" disabled={!directory.btwCatalogReady}
                  aria-label={`关闭 ${name} 的 ${title}`} onClick={close}><Icon name="close" size={14} /></button>
              </div>;
            })}
          </div>;
        })}
      </section>}
      {p.openingError && <div role="alert" className="btw-open-error">
        <span>{p.openingError}</span>
        <button className="iconbtn" aria-label="关闭侧聊提示" onClick={p.onDismissOpeningError}>
          <Icon name="close" size={14} />
        </button>
      </div>}
      {(chats.length > 0 || drafting) && (
        <div ref={tabsRef} className="btw-chat-tabs" role="tablist"
          aria-label="侧边对话列表">
          {chats.map((chat) => (
            <div ref={chat.sid === p.sid ? selectedTabRef : undefined} className={"btw-chat-tab-wrap"
              + (chat.sid === p.sid ? " active" : "")} key={chat.sid}>
              <button className="btw-chat-tab" role="tab"
                aria-selected={chat.sid === p.sid}
                title={chat.title}
                disabled={drafting}
                onClick={() => { setShowSaved(false); p.onSelect(chat.sid); }}>
                <span className={"btw-chat-state " + chat.state}
                  aria-hidden="true" />
                <span className="btw-chat-label">{chat.title}</span>
                {chat.readOnly && <small className="btw-record-badge">只读</small>}
                {chat.needsAnswer && (
                  <span className="btw-chat-question" title="等待回答">
                    待回答
                  </span>
                )}
              </button>
              <button className={"btw-chat-close" + (chat.engine === "dsh" ? " btw-chat-release" : "")}
                aria-label={`关闭 ${chat.title}`}
                disabled={drafting}
                title={chat.readOnly ? "从原设备删除这份侧聊记录"
                  : chat.engine === "dsh" ? "关闭侧聊，聊过的内容可在此重新打开" : "关闭并丢弃这个侧边对话"}
                onClick={() => p.onCloseChat(chat.sid)}>
                <Icon name="close" size={12} />
              </button>
            </div>
          ))}
          {drafting && <div className="btw-chat-tab-wrap active" ref={selectedTabRef}>
            <span className="btw-chat-tab" role="status">新侧聊</span>
          </div>}
        </div>
      )}
      <NoticeStack notices={p.rt?.notices ?? []}
        onDismiss={p.onDismissNotice} />
      {showHistory && <div className="dsh-side-history" aria-label="已关闭的侧聊">
        <h3>最近的侧聊</h3>
        {p.saved?.map(chat => <button key={chat.sid} disabled={p.opening}
          onClick={() => { setShowSaved(false); p.onRestore?.(chat.sid); }}>
          <Icon name="message" size={15} /><span>{chat.title}</span>
        </button>)}
      </div>}
      <div className="btw-body" hidden={showHistory && !p.sid}>
        {historyView?.truncated && <div className="btw-history-note" role="status">
          较早的部分过程已超出临时对话保留范围
        </div>}
        {awaitingFirstChat && !drafting
          ? <div className="btw-empty">
              {isDsh ? <DshWhale size={18} /> : <span className="thinking"><span/><span/><span/></span>}
              {" "}正在打开侧边对话…
            </div>
          : !p.sid && p.openingError ? null
          : (p.rt?.replaying || p.rt?.loading) && !p.rt?.btwReplayView
            ? <div className="btw-empty" role="status" aria-live="polite">
                {isDsh ? <DshWhale size={18} /> : <span className="thinking"><span/><span/><span/></span>}
                {" "}正在恢复侧边对话…
              </div>
          : turns.length === 0
            ? <div className="btw-empty">
                {record ? "暂时无法显示侧聊记录，请重新打开。" : isDsh ? <div className="dsh-side-intro">
                  <DshWhale size={28} playing={false} />
                  <strong>{p.sid ? "这里可以接着问" : "新建侧边对话"}</strong>
                  <span>{p.sid ? "已带入主对话的上下文，回复只留在这里。" : "点击上方的加号，沿用主对话的上下文。"}</span>
                </div> : p.sid || drafting
                  ? "问一个基于当前会话的侧边问题 —— 回答不会写进主线。"
                  : "暂无侧边对话。点 + 新建一个基于当前会话上下文的对话。"}
              </div>
            // Mount a cold replay only once its tail and bookmark targets are available.
            // Warm syncs keep that same ChatView mounted on the prior complete
            // view, then swap its data once without a blank/loading frame.
            : <ChatView key={p.sid} ref={p.chatViewRef} sid={p.sid ?? null} turns={turns}
                engine={p.engine}
                activeTurnId={activeTurnId}
                onQuoteMain={p.onQuoteMain}
                onEdit={visible && !composerDisabled ? editPrompt : undefined}
                onGetDiff={() => {}}
                onOpenFile={p.onOpenFile}
                imageAssets={p.imageAssets}
                onLoadImage={visible ? p.onLoadImage : undefined}
                onAuthorizeImage={p.onAuthorizeImage}
                initialReadingState={p.navigation?.initialReadingState}
                onReadingStateSave={p.navigation?.onReadingStateSave}
                completeArchive={!!p.navigation}
                turnNavigator={p.navigation ? {
                  scopeKey: p.draftKey,
                  label: "侧聊会话导航",
                  marks: marks && marks.length > 1 ? marks : [],
                  onJump: mark => p.chatViewRef?.current?.revealTurn(mark.id),
                } : undefined}
                pendingReplyId={p.rt?.acceptancePending}
                ambiguousActiveTurnIds={activeTurnCandidates.length > 1
                  ? activeTurnCandidates : []} />}
      </div>
      {visible && !inputLocked && p.dshApi && p.sid &&
        <DshQuestions key={p.draftKey} sid={p.sid} api={p.dshApi} />}
      {visible && !inputLocked && p.rt?.pendingQuestion && (
        <QuestionSheet
          key={JSON.stringify([p.draftKey, p.rt.pendingQuestion.ask_id])}
          draft={p.questionDrafts && p.sid ? {
            key: JSON.stringify([p.draftKey, p.rt.pendingQuestion.ask_id]),
            store: p.questionDrafts,
          } : undefined}
          engine={p.engine}
          timerTarget={p.dshApi && p.sid
            ? { sid: p.sid, ask: p.rt.pendingQuestion.ask_id, api: p.dshApi } : undefined}
          modelFallback={p.rt.pendingQuestion.model_fallback}
          errorRevision={p.questionErrorRevision}
          sessionLabel="侧边聊天"
          header={p.rt.pendingQuestion.header}
          question={p.rt.pendingQuestion.question}
          options={p.rt.pendingQuestion.options}
          allowText={p.rt.pendingQuestion.allow_text}
          secret={p.rt.pendingQuestion.secret}
          multiSelect={p.rt.pendingQuestion.multi_select}
          questions={p.rt.pendingQuestion.questions}
          onAnswers={(answers) => {
            const question = p.rt?.pendingQuestion;
            return question ? p.onAnswerQuestion(question.ask_id, undefined, answers) : false;
          }}
          onAnswer={(answer) => {
            const question = p.rt?.pendingQuestion;
            if (!question || p.onAnswerQuestion(question.ask_id, answer) === false) return false;
            if (answer === "编辑提问" && question.model_fallback?.original_prompt != null) {
              updateDraft(current => ({ ...current, input: question.model_fallback!.original_prompt! }));
            }
            return true;
          }}
        />
      )}
      {!record && p.engine === "codex" && p.sid && <AsyncQuestionHost key={p.draftKey}
        scope={p.draftKey} source={p.asyncQuestionSource} store={questionStore} turns={turns}
        pendingReplyId={p.rt?.acceptancePending}
        enabled={visible && !p.rt?.loading && !p.rt?.pendingQuestion && !awaitingFirstChat}
        onReply={acceptancePending
          || (p.rt?.control ? sessionControlLocksInput(p.rt.control) : p.rt?.external)
          || (runtimeState !== "idle" && runtimeState !== "running")
          ? undefined : p.onReplyAsyncQuestion} />}
      {record ? <div className="btw-composer btw-record-footer" role="status">
        侧聊已结束，仅供查看。点标签上的 × 可删除记录。
      </div> : <div className="btw-composer" hidden={isDsh && (!p.sid || awaitingFirstChat)}>
        {lockReason && <div className="btw-readonly-notice" role="status">{lockReason}</div>}
        {notice && <div className="btw-composer-notice">{notice}</div>}
        {!!p.rt?.backgroundProcesses.length && (
          <div className="runbar show">
            <BackgroundTaskControl key={p.draftKey} alertScope={p.taskAlertScope}
              alertSource={p.engine === "codex" ? p.asyncQuestionSource : undefined}
              processes={p.rt.backgroundProcesses}
              onOpenFile={p.onOpenFile} onRequestParameters={p.onRequestTaskParameters} />
          </div>
        )}
        {(
          (p.rt?.queue.length ?? 0) > 0
          || !!p.rt?.pendingSend
          || (p.rt?.failedDeferred.length ?? 0) > 0
        ) && (
          <div className="btw-queued">
            {[
              ...(p.rt?.pendingSend ? [p.rt.pendingSend] : []),
              ...(p.rt?.queue ?? []),
              ...(p.rt?.failedDeferred ?? []),
            ].map((query, index) => (
              <QueuedQueryChip query={query} key={query.msg_id ?? index}
                onOpen={p.onInspectQueued}
                onRemove={() => p.onRemoveQueued(query)} />
            ))}
          </div>
        )}
        {(hasAttachments || pastes.length > 0) && (
          <div className="attach show btw-pastes" role="group" aria-label="侧聊待发送附件">
            <PendingImageAttachments key={p.draftKey} images={images}
              onRemove={(index) => updateDraft(current => ({
                ...current, images: current.images.filter((_, candidate) => candidate !== index),
              }))} />
            {files.map((file, index) => <span key={index} className="attach-file">
              <Icon name="read" size={14} /><span className="attach-fn" title={file.filename}>{file.filename}</span>
              <button type="button" className="attach-x" aria-label={`移除 ${file.filename}`}
                onClick={() => updateDraft(current => ({
                  ...current, files: current.files.filter((_, candidate) => candidate !== index),
                }))}><Icon name="close" size={12} /></button>
            </span>)}
            <PasteCards pastes={pastes}
              disabled={composerDisabled}
              onChange={(pastes) => updateDraft((current) => ({
                ...current, pastes,
              }))} />
          </div>
        )}
        <div className="btw-input-card">
          {!voice.active && voice.alternative && <div className="btw-voice-review">
            <details>
              <summary>识别结果改写了前文，查看未合入的转写</summary>
              <div>{voice.alternative}</div>
            </details>
            <button type="button" className="iconbtn" aria-label="收起并丢弃转写原文"
              onClick={voice.dismissAlternative}><Icon name="close" size={14} /></button>
          </div>}
          {voice.active && <div className="btw-voice">
            <VoiceInputStatus stage={voice.stage} />
            <span>追加到末尾</span>
            <span className="btw-voice-segment">{voice.transcript.slice(-36)}</span>
          </div>}
          {draft.quote && <QuoteCard key={"quote:" + p.draftKey} text={draft.quote}
            onRemove={() => updateDraft(current => ({ ...current, quote: undefined }))} />}
          <div className="btw-input">
            <AttachmentPicker key={p.draftKey} onPick={onPickFiles}
              disabled={composerDisabled || importing} />
            <textarea
              ref={taRef}
              data-btw-composer
              onFocus={() => { composerWasFocused.current = true; }}
              value={input}
              placeholder={lockReason ?? (drafting ? "先输入问题，侧聊就绪后可发送" : awaitingFirstChat ? "正在打开…"
                : runtimeBusy
                  ? "补充当前任务…"
                  : isDsh ? "在侧聊中提问" : "问点什么")}
              rows={1}
              disabled={composerDisabled && !drafting}
              onChange={(event) => {
                setInput(event.target.value);
                grow(event.target);
              }}
              onCompositionStart={() => {
                imeSubmitRef.current.startComposition();
                voice.setComposing(true);
              }}
              onCompositionEnd={(event) => {
                imeSubmitRef.current.endComposition();
                setInput(event.currentTarget.value);
                voice.setComposing(false);
              }}
              onPaste={onPaste}
              onKeyDown={(event) => {
                if (voice.active || imeSubmitRef.current.isComposingInput(event.nativeEvent)) return;
                if (shouldQueueOnTab(event, submitState,
                    !!event.currentTarget.value.trim() || hasAttachments || pastes.length > 0)) {
                  event.preventDefault();
                  submit(event.currentTarget.value, "queue");
                  return;
                }
                if (!imeSubmitRef.current.shouldSubmitKey({
                  key: event.key,
                  shiftKey: event.shiftKey,
                  isComposing: event.nativeEvent.isComposing,
                  keyCode: event.nativeEvent.keyCode,
                })) return;
                event.preventDefault();
                submit(event.currentTarget.value);
              }}
            />
            {showVoice && <VoiceInputButton key={"voice:" + p.draftKey} stage={voice.stage}
              start={voice.start} release={voice.release} cancel={voice.cancel}
              disabled={voice.stage === "idle" && (importing || voice.active)} />}
            <button className={sendClass}
              onPointerDown={() => {
                if (imeSubmitRef.current.shouldCommitBeforeButtonSubmit()) {
                  taRef.current?.blur();
                }
              }}
              onClick={requestButtonAction}
              disabled={sendDisabled}
              aria-label={interruptSettling && stopping
                ? "正在停止" : stopping ? "停止" : "发送"}>
              <Icon name={sendIcon} size={18} />
            </button>
          </div>
        </div>
        <div className="btw-controls">
          <span>{drafting ? "正在打开侧边对话…" : isDsh ? "DeepSeek" : "BTW 设置"}{submitState === "running" && <span className="btw-queue-hint"> · Tab 排队</span>}</span>
          <button className="hint-ctl" onClick={() => { p.onRequestModels?.(); setSheetKind("models"); }}
            disabled={inputLocked || busy || !p.sid}>{model?.name
              ?? (p.sid && p.rt ? "选择模型" : "模型读取中")}</button>
          <button className="hint-ctl" onClick={() => setSheetKind("efforts")}
            disabled={inputLocked || busy || !p.sid}>{effortName ?? "强度读取中"}</button>
          {p.engine === "codex" && <SpeedPicker
            model={p.rt?.model} catalog={p.catalog} value={p.rt?.serviceTier}
            scopeKey={p.sid ?? ""} disabled={composerDisabled}
            onRefresh={p.onRequestModels}
            onChange={(tier) => {
              if (!p.onSetServiceTier(tier)) flash("速度设置暂未发送，请稍后重试。");
            }} />}
        </div>
      </div>}
      {dragOver && <div className="drop-overlay drop-overlay-btw" aria-hidden="true">
        <div className="drop-card">
          <span className="dc-ic"><Icon name="paperclip" size={32} /></span>
          <div className="dc-tx">添加到侧边对话</div>
          <div className="dc-sub">松开以添加图片或文件</div>
        </div>
      </div>}
      <CommandSheet
        open={sheetKind !== null}
        kind={sheetKind ?? "models"}
        engine={p.engine}
        catalog={p.catalog}
        onRequestModels={p.onRequestModels}
        currentModel={p.rt?.model}
        currentEffort={p.rt?.effort}
        onClose={() => setSheetKind(null)}
        onPickModel={(nextModel) => {
          if (!busy && !inputLockedRef.current) p.onSetModel(nextModel);
          setSheetKind(null);
        }}
        onPickEffort={(nextEffort) => {
          if (!busy && !inputLockedRef.current) p.onSetEffort(nextEffort);
          setSheetKind(null);
        }}
      />
      {autoCompactOpen && <>
        <div className="scrim show"
          onClick={() => setAutoCompactOpen(false)} />
        <div className="sheet auto-compact-sheet show"
          role="dialog" aria-label="BTW 自动压缩">
          <div className="sheet-grip" />
          <div className="sheet-title">BTW 自动压缩</div>
          <div className="sheet-scroll">
            <AutoCompactControl value={{
              mode: p.rt?.autoCompact?.mode ?? "inherit",
              thresholdTokens: p.rt?.autoCompact?.threshold_tokens ?? null,
            }} state={p.rt?.autoCompact}
              modelMaxTokens={p.rt?.contextReport?.model_max_tokens}
              rawMaxTokens={p.rt?.contextReport?.raw_max_tokens}
              effectiveThresholdTokens={p.rt?.contextReport?.auto_compact_threshold_tokens}
              disabled={inputLocked || !p.sid}
              onChange={(selection) => {
                if (inputLockedRef.current) return;
                if (!p.onSetAutoCompact(selection)) {
                  flash("自动压缩设置暂未发送，请稍后重试。");
                }
              }} />
          </div>
        </div>
      </>}
    </PanelFrame>
  );
}
