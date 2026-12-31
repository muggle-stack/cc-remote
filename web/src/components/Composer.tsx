import type { Engine } from "../protocol";
import type { AntigravityQuotaView } from "../antigravity-quota";
import type { DshRead } from "../dsh-api";
import type { DshItem } from "../protocol";
import { useDshReferences } from "./DshReferences";
import type { AntigravityState, DshState, DshCommandResult } from "../protocol";
import { dshCommandMatches } from "../dsh-commands";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  lazy,
  Suspense,
  useRef,
  useState,
  type ReactNode,
  type ClipboardEvent,
  type SetStateAction,
} from "react";
import type {
  State, QueryImg, QueryFile, ContextReport, StatusReport,
  StatusRateLimit,
  CollaborationModeName, SessionControl, EngineCapabilityKind,
  EngineCapabilityItem, PermissionProfileInfo, AutoCompact, CodexContext,
} from "../protocol";
import { presentLegacyExternalControl, presentSessionControl, sessionControlHasOtherWriter } from "../session-control-ui";
import type { ConnState } from "../ws";
import type { ConnectionPhase } from "../header-feedback";
import { Icon } from "../icons";
import { AttachmentDropOverlay, AttachmentPicker } from "./AttachmentPicker";
import { parseContextCapacity } from "../codex-context";
const CodexContextControl = lazy(() => import("./CodexContextControl"));
import {
  clientSlashesFor, isClientSlash, isGeminiGoalCommand, parseSlash, routeComposerInput, slashToken,
  matchCommands, matchSkills, skillToken,
  modelsFor, effortNameForDisplay, permsFor, dshPermissionLabel, antigravityPermissions, antigravityEfforts,
  antigravityChoice, antigravityModelArgument,
  permissionProfileLabel, type Catalog,
} from "../data";
const CommandSheet = lazy(() => import("./CommandSheet").then(m => ({ default: m.CommandSheet })));
const GeminiGoalDialog = lazy(() => import("./GeminiGoalDialog"));
import { attachmentBytes, snapshotAttachmentFiles } from "../img";
import { useAttachmentDrop } from "../use-attachment-drop";
import { useClipboardPasteGuard } from "../use-clipboard-paste-guard";
import type { PasteReceipt } from "../clipboard-paste-guard";
import {
  readClipboardImport, resolveClipboardImport, insertClipboardText,
  type ClipboardImport,
} from "../clipboard-import";
import type { PendingQuery } from "../reducer";
import { canEnqueueQuery, type QueueCapacity } from "../runtime-drain";
import { ImeSubmitGuard } from "../ime-submit";
import {
  classifyBusySubmit,
  shouldQueueOnTab,
  isComposerBusy,
  isInterruptSettling,
  isSettlingStopDisabled,
  type SendMode,
} from "../composer-submit";
import { QuoteCard } from "./QuoteCard";
import { useDraftQuote } from "../use-draft-quote";
import type { ComposerDraft, ComposerDraftStore } from "../composer-drafts";
import {
  composePastePrompt,
  LONG_PASTE_THRESHOLD,
  makeComposerPaste,
} from "../composer-pastes";
import { PendingImageAttachments } from "./PendingImageAttachments";
import { ChatMediaUploadProgress, DraftFileAttachments } from "./ChatMediaAttachment";
import { useChatMediaUpload } from "../use-chat-media-upload";
import type { ComposerReadout } from "../composer-readout-cache";
import { QueuedQueryChip } from "./QueuedQueryChip";
import { UsageMeter } from "./UsageMeter";
import { VoiceInputButton, VoiceInputStatus } from "./VoiceInputButton";
import { useVoiceInput, voiceInputAvailable } from "../use-voice-input";
const SpeedPicker = lazy(() => import("./SpeedPicker").then(m => ({ default: m.SpeedPicker })));
import { PasteCards } from "./PasteCards";
import { uuid } from "../util";
import {
  normalizeAutoCompactSelection,
  parseAutoCompactArgument,
  type AutoCompactSelection,
} from "../auto-compact";

const DshReferences = lazy(() => import("./DshReferenceList"));
const AutoCompactControl = lazy(() => import("./AutoCompactControl"));
const ContextPopover = lazy(() => import("./ContextPopover"));
const DshCommandFeedback = lazy(() => import("./DshCommandFeedback"));
const ComposerSnow = lazy(() => import("./ComposerSnow"));

export type SidechatDraft = { text: string; onTransferred: () => void };

interface Props {
  maintenance?: boolean;
  voiceEnabled?: boolean;
  snowEffect?: boolean;
  dsh?: DshState;
  antigravity?: AntigravityState;
  dshSid?: string;
  readDsh?: DshRead;
  dshCommandResult?: DshCommandResult;
  onDshCommand?: (line: string, images?: QueryImg[], files?: QueryFile[]) => string | null;
  draftKey: string;
  draftStore: ComposerDraftStore;
  backgroundTasks?: ReactNode;
  waitingForSubagents?: boolean;
  protectBackgroundSubagents?: boolean;
  surface?: "code" | "work";
  state: State | null;
  sessionOpenError?: string | null;
  onRetryOpen?: () => void;
  /** Last state available for rendering while the Wrapper confirms focus. */
  retainedState?: State | null;
  connState: ConnState;
  wrapperOnline: boolean;
  connectionPhase?: ConnectionPhase | null;
  queue: PendingQuery[];
  pendingSend: PendingQuery | null;
  failedDeferred: PendingQuery[];
  unconfirmedQueued: PendingQuery[];
  unconfirmedReplaceable: PendingQuery[];
  queueCapacity: QueueCapacity;
  replaceQueueCapacity: QueueCapacity;
  model: string;
  effort: string;
  cachedReadout?: ComposerReadout;
  autoCompact?: AutoCompact | null;
  perm: string;
  permissionProfile: string | null;
  permissionProfilePending?: boolean;
  permissionProfiles: PermissionProfileInfo[] | null;
  webSearch: "cached" | "live" | null;
  collaborationMode: CollaborationModeName;
  serviceTier?: string | null;
  control?: SessionControl | null;
  // A native `claude`/`codex` in the terminal owns this session and is appending to
  // its transcript. We mirror it live but must NOT write: a cc session has a single
  // owner, so sending from here would fork the conversation.
  external?: boolean;
  takeoverPending?: boolean;
  takeoverMessage?: string | null;
  engine?: Engine;
  archived?: boolean;
  catalog?: Catalog;   // engine-reported models and reasoning capabilities
  onRequestModels?: () => void;
  editPrompt: string | null;
  onEditConsumed: () => void;
  onRewind?: () => void;
  onSendQuery: (prompt: string, images?: QueryImg[], files?: QueryFile[]) => boolean | Promise<boolean>;
  onSteerQuery: (prompt: string, images?: QueryImg[], files?: QueryFile[]) => boolean;
  onInterrupt: () => void;
  onEnqueue: (query: PendingQuery) => boolean;
  onSetPending: (query: PendingQuery) => boolean;
  onRemoveQueued: (query: PendingQuery) => void;
  onInspectQueued: (query: PendingQuery) => void;
  onSetModel: (model: string) => void;
  onSetEffort: (effort: string) => void;
  onSetAutoCompact?: (selection: AutoCompactSelection) => boolean;
  codexContext?: CodexContext | null;
  onSetCodexContext?: (maxTokens: number | null) => boolean;
  onSetServiceTier?: (tier: string) => void;
  onSetPerm: (perm: string) => void;
  onSetPermissionProfile: (profile: string) => void;
  onGetPermissionProfiles: () => void;
  onSetWebSearch: (mode: "cached" | "live") => void;
  onSetCollaborationMode: (mode: CollaborationModeName) => void;
  onClear: () => void;
  onContext: () => void;
  onOpenBtw?: (input?: SidechatDraft) => boolean | void;
  dshSidechatProblem?: string;
  onDiff?: () => void;
  onPreview?: (path: string) => void;
  onOpenFiles?: (path?: string) => void;
  onGoal?: (args: string) => void;
  onStatus?: () => void;
  onRefreshUsage?: () => void;
  antigravityQuota?: AntigravityQuotaView;
  onReview?: (
    target: "uncommittedChanges" | "baseBranch" | "commit" | "custom",
    value?: string,
  ) => void;
  onCompact?: () => boolean;
  onOpenExtensions?: (kind: EngineCapabilityKind | "all") => void;
  skills?: EngineCapabilityItem[];
  onRequestSkills?: () => void;
  workArtifactCount?: number;
  onOpenArtifacts?: () => void;
  contextReport: ContextReport | null;
  contextExactReport?: ContextReport | null;
  statusReport?: StatusReport | null;
  rateLimits?: StatusRateLimit[];
  statusError?: string | null;
  statusLoading?: boolean;
}

export function Composer(p: Props) {
  const editPrompt = p.editPrompt;
  const onEditConsumed = p.onEditConsumed;
  const draftKeyRef = useRef(p.draftKey);
  const [draft, setDraft] = useState<ComposerDraft>(
    () => p.draftStore.get(p.draftKey));
  const input = draft.input;
  const images = draft.images;
  const files = draft.files;
  const pastes = draft.pastes;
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
  const setInput = useCallback((next: SetStateAction<string>) => updateDraft((current) => ({
    ...current,
    input: typeof next === "function" ? next(current.input) : next,
  })), [updateDraft]);
  const setImages = useCallback((next: SetStateAction<QueryImg[]>) => updateDraft((current) => ({
    ...current,
    images: typeof next === "function" ? next(current.images) : next,
  })), [updateDraft]);
  const setFiles = useCallback((next: SetStateAction<QueryFile[]>) => updateDraft((current) => ({
    ...current,
    files: typeof next === "function" ? next(current.files) : next,
  })), [updateDraft]);
  const savingQuery = useRef(false);
  // Only the modal pickers live in state now; the "/" command palette is a live
  // popover DERIVED from the composer text (no second input box).
  const [sheetKind, setSheetKind] = useState<"models" | "efforts" | "perms" | null>(null);
  const [geminiGoalOpen, setGeminiGoalOpen] = useState(false);
  const openPermissions = () => {
    setSheetKind("perms");
    if (p.engine === "codex") p.onGetPermissionProfiles();
  };
  const [ctxOpen, setCtxOpen] = useState(false);
  const [usageOpen, setUsageOpen] = useState(false);
  const [autoCompactOpen, setAutoCompactOpen] = useState(false);
  const ctxWrapRef = useRef<HTMLDivElement>(null);
  const workSettingsRef = useRef<HTMLDetailsElement>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const noticeTimer = useRef<number | null>(null);
  const mediaUpload = useChatMediaUpload(p.draftKey);
  const { importing } = mediaUpload;
  const taRef = useRef<HTMLTextAreaElement>(null);
  useDraftQuote(p, setDraft, taRef);
  const pasteGuard = useClipboardPasteGuard(taRef, p.draftKey);
  const [referenceCaret, setReferenceCaret] = useState(0);
  const refs = useDshReferences(p.readDsh, p.dshSid, input, referenceCaret, p.engine === "dsh" && !p.archived);
  const pendingReference = useRef<{ key: string; value: string; caret: number } | null>(null);
  // Restore the caret with the controlled value. A later animation frame can
  // overwrite a new selection or move focus to another session's composer.
  useLayoutEffect(() => {
    const pending = pendingReference.current;
    pendingReference.current = null;
    const field = taRef.current;
    if (!pending || pending.key !== p.draftKey || field?.value !== pending.value) return;
    field.focus();
    field.setSelectionRange(pending.caret, pending.caret);
  }, [draft, p.draftKey]);
  const pickReference = (item: DshItem) => {
    if (!refs.token || !item.mention) return;
    const replacement = item.mention + (item.state === "directory" ? "" : " ");
    const next = input.slice(0, refs.token.start) + replacement + input.slice(refs.token.end);
    const caret = refs.token.start + replacement.length;
    pendingReference.current = { key: p.draftKey, value: next, caret };
    setInput(next); setReferenceCaret(caret);
  };
  const imeSubmitRef = useRef(new ImeSubmitGuard());
  const buttonSendTimerRef = useRef<number | null>(null);
  const requestedSkillScopeRef = useRef<string | null>(null);

  useLayoutEffect(() => {
    if (draftKeyRef.current === p.draftKey) return;
    draftKeyRef.current = p.draftKey;
    setDraft(p.draftStore.get(p.draftKey));
    setSheetKind(null);
    setGeminiGoalOpen(false);
    setCtxOpen(false);
    setUsageOpen(false);
    setAutoCompactOpen(false);
    setNotice(null);
    if (noticeTimer.current !== null) {
      window.clearTimeout(noticeTimer.current);
      noticeTimer.current = null;
    }
    if (workSettingsRef.current?.open) workSettingsRef.current.open = false;
  }, [p.draftKey, p.draftStore]);

  // Context, account usage and autocompact share one anchor, but each has its
  // own small popover. Only one may be visible at a time.
  useEffect(() => {
    if (!ctxOpen && !usageOpen && !autoCompactOpen) return;
    const onDoc = (e: MouseEvent) => {
      if (ctxWrapRef.current && !ctxWrapRef.current.contains(e.target as Node)) {
        setCtxOpen(false);
        setUsageOpen(false);
        setAutoCompactOpen(false);
      }
    };
    document.addEventListener("mousedown", onDoc);
    return () => document.removeEventListener("mousedown", onDoc);
  }, [autoCompactOpen, ctxOpen, usageOpen]);

  // <details> has no controlled open state here, so keep one document-level
  // listener active for mouse and touch and close it when focus moves outside.
  useEffect(() => {
    const closeWorkSettings = () => {
      if (!workSettingsRef.current?.open) return;
      workSettingsRef.current.open = false;
      setCtxOpen(false);
      setUsageOpen(false);
      setAutoCompactOpen(false);
    };
    const onPointerDown = (event: PointerEvent) => {
      const details = workSettingsRef.current;
      if (details?.open && event.target instanceof Node
          && !details.contains(event.target)) closeWorkSettings();
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") closeWorkSettings();
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, []);

  useEffect(() => () => {
    if (buttonSendTimerRef.current !== null) {
      window.clearTimeout(buttonSendTimerRef.current);
    }
  }, []);

  const stateSyncing = p.state === null && !p.sessionOpenError;
  const displayedState = p.state ?? p.retainedState ?? null;
  const state = displayedState ?? "idle";
  const inputState = p.waitingForSubagents && state === "running" ? "idle" : state;
  const busy = isComposerBusy(inputState);
  const connectionBlocked = !p.wrapperOnline || p.connState !== "connected";
  const connectionPlaceholder = p.connectionPhase === "offline" ? "机器离线 — 等待重连…"
    : p.connState === "disconnected" ? "连接已中断…"
    : p.connState === "reconnecting" ? "正在重新连接…"
    : "正在同步会话状态…";
  const legacyControl = !p.control && p.external
    ? presentLegacyExternalControl(
        p.engine === "codex" ? "codex" : "claude",
        !!p.takeoverPending,
        p.takeoverMessage,
      ) : null;
  const controlUi = p.control ? presentSessionControl(p.control) : legacyControl;
  // The connection and authoritative write state independently gate input.
  const locked = connectionBlocked || !!controlUi?.locked || p.archived === true
    || p.maintenance === true || !!p.sessionOpenError;
  const otherWriter = p.engine === "codex" && sessionControlHasOtherWriter(p.control);
  // Preserve local editing and IME composition without enabling any writes.
  const draftOnly = (controlUi?.checkingOwnership === true || otherWriter)
    && !connectionBlocked && !p.archived && !p.maintenance && !p.sessionOpenError;
  const externalClaudeOwner = p.engine === "claude"
    ? (p.control?.control_mode === "external_cli" ? "外部 CLI"
      : p.control?.control_mode === "agent_view" ? "Agent View"
      : p.control?.control_mode === "desktop" ? "Claude Desktop"
      : (!p.control && p.external) ? "外部 CLI"
      : null)
    : null;
  // An unmanaged native CLI has no attached control connection. Its transcript
  // and Remote's old choices cannot prove the current menu settings.
  const deferredClaudeControls = externalClaudeOwner !== null;
  const hasText = input.trim().length > 0 || pastes.length > 0;
  const hasAttachments = images.length > 0 || files.length > 0;

  useEffect(() => {
    if (!locked) return;
    setSheetKind(null);
    setCtxOpen(false);
    setUsageOpen(false);
    setAutoCompactOpen(false);
    if (workSettingsRef.current?.open) workSettingsRef.current.open = false;
  }, [locked]);

  // edit: refill the input box with a past prompt (user-bubble edit button)
  useEffect(() => {
    if (editPrompt != null) {
      updateDraft((current) => ({ ...current, input: editPrompt, quote: undefined, pastes: [] }));
      onEditConsumed();
      setTimeout(() => taRef.current?.focus(), 0);
    }
  }, [editPrompt, onEditConsumed, updateDraft]);

  const nativeTextareaSizing = typeof CSS !== "undefined"
    && CSS.supports?.("field-sizing", "content");
  const resetTaHeight = () => {
    if (!taRef.current) return;
    if (nativeTextareaSizing) taRef.current.style.removeProperty("height");
    else taRef.current.style.height = "auto";
  };
  const growTa = useCallback(() => {
    const textarea = taRef.current;
    if (!textarea) return;
    if (nativeTextareaSizing) {
      if (textarea.style.height) textarea.style.removeProperty("height");
      return;
    }
    textarea.style.height = "auto";
    textarea.style.height = Math.min(textarea.scrollHeight, 132) + "px";
  }, [nativeTextareaSizing]);
  const focusTa = () => setTimeout(() => taRef.current?.focus(), 0);
  const flash = (msg: string, duration = 2200) => {
    setNotice(msg);
    if (noticeTimer.current) clearTimeout(noticeTimer.current);
    noticeTimer.current = window.setTimeout(() => setNotice(null), duration);
  };
  const showVoice = displayedState !== null && p.voiceEnabled === true && !locked && !importing
    && voiceInputAvailable();
  const voice = useVoiceInput(showVoice && !stateSyncing, p.draftKey,
    text => setInput(previous => previous + text), flash);
  const voiceActive = voice.stage !== "idle";
  const displayedInput = voiceActive ? input + voice.transcript : input;
  useLayoutEffect(() => {
    growTa();
  }, [growTa, displayedInput, p.draftKey]);

  const onInput = (v: string) => setInput(v);

  // Command/Skill palette = live suggestions derived from the input. A slash
  // matches cc-remote/native commands; "$" matches the Codex app-server's real
  // enabled Skill catalog. Both stop suggesting once arguments begin.
  const cmdToken = draftOnly ? null : slashToken(input);
  const cmdMatches = cmdToken !== null
    ? [...matchCommands(cmdToken, p.engine, p.surface ?? "code", p.antigravity?.commands), ...(p.engine === "dsh"
      ? dshCommandMatches(cmdToken, p.dsh, !!p.onOpenBtw) : [])] : [];
  const currentSkillToken = !draftOnly && (p.engine === "codex" || p.engine === "dsh")
    ? skillToken(input) : null;
  const skillMatches = currentSkillToken !== null && p.skills
    ? matchSkills(currentSkillToken, p.skills) : [];
  const skillLoading = currentSkillToken !== null && p.skills === undefined;
  const skillOpen = currentSkillToken !== null
    && (skillLoading || currentSkillToken === "" || skillMatches.length > 0);
  const suggestionOpen = cmdMatches.length > 0 || skillOpen;
  const requestSkills = p.onRequestSkills;
  const skillRequestScope =
    `${p.draftKey}:${p.surface ?? "code"}:${p.engine ?? "claude"}`;

  // Skills are cwd-sensitive. Refresh once per focused draft when "$" is first
  // used; App clears the surface cache before asking the wrapper, so stale
  // suggestions from a previously focused repository disappear immediately.
  useEffect(() => {
    if (currentSkillToken === null) {
      requestedSkillScopeRef.current = null;
      return;
    }
    if (!requestSkills) return;
    if (requestedSkillScopeRef.current === skillRequestScope) return;
    requestedSkillScopeRef.current = skillRequestScope;
    requestSkills();
  }, [
    currentSkillToken,
    requestSkills,
    skillRequestScope,
  ]);

  const onPickFiles = async (
    fl: FileList | File[] | null, clipboard?: ClipboardImport, paste?: PasteReceipt,
  ) => {
    if (locked) return;
    const targetDraftKey = draftKeyRef.current;
    const operation = mediaUpload.begin(targetDraftKey);
    if (!operation) { flash("附件正在导入，请稍候"); return; }
    const finishImport = p.draftStore.beginImport();
    try {
      const [{ pickFiles }, imported] = await Promise.all([
        import("../attachment-import"),
        clipboard ? resolveClipboardImport(clipboard)
          : Promise.resolve(snapshotAttachmentFiles(fl, images.length + files.length)),
      ]);
      const batch = await pickFiles(
        imported.files, images.length + files.length, attachmentBytes(images, files),
        operation.media);
      if (!operation.active()) return;
      if (paste && !pasteGuard.acceptAttachments(paste, batch)) return;
      if (draftKeyRef.current === targetDraftKey) {
        if (batch.images.length) {
          setImages((previous) => [...previous, ...batch.images]);
        }
        if (batch.files.length) {
          setFiles((previous) => [...previous, ...batch.files]);
        }
      } else if (batch.images.length || batch.files.length) {
        const prior = p.draftStore.get(targetDraftKey);
        p.draftStore.set(targetDraftKey, {
          ...prior,
          images: [...prior.images, ...batch.images],
          files: [...prior.files, ...batch.files],
        });
      }
      const errors = [...imported.errors, ...batch.errors];
      if (errors.length && draftKeyRef.current === targetDraftKey && !operation.signal.aborted) {
        flash(errors.join("；"), 10_000);
      }
    } catch {
      if (draftKeyRef.current === targetDraftKey && !operation.signal.aborted) {
        flash("附件导入失败，请重新添加；已输入的文字会保留。", 10_000);
      }
    } finally {
      finishImport();
      operation.finish();
    }
  };
  const dragOver = useAttachmentDrop("main", locked || importing, onPickFiles);

  // Keep the native textarea for reliable selection/undo/IME. Large text is
  // retained privately by the draft and represented only by an editable card.
  const onPaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const clipboard = readClipboardImport(e.clipboardData, images.length + files.length);
    const paste = pasteGuard.capture(e.currentTarget, clipboard);
    const { text } = clipboard;
    const attachments = clipboard.files.length || clipboard.images.length
      || clipboard.errors.length;
    const inlineGoal = isGeminiGoalCommand(p.engine, e.currentTarget.value.trim() || text);
    if (!paste.acceptText) {
      e.preventDefault();
      if (!attachments) return;
    }
    if (!attachments && (text.length <= LONG_PASTE_THRESHOLD || inlineGoal)) return;
    e.preventDefault();
    const textarea = e.currentTarget;
    if (paste.acceptText && text.length > LONG_PASTE_THRESHOLD && !inlineGoal) {
      const id = uuid();
      updateDraft((current) => ({
        ...current, pastes: [...current.pastes, makeComposerPaste(text, id)],
      }));
    } else if (paste.acceptText && text) insertClipboardText(textarea, text, setInput);
    if (attachments) void onPickFiles(null, clipboard, paste);
  };

  const dshPendingRef = useRef<{ id: string; scope: string; draft: typeof draft } | null>(null);
  const dshResult = p.dshCommandResult;
  useEffect(() => {
    const pending = dshPendingRef.current;
    if (pending && pending.scope !== p.draftKey) { dshPendingRef.current = null; return; }
    if (!pending || pending.scope !== p.draftKey || dshResult?.request_id !== pending.id) return;
    dshPendingRef.current = null;
    if (dshResult.status === "success") {
      updateDraft(current => current === pending.draft ? { ...current, input: "", images: [], files: [], pastes: [] } : current);
    }
  }, [dshResult, p.draftKey, updateDraft]);

  const inspectQueued = (query: PendingQuery) => {
    if (!query.reselectMedia) return p.onInspectQueued(query);
    if (input || draft.quote || pastes.length || hasAttachments || voiceActive || savingQuery.current
        || mediaUpload.isImporting() || draftKeyRef.current !== p.draftKey) {
      flash("请先处理输入框中的草稿，再恢复未发送的消息。");
      return;
    }
    // A failed claim cannot identify which upload expired. Keep all inline
    // attachments, and let the sender reselect media before sending again.
    updateDraft(() => ({
      input: query.prompt, images: query.images ?? [], pastes: [],
      files: query.files?.filter(file => !file.upload_id) ?? [],
    }));
    p.onRemoveQueued(query);
    flash("请重新选择音视频文件，确认后再发送。", 4500);
    taRef.current?.focus();
  };

  // Send prompt text to cc, honoring busy/queue/interrupt rules.
  const submitPrompt = async (prompt: string, mode: SendMode = "steer"): Promise<boolean> => {
    if (savingQuery.current) return false;
    if (stateSyncing) { flash("正在同步会话状态，草稿已保留"); return false; }
    if (mediaUpload.isImporting()) { flash("请等待附件导入完成"); return false; }
    if (locked) return false;
    const composed = composePastePrompt(pastes, prompt, isGeminiGoalCommand(p.engine, prompt), draft.quote);
    if (!composed.ok) {
      flash(`消息内容超过上限（最多 ${composed.maxChars.toLocaleString()} 个字符）`);
      return false;
    }
    const expandedPrompt = composed.prompt;
    const query: PendingQuery = {
      prompt: expandedPrompt,
      images: images.length ? images : undefined,
      files: files.length ? files : undefined,
    };
    let accepted: boolean;
    if (!busy) {
      if (!expandedPrompt && !hasAttachments) return false;
      savingQuery.current = true;
      try {
        const sent = p.onSendQuery(expandedPrompt, query.images, query.files);
        accepted = typeof sent === "boolean" ? sent : await sent;
      } finally {
        savingQuery.current = false;
      }
    } else {
      const action = classifyBusySubmit(
        inputState, mode, p.engine ?? "claude",
        !!expandedPrompt || hasAttachments);
      if (action === "noop") return false;
      if (action === "steer") {
        accepted = p.onSteerQuery(expandedPrompt, query.images, query.files);
      } else {
        const unconfirmed = mode === "queue"
          ? p.unconfirmedQueued : p.unconfirmedReplaceable;
        const capacity = mode === "queue"
          ? p.queueCapacity : p.replaceQueueCapacity;
        if (!canEnqueueQuery(unconfirmed, query, capacity)) {
          flash("排队已满（最多 32 条 / 64 MiB），请先等待发送");
          return false;
        }
        accepted = action === "enqueue" ? p.onEnqueue(query) : p.onSetPending(query);
      }
    }
    if (accepted && p.draftKey === draftKeyRef.current) {
      // Persistence can finish after the user has started another draft.
      updateDraft(current => current === draft
        ? { input: "", images: [], files: [], pastes: [] } : current);
      resetTaHeight();
    }
    return accepted;
  };

  // Client controls use the same callbacks as the pickers.
  const runClientSlash = (slash: string, args: string) => {
    switch (slash) {
      case "model":
        if (args && p.engine === "antigravity") {
          if (settingsLocked) { flash("Gemini 会话空闲且已连接时才能切换设置。"); return; }
          const choice = antigravityModelArgument(p.antigravity?.options, args);
          if (!choice) { flash("当前 Gemini 模型目录没有这个模型或思考档位。"); return; }
          if (choice.category === "model") p.onSetModel(choice.value);
          else p.onSetEffort(choice.value);
        } else if (args) {
          p.onSetModel(args); flash(`正在切换模型：${args}`);
        } else {
          p.onRequestModels?.(); setSheetKind("models");
        }
        break;
      case "permissions":
        if (args && p.engine === "antigravity") {
          if (settingsLocked) { flash("Gemini 会话空闲且已连接时才能切换设置。"); return; }
          const choice = antigravityChoice(p.antigravity?.options, "mode", args);
          if (!choice) { flash("当前 Gemini 会话没有这个权限模式。"); return; }
          p.onSetPerm(choice.value);
        } else openPermissions();
        break;
      case "clear": p.onClear(); break;
      // open the popup too (not just fetch) — same as clicking the context ring.
      case "context":
        if (p.engine === "antigravity" && args) {
          flash("请输入 /context 查看当前上下文用量。");
          return;
        }
        p.onContext();
        setUsageOpen(false);
        setAutoCompactOpen(false);
        setCtxOpen(true);
        break;
      case "autocompact": {
        if (p.engine === "codex") {
          if (args.trim()) {
            const value = parseContextCapacity(args);
            if (value === undefined) { flash("格式：/autocompact 200k 或 default"); return; }
            if (!p.onSetCodexContext?.(value)) flash("上下文设置暂不可用");
          } else {
            p.onContext(); setUsageOpen(false); setCtxOpen(false); setAutoCompactOpen(true);
          }
          break;
        }
        if (!args.trim()) {
          p.onContext();
          setUsageOpen(false);
          setCtxOpen(false);
          setAutoCompactOpen(true);
          if (p.surface === "work" && workSettingsRef.current) {
            workSettingsRef.current.open = true;
          }
          break;
        }
        const parsed = parseAutoCompactArgument(args, p.contextReport?.model_max_tokens);
        if (!parsed.ok) {
          flash(parsed.error);
          return;
        }
        if (p.autoCompact && !p.autoCompact.mutable) {
          flash("本机 Claude TUI 正在控制此会话，请在终端启动时设置。");
          return;
        }
        const queued = p.onSetAutoCompact?.(parsed.selection) ?? false;
        flash(queued
          ? (busy
            ? "已保存，将在下一次可确认的回合终态或下一条消息前切换。"
            : "正在应用自动压缩设置…")
          : "自动压缩设置暂未发送，请稍后重试。");
        break;
      }
      case "status": p.onStatus?.(); break;
      case "goal":
        if (p.engine === "antigravity") {
          if (locked || importing) return;
          if (!p.antigravity?.commands.some(command => command.name === "goal")) {
            flash("当前 Gemini 尚未提供 /goal 命令。");
            return;
          }
          setGeminiGoalOpen(true);
        } else p.onGoal?.(args);
        break;
      case "rewind":
        if (p.onRewind) p.onRewind();
        else flash("请先打开一个 Claude Code 会话");
        break;
      case "review": {
        const trimmed = args.trim();
        if (!trimmed) {
          p.onReview?.("uncommittedChanges");
        } else {
          const [kind, ...rest] = trimmed.split(/\s+/);
          const value = rest.join(" ").trim();
          if (kind === "base" || kind === "branch") {
            if (!value) { flash("用法：/review base <分支>"); return; }
            p.onReview?.("baseBranch", value);
          } else if (kind === "commit") {
            if (!value) { flash("用法：/review commit <SHA>"); return; }
            p.onReview?.("commit", value);
          } else if (kind === "custom") {
            if (!value) { flash("用法：/review custom <审查要求>"); return; }
            p.onReview?.("custom", value);
          } else {
            p.onReview?.("custom", trimmed);
          }
        }
        flash("正在启动 Codex 原生 Review…");
        break;
      }
      case "compact":
        if (args.trim()) { flash("/compact 不接受参数"); return; }
        if (!p.onCompact?.()) {
          flash("压缩命令未发送，请确认会话已连接后重试。");
          return;
        }
        break;
      case "rollback": flash("Codex Rollback 暂未开放"); break;
      case "side":
      case "btw":
        if (p.engine === "dsh" && (hasAttachments || pastes.length)) {
          flash("请打开侧聊后再添加附件"); return;
        }
        if (p.engine === "dsh" && args) {
          // A denied or interrupted fork must leave the original command intact.
          p.onOpenBtw?.({ text: args, onTransferred: () => {
            if (draftKeyRef.current === p.draftKey) {
              updateDraft(current => current === draft ? { ...current, input: "" } : current);
            }
          } });
          return;
        }
        if (p.onOpenBtw?.() === false) return;
        break;
      case "diff":
        if (args.trim()) { flash("/diff 不接受参数"); return; }
        p.onDiff?.();
        break;
      case "open":
        p.onOpenFiles?.(args || ".");
        setInput("");
        return;
      case "preview":
        if (!args) {
          setInput("/preview ");
          focusTa();
          return;
        }
        p.onPreview?.(args);
        break;
      case "extensions": p.onOpenExtensions?.("all"); break;
      case "skills": p.onOpenExtensions?.("skill"); break;
      case "plugins": p.onOpenExtensions?.("plugin"); break;
      case "apps": p.onOpenExtensions?.("app"); break;
      case "mcp": p.onOpenExtensions?.("mcp"); break;
      case "hooks": p.onOpenExtensions?.("hook"); break;
      // Codex /fast flips only this thread's persisted service tier. The UI
      // waits for the wrapper's authoritative Fast event before changing state.
      case "fast": {
        p.onSetServiceTier?.("toggle");
        flash("正在切换快速模式…");
        break;
      }
      case "plan":
        if (p.engine === "codex") {
          p.onSetCollaborationMode("plan");
          flash("正在切换到 Plan 模式…");
        } else {
          p.onSetPerm("plan");
        }
        if (args) { submitPrompt(args); return; }
        break;
      case "normal":
        if (p.engine === "codex") {
          p.onSetCollaborationMode("default");
          flash("正在退出 Plan 模式…");
        } else {
          p.onSetPerm("bypassPermissions");
        }
        if (args) { submitPrompt(args); return; }
        break;
    }
    setInput(""); resetTaHeight();
  };

  // Pick a command from the palette. Client commands run now; cc skills
  // (/code-review …) fill the composer so the user can add args, then send.
  const pickCommand = (slash: string) => {
    const command = cmdMatches.find(c => c.slash === slash);
    if (command?.unavailable) { flash(command.ds); return; }
    // Autocompact is intentionally command-only: choosing its suggestion fills
    // the composer, and only an explicit send may apply a value or open the UI.
    if (slash === "autocompact") {
      setInput("/autocompact ");
      focusTa();
      growTa();
      return;
    }
    if (isClientSlash(p.engine, slash) || p.engine === "dsh" && slash === "goal") {
      runClientSlash(slash, "");
      if (slash !== "side" && slash !== "btw" && slash !== "goal") focusTa();
      return;
    }
    setInput("/" + slash + " ");
    focusTa(); growTa();
  };

  const pickSkill = (name: string) => {
    setInput((p.engine === "dsh" ? "/" : "$") + name + " ");
    focusTa(); growTa();
  };

  const send = (value = taRef.current?.value ?? input, mode: SendMode = "steer") => {
    if (locked || mediaUpload.isImporting()) return;
    const route = routeComposerInput(value, p.engine, p.surface, !!p.onOpenBtw, p.dshSidechatProblem);
    if (route.kind === "blocked") { flash(route.message); return; }
    const raw = value.trim();
    const parsed = parseSlash(raw);
    const nativeSkill = parsed && p.engine === "dsh" && p.skills?.some(skill => skill.name === parsed.slash)
      && !p.dsh?.commands.some(command => command.name === parsed.slash);
    // Control commands must never run immediately as a side effect of Tab.
    // Native prompt/skill invocations still use the full queued-query path.
    if (mode === "queue" && (route.kind === "client"
        || (p.engine === "dsh" && parsed && !nativeSkill))) {
      flash("此命令请按 Enter 执行");
      return;
    }
    if (p.engine === "dsh" && parsed && !nativeSkill && !clientSlashesFor("dsh").has(parsed.slash)) {
      if (p.dsh?.commands.length && !p.dsh.commands.some(command => command.name === parsed.slash)) {
        flash(`此 DSH 会话没有 /${parsed.slash} 命令`); return;
      }
      const command = p.dsh?.commands.find(command => command.name === parsed.slash);
      if (parsed.slash === "goal" && !parsed.args && !hasAttachments && !pastes.length && command) {
        runClientSlash("goal", ""); return;
      }
      if (hasAttachments && command && !command.attachments) { flash(`/${parsed.slash} 不接受附件`); return; }
      if (dshPendingRef.current) { flash("正在等待 DSH 确认命令"); return; }
      const composed = composePastePrompt(pastes, raw);
      if (!composed.ok || composed.prompt.length > 65536) { flash("命令内容超过上限（65,536 字符）"); return; }
      const requestId = p.onDshCommand?.(composed.prompt, images.length ? images : undefined, files.length ? files : undefined);
      if (requestId) dshPendingRef.current = { id: requestId, scope: p.draftKey, draft };
      return;
    }
    if (route.kind === "empty") return;
    if (route.kind === "client") { runClientSlash(route.slash, route.args); return; }
    submitPrompt(route.prompt, mode);
  };

  const forceGeminiStop = p.engine === "antigravity" && p.state === "draining";
  const commitComposition = () => {
    if (imeSubmitRef.current.shouldCommitBeforeButtonSubmit()) taRef.current?.blur();
  };
  const requestButtonSend = () => {
    if (buttonSendTimerRef.current !== null) return;
    commitComposition();
    buttonSendTimerRef.current = window.setTimeout(() => {
      buttonSendTimerRef.current = null;
      if (draftKeyRef.current !== p.draftKey) return;
      const buttonPrompt = taRef.current?.value ?? input;
      if (busy && !buttonPrompt.trim() && !hasAttachments && pastes.length === 0) {
        if (!p.protectBackgroundSubagents && (p.state === "running" || forceGeminiStop)) p.onInterrupt();
        return;
      }
      send(buttonPrompt);
    }, 0);
  };

  const stopping = busy && !hasText && !hasAttachments;
  const interruptSettling = isInterruptSettling(state);
  const sendIcon = stopping ? "stop" : "send";
  const sendClass = "sendbtn" + (stopping ? " interrupt" : "");
  const disabled = locked || stateSyncing || importing || (!busy && !hasText && !hasAttachments)
    || (stopping && p.protectBackgroundSubagents === true)
    || (!forceGeminiStop && isSettlingStopDisabled(state, hasText || hasAttachments));
  // Fall back to the raw id (not MODELS[0]) so a hidden model set via
  // "/model <id>" shows its actual id on the chip instead of "Mythos 5".
  const MODELS_E = modelsFor(p.engine, p.catalog), PERMS_E = p.engine === "dsh"
    ? (p.dsh?.permissions ?? []).map(option => ({ id: option.value, name: dshPermissionLabel(option.value, option.name), short: dshPermissionLabel(option.value, option.name), ds: option.description, ic: "shield", danger: option.value === "danger-full-access" }))
    : p.engine === "antigravity" ? antigravityPermissions(p.antigravity?.options) : permsFor(p.engine);
  const workSurface = p.surface === "work";
  const cachedReadout = deferredClaudeControls ? undefined : p.cachedReadout;
  const cachedModel = !p.model ? cachedReadout?.model : undefined;
  const shownModel = p.model || cachedModel;
  const cachedEffort = !p.effort && shownModel === cachedReadout?.model
    && (p.engine !== "antigravity" || !p.antigravity) ? cachedReadout?.effort : undefined;
  const cachedPerm = !p.perm ? cachedReadout?.perm : undefined;
  const shownPerm = p.perm || cachedPerm;
  const canPickPermission = (p.engine !== "dsh" && p.engine !== "antigravity") || PERMS_E.length > 0;
  const currentContextReport = p.contextReport?.available !== false ? p.contextReport : null;
  const retainedContextReport = p.contextExactReport?.available !== false ? p.contextExactReport : null;
  // A background read may temporarily return billing usage or no estimate.
  // Keep the last native reading until another arrives. Runtime invalidation
  // already clears both reports when the session's model or capacity changes.
  const exactContextReport = currentContextReport
    && (p.engine !== "codex" || currentContextReport.source !== "recent_turn")
    && (currentContextReport.max_tokens > 0 || (retainedContextReport?.max_tokens ?? 0) <= 0)
    ? currentContextReport : retainedContextReport ?? currentContextReport;
  const cachedContext = !exactContextReport && shownModel === cachedReadout?.model
    ? cachedReadout?.context : undefined;
  const displayedContext = exactContextReport ?? cachedContext;
  const codexEstimate = p.engine !== "codex"
    || exactContextReport?.source === "native_estimate" || !!cachedContext;
  const contextHasCapacity = codexEstimate && (displayedContext?.max_tokens ?? 0) > 0;
  const workContext = workSurface ? displayedContext : null;
  const autoCompactSelection = normalizeAutoCompactSelection(
    p.autoCompact?.mode ?? "inherit",
    p.autoCompact?.threshold_tokens ?? null,
  );
  const autoCompactControl = (
    <Suspense fallback={
      <div className="ctx-pop-loading">读取自动压缩设置…</div>}>
      <AutoCompactControl
        value={autoCompactSelection}
        state={p.autoCompact}
        effectiveThresholdTokens={
          p.contextReport?.auto_compact_threshold_tokens}
        rawMaxTokens={p.contextReport?.raw_max_tokens}
        modelMaxTokens={p.contextReport?.model_max_tokens}
        disabled={locked || !p.onSetAutoCompact}
        onChange={(selection) => {
          if (!p.onSetAutoCompact?.(selection)) {
            flash("自动压缩设置暂未发送，请稍后重试。");
          }
        }} />
    </Suspense>
  );
  const model = shownModel
    ? (MODELS_E.find((m) => m.id === shownModel)
      || { id: shownModel, name: shownModel, ds: "", ic: "cpu" })
    : null;
  const nativeEfforts = antigravityEfforts(p.antigravity?.options);
  const shownEffort = p.effort || cachedEffort;
  const effortName = nativeEfforts.find(choice => choice.id === shownEffort)?.name ?? effortNameForDisplay(shownEffort);
  const settingsLocked = locked || (p.engine === "antigravity" && (p.state !== "idle" || !p.antigravity?.connected));
  const perm = shownPerm
    ? (PERMS_E.find((x) => x.id === shownPerm)
      || { id: shownPerm, name: shownPerm, short: shownPerm, ds: "", ic: "shield" })
    : null;
  const permissionProfileName = permissionProfileLabel(
    p.permissionProfile ?? (cachedPerm ? cachedReadout?.permissionProfile : null), p.permissionProfiles);
  const modeLabel = p.engine === "codex"
    ? (permissionProfileName ?? perm?.short ?? "环境读取中")
    : (perm?.short ?? "权限读取中");
  const stateZh: Record<State, string> = { idle: "空闲", running: "运行中", interrupting: "打断中", draining: "收尾中" };
  const modeCls = perm?.id === "plan" ? " plan"
    : (perm?.danger || p.permissionProfile === ":danger-full-access")
      ? " danger" : "";

  const quoteCard = draft.quote && <QuoteCard key={"quote:" + p.draftKey} text={draft.quote}
    onRemove={() => updateDraft(current => ({ ...current, quote: undefined }))} />;
  const inputControl = (placeholder: string) => (
    <textarea
      data-chat-composer
      ref={taRef}
      rows={1}
      value={displayedInput}
      placeholder={importing ? "正在安全导入附件…"
        : p.maintenance ? "设备正在更新，草稿已保留…"
        : connectionBlocked ? connectionPlaceholder
        : p.archived ? p.engine === "antigravity"
          ? "会话已隐藏，恢复显示后可继续对话" : "会话已归档 — 取消归档后可继续对话"
        : draftOnly && !otherWriter ? "正在确认会话状态，可继续写草稿…"
        : (p.sessionOpenError ? "会话恢复失败，草稿已保留…" : controlUi?.placeholder
          ?? (displayedState === null ? "正在同步会话状态…" : busy
            ? "补充当前任务…"
            : placeholder))}
      disabled={locked && !draftOnly}
      readOnly={voiceActive}
      onChange={(e) => { onInput(e.target.value); setReferenceCaret(e.target.selectionStart); }}
      onSelect={(e) => setReferenceCaret(e.currentTarget.selectionStart)}
      aria-controls={refs.open ? "dsh-reference-list" : undefined}
      aria-activedescendant={refs.open && refs.items.length ? `dsh-reference-${refs.selected}` : undefined}
      onCompositionStart={() => imeSubmitRef.current.startComposition()}
      onCompositionEnd={(e) => {
        imeSubmitRef.current.endComposition();
        onInput(e.currentTarget.value);
      }}
      onPaste={(event) => { if (voiceActive) event.preventDefault(); else onPaste(event); }}
      onKeyDown={(e) => {
        if (voiceActive) {
          if (e.key === "Escape") voice.cancel();
          if (e.key === "Enter" || e.key === "Escape") e.preventDefault();
          return;
        }
        if (imeSubmitRef.current.isComposingInput(e.nativeEvent)) return;
        const plainTab = e.key === "Tab" && !e.shiftKey && !e.ctrlKey && !e.altKey && !e.metaKey;
        if (refs.open) {
          if (e.key === "Escape") { e.preventDefault(); refs.dismiss(); return; }
          if (refs.items.length && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
            e.preventDefault(); refs.setSelected((refs.selected + (e.key === "ArrowDown" ? 1 : -1) + refs.items.length) % refs.items.length); return;
          }
          if (refs.items.length && (plainTab || (e.key === "Enter" && !e.shiftKey))) {
            e.preventDefault(); pickReference(refs.items[refs.selected] ?? refs.items[0]); return;
          }
        }
        if (e.key === "Escape" && suggestionOpen) {
          setInput(""); resetTaHeight(); return;
        }
        if (plainTab && suggestionOpen) {
          e.preventDefault();
          if (cmdMatches.length && cmdToken !== null) {
            setInput("/" + cmdMatches[0].slash + " ");
            growTa();
          } else if (skillMatches.length && currentSkillToken !== null) {
            pickSkill(skillMatches[0].name);
          }
          return;
        }
        if (e.key === "Tab" && refs.open) return;
        if (shouldQueueOnTab(e, inputState,
            !!e.currentTarget.value.trim() || hasAttachments || pastes.length > 0)) {
          e.preventDefault();
          send(e.currentTarget.value, "queue");
          return;
        }
        if (!imeSubmitRef.current.shouldSubmitKey({
          key: e.key,
          shiftKey: e.shiftKey,
          isComposing: e.nativeEvent.isComposing,
          keyCode: e.nativeEvent.keyCode,
        })) return;
        e.preventDefault();
        if (draftOnly) {
          flash(otherWriter ? "会话只读，草稿未发送。重新连接后请手动发送。"
            : "会话状态确认中，草稿未发送。恢复后请手动发送。");
          return;
        }
        if (cmdMatches.length > 0 && cmdToken) {
          pickCommand(cmdMatches[0].slash); return;
        }
        if (skillMatches.length > 0 && currentSkillToken !== null) {
          pickSkill(skillMatches[0].name); return;
        }
        if (cmdToken === "") return;
        if (currentSkillToken === "") return;
        send(e.currentTarget.value);
      }}
    />
  );

  const sendLabel = stopping ? forceGeminiStop ? "强制停止 Gemini" : interruptSettling ? "正在停止" : "停止" : "发送";
  const sendTitle = p.sessionOpenError ? "会话恢复失败" : stateSyncing ? "正在同步会话状态"
    : stopping && p.protectBackgroundSubagents ? "Gemini 无法单独停止主回合"
      : stopping && forceGeminiStop ? "再次请求停止并恢复 Gemini 会话" : undefined;
  const sendControl = showVoice || voiceActive ? (
    <VoiceInputButton key={"voice:" + p.draftKey} stage={voice.stage}
      disabled={stateSyncing || (!voiceActive && stopping && disabled)}
      tap={busy || hasText || hasAttachments ? {
        label: sendLabel, title: sendTitle, icon: sendIcon, className: sendClass, prepare: commitComposition, run: requestButtonSend,
      } : undefined}
      start={voice.start} release={voice.release} cancel={voice.cancel} onInterrupted={flash} />
  ) : (
    <button className={sendClass}
      onPointerDown={commitComposition}
      onClick={requestButtonSend}
      disabled={disabled}
      aria-busy={stateSyncing || undefined}
      aria-label={sendLabel} title={sendTitle}>
      <Icon name={sendIcon} size={19} />
    </button>
  );

  return (
    <div className={workSurface ? "composer work-composer" : "composer"}>
      <div className={workSurface ? "composer-in work-composer-in" : "composer-in"}>
        {suggestionOpen && (
          <div className="cmd-pop" role="listbox" aria-label={
            currentSkillToken !== null ? "Skills" : "命令"
          }
            data-lock-horizontal-swipe="true">
            {currentSkillToken === null ? cmdMatches.map((c) => (
              <button key={c.slash} type="button" className="cmd" disabled={c.unavailable} onClick={() => pickCommand(c.slash)}>
                <span className="cmd-ic"><Icon name={c.ic} size={17} /></span>
                <span className="cmd-tx">
                  <span className="cmd-nm"><span className="slash">/{c.slash}</span></span>
                  <span className="cmd-ds">{c.name} — {c.ds}</span>
                </span>
                <span className="cmd-kbd">↵</span>
              </button>
            )) : skillLoading ? (
              <div className="cmd-empty">正在读取当前目录的 Skills…</div>
            ) : skillMatches.length > 0 ? skillMatches.map((skill) => (
              <button key={skill.name.toLocaleLowerCase()} type="button"
                className="cmd" onClick={() => pickSkill(skill.name)}>
                <span className="cmd-ic"><Icon name="spark" size={17} /></span>
                <span className="cmd-tx">
                  <span className="cmd-nm"><span className="slash">${skill.name}</span></span>
                  <span className="cmd-ds">{skill.description || "调用此 Skill"}</span>
                </span>
                <span className="cmd-kbd">↵</span>
              </button>
            )) : (
              <div className="cmd-empty">当前目录没有已启用的 Skills</div>
            )}
          </div>
        )}
        {voiceActive ? <VoiceInputStatus stage={voice.stage} />
          : notice && <div className="composer-notice">{notice}</div>}
        {p.engine === "dsh" && <Suspense fallback={null}><DshCommandFeedback
          scope={p.draftKey} state={p.dsh} result={dshResult} /></Suspense>}
        {(p.queue.length > 0 || p.pendingSend || p.failedDeferred.length > 0) && (
          <div className="queued show">
            {[
              ...(p.pendingSend ? [p.pendingSend] : []),
              ...p.queue,
              ...p.failedDeferred,
            ].map((m, i) => (
              <QueuedQueryChip query={m} key={m.msg_id ?? i}
                onOpen={inspectQueued}
                onRemove={() => p.onRemoveQueued(m)} />
            ))}
          </div>
        )}

        {mediaUpload.progress && <ChatMediaUploadProgress progress={mediaUpload.progress} onCancel={mediaUpload.cancel} />}
        {(hasAttachments || pastes.length > 0) && (
          <div className="attach show">
            <PendingImageAttachments key={p.draftKey} images={images}
              onRemove={(index) => setImages((previous) =>
                previous.filter((_, candidate) => candidate !== index))} />
            <DraftFileAttachments draftKey={p.draftKey} files={files} onRemove={(index) =>
              setFiles(previous => previous.filter((_, i) => i !== index))} />
            <PasteCards pastes={pastes}
              onChange={(nextPastes) => updateDraft((current) => ({
                ...current, pastes: nextPastes,
              }))} />
          </div>
        )}

        {p.backgroundTasks && (
          <div className="runbar show">
            {p.backgroundTasks}
          </div>
        )}

        {(p.sessionOpenError || (otherWriter && p.onRetryOpen)) && (
          <div className="runbar show composer-open-error">
            {p.sessionOpenError ? <span role="alert">{p.sessionOpenError}</span>
              : <span role="status">{controlUi?.detail}</span>}
            {p.onRetryOpen && <button type="button" className="hint-ctl"
              disabled={p.maintenance || connectionBlocked || stateSyncing}
              onClick={p.onRetryOpen}>重试连接</button>}
          </div>
        )}

        {workSurface ? (
          <div className="work-compose-card">
            <div className="work-compose-caption">
              <span className="work-compose-icon"><Icon name="work" size={17} /></span>
              <span><b>继续这项工作</b><small>围绕当前资料生成、整理或修改 Artifacts</small></span>
              <span className="work-private"><Icon name="lock" size={12} />私有工作区</span>
            </div>
            {quoteCard}
            <div className="work-inrow">
              {inputControl("描述接下来要完成的工作…")}
              {sendControl}
            </div>
            <div className="work-compose-foot">
              <AttachmentPicker key={p.draftKey} className="work-compose-tool"
                onPick={onPickFiles} disabled={locked || importing} label="添加资料">
                <Icon name="paperclip" size={15} /><span>添加资料</span>
              </AttachmentPicker>
              {!!p.workArtifactCount && (
                <button type="button" className="work-compose-tool"
                  onClick={p.onOpenArtifacts}
                  aria-label={`Artifacts · ${p.workArtifactCount} 个文件`}
                  title="查看 Artifacts">
                  <Icon name="read" size={15} />
                  <span>Artifacts · {p.workArtifactCount}</span>
                </button>
              )}
              <details className="work-settings" ref={workSettingsRef}
                onToggle={(event) => {
                  if (event.currentTarget.open) return;
                  setCtxOpen(false);
                  setUsageOpen(false);
                  setAutoCompactOpen(false);
                }}>
                <summary><Icon name="plan" size={15} /><span>工作设置</span></summary>
                <div className="work-settings-pop" ref={ctxWrapRef}>
                  <button type="button" onClick={() => { p.onRequestModels?.(); setSheetKind("models"); }}
                    disabled={settingsLocked || !!cachedModel}>
                    <span>模型</span><b>{model?.name ?? "读取中"}</b>
                  </button>
                  <button type="button" onClick={openPermissions}
                    disabled={settingsLocked || !!cachedPerm} aria-busy={p.permissionProfilePending || undefined}>
                    <span>{p.engine === "codex" ? "权限与执行环境" : "权限模式"}</span>
                    <b>{p.permissionProfilePending ? "切换中…" : modeLabel}</b>
                  </button>
                  <button type="button" onClick={() => setSheetKind("efforts")}
                    disabled={settingsLocked || !!cachedEffort}>
                    <span>思考强度</span><b>{effortName ?? "读取中"}</b>
                  </button>
                  {p.engine === "codex" && (
                    <Suspense fallback={null}><SpeedPicker row model={p.model} catalog={p.catalog}
                      scopeKey={p.draftKey} value={p.serviceTier}
                      disabled={locked || !p.onSetServiceTier}
                      onRefresh={p.onRequestModels}
                      onChange={(tier) => p.onSetServiceTier?.(tier)} /></Suspense>
                  )}
                  <button type="button" aria-expanded={ctxOpen}
                    onClick={() => {
                      if (!ctxOpen) p.onContext();
                      setUsageOpen(false);
                      setAutoCompactOpen(false);
                      setCtxOpen((o) => !o);
                    }}>
                    <span>会话上下文</span><b>{workContext && contextHasCapacity
                        ? `${(workContext.session_percentage ?? workContext.percentage).toFixed(0)}%`
                        : workContext && codexEstimate
                          ? `${(workContext.session_tokens ?? workContext.total_tokens).toLocaleString()} tokens`
                          : "查看"}</b>
                  </button>
                  {ctxOpen && (
                    <Suspense fallback={null}>
                      <ContextPopover report={exactContextReport} retained={cachedContext}
                        work codex={p.engine === "codex"} />
                    </Suspense>
                  )}
                  {p.engine === "claude" && autoCompactOpen && (
                    <div className="ctx-pop work-ctx-pop auto-compact-pop"
                      role="dialog" aria-label="Work 自动压缩">
                      {autoCompactControl}
                    </div>
                  )}
                </div>
              </details>
              <span className={`work-run-state ${displayedState ?? ""}`}><i />{
                p.sessionOpenError ? "恢复失败" : displayedState === null ? "正在同步" : displayedState === "idle" ? "可以继续"
                  : displayedState === "running" ? "正在工作" : stateZh[displayedState]
              }</span>
            </div>
          </div>
        ) : (<>
          {refs.open && <Suspense fallback={null}><DshReferences value={refs} onPick={pickReference} /></Suspense>}
          <div className={p.snowEffect ? "inrow snow-composer" : "inrow"}>
            {p.snowEffect && <Suspense fallback={null}><ComposerSnow /></Suspense>}
            {quoteCard}
            <AttachmentPicker key={p.draftKey} onPick={onPickFiles} disabled={locked || importing} />
            {inputControl(p.engine === "codex" || p.engine === "dsh"
              ? "输入 / 命令，$ Skill"
              : "输入 / 命令")}
            {sendControl}
          </div>
          {!p.sessionOpenError && !otherWriter && <div className="hint">
          {(canPickPermission || shownPerm) && <button
            type="button"
            className={"hint-mode" + modeCls}
            aria-busy={p.permissionProfilePending || undefined}
            onClick={openPermissions}
            disabled={settingsLocked || !!cachedPerm || !canPickPermission}
            title={deferredClaudeControls
              ? `${externalClaudeOwner} 当前权限模式未公开`
              : cachedPerm ? "上次同步的权限模式"
              : (p.engine === "codex"
                ? `执行环境：${permissionProfileName ?? "默认"}；审批：${perm?.name ?? "读取中"}`
                : "点击切换权限模式")}
          >
            <span className="hint-mode-label">{deferredClaudeControls
              ? externalClaudeOwner
              : p.permissionProfilePending ? "环境切换中…" : modeLabel}</span>
            {!deferredClaudeControls && <span className="hint-mode-ch">▾</span>}
          </button>}
          <span className="hint-kbds"><kbd>Enter</kbd> {inputState === "running" ? "补充" : "发送"}{
            inputState === "running" && <> · <kbd>Tab</kbd> 排队</>
          } · <kbd>Shift+Tab</kbd> 切模式 · <kbd>/</kbd> 命令{
            (p.engine === "codex" || p.engine === "dsh") && <> · <kbd>$</kbd> Skills</>
          }</span>
          <div className="hint-right" ref={ctxWrapRef}>
            {deferredClaudeControls ? (
              <span className="hint-control-scope"
                title={`${externalClaudeOwner}当前模型和强度未提供；接管后按 Claude 的会话记录和账号默认设置恢复`}>
                CLI 配置未同步
              </span>
            ) : <>
              <button className="hint-ctl" onClick={() => { p.onRequestModels?.(); setSheetKind("models"); }}
                disabled={settingsLocked || !!cachedModel} title={cachedModel ? "上次同步的模型" : "选择模型"}>{model?.name ?? "模型读取中"}</button>
              {(p.engine !== "antigravity" || nativeEfforts.length > 0 || cachedEffort) && (
                <button className="hint-ctl" onClick={() => setSheetKind("efforts")}
                  disabled={settingsLocked || !!cachedEffort} title={cachedEffort ? "上次同步的思考强度" : "思考强度"}>{effortName ?? "强度读取中"}</button>
              )}
            </>}
            {p.engine === "codex" && p.collaborationMode === "plan" && (
              <button
                className="hint-ctl collaboration-chip plan"
                onClick={() => p.onSetCollaborationMode("default")}
                disabled={locked}
                title="Plan 模式已开启；点击恢复默认模式（下条消息生效）"
                aria-pressed="true"
              >Plan</button>
            )}
            {p.engine === "codex" && (
              <Suspense fallback={null}><SpeedPicker model={p.model} catalog={p.catalog}
                scopeKey={p.draftKey} value={p.serviceTier}
                disabled={locked || !p.onSetServiceTier}
                onRefresh={p.onRequestModels}
                onChange={(tier) => p.onSetServiceTier?.(tier)} /></Suspense>
            )}
            {(p.engine === "codex" || p.engine === "claude" || p.engine === "antigravity") && (
              <UsageMeter
                engine={p.engine}
                open={usageOpen}
                report={p.statusReport ?? null}
                rateLimits={p.rateLimits}
                antigravityQuota={p.antigravityQuota}
                model={model?.name}
                error={p.statusError}
                loading={p.statusLoading}
                disabled={locked}
                onToggle={() => {
                  if (locked) return;
                  const opening = !usageOpen;
                  setCtxOpen(false);
                  setAutoCompactOpen(false);
                  setUsageOpen(opening);
                  if (opening) p.onRefreshUsage?.();
                }}
                onRefresh={p.onRefreshUsage}
                onOpenStatus={p.engine === "codex" && p.onStatus ? () => {
                  setUsageOpen(false);
                  p.onStatus?.();
                } : undefined}
              />
            )}
            <button
              className={"hint-ring"
                + (contextHasCapacity ? "" : " unavailable")}
              aria-expanded={ctxOpen}
              aria-label="上下文占用"
              title={cachedContext ? "上次同步的上下文占用" : "上下文占用"}
              disabled={locked}
              onClick={() => {
                if (locked) return;
                if (!ctxOpen) p.onContext();
                setUsageOpen(false);
                setAutoCompactOpen(false);
                setCtxOpen((o) => !o);
              }}
            >
              <svg viewBox="0 0 36 36" width="20" height="20" aria-hidden="true">
                <circle className="hr-track" cx="18" cy="18" r="15" />
                {contextHasCapacity ? <circle
                  className="hr-fill"
                  cx="18" cy="18" r="15"
                  strokeDasharray="94.25"
                  strokeDashoffset={94.25 * (1 - Math.min(displayedContext?.percentage ?? 0, 100) / 100)}
                  transform="rotate(-90 18 18)"
                /> : null}
              </svg>
            </button>
            {ctxOpen && (
              <Suspense fallback={null}>
                <ContextPopover report={exactContextReport} retained={cachedContext}
                  codex={p.engine === "codex"}
                  dsh={p.engine === "dsh"}
                  codexContext={p.engine === "codex" ? p.codexContext : null}
                  autoCompact={p.engine === "claude" ? p.autoCompact : null} />
              </Suspense>
            )}
            {p.engine === "claude" && autoCompactOpen && (
              <div className="ctx-pop auto-compact-pop" role="dialog"
                aria-label="自动压缩">
                {autoCompactControl}
              </div>
            )}
            {p.engine === "codex" && autoCompactOpen && (
              <div className="ctx-pop auto-compact-pop" role="dialog" aria-label="Codex 上下文上限">
                <Suspense fallback={<p>加载设置…</p>}><CodexContextControl
                  key={p.draftKey}
                  state={p.codexContext ?? null} report={exactContextReport}
                  onChange={(value) => p.onSetCodexContext?.(value) ?? false} /></Suspense>
              </div>
            )}
          </div>
          </div>}
        </>)}
      </div>

      {p.engine === "antigravity" && geminiGoalOpen && <Suspense fallback={null}>
        <GeminiGoalDialog disabled={locked || importing} onClose={() => setGeminiGoalOpen(false)}
          onSend={submitPrompt} />
      </Suspense>}

      {sheetKind !== null && <Suspense fallback={null}><CommandSheet
        open={sheetKind !== null}
        kind={sheetKind ?? "models"}
        engine={p.engine}
        catalog={p.catalog}
        onRequestModels={p.onRequestModels}
        dsh={p.dsh}
        antigravityOptions={p.antigravity?.options}
        onClose={() => setSheetKind(null)}
        currentModel={p.model}
        onPickModel={(m) => { p.onSetModel(m); setSheetKind(null); }}
        currentEffort={p.effort}
        onPickEffort={(ef) => { p.onSetEffort(ef); setSheetKind(null); }}
        currentPerm={p.perm}
        onPickPerm={(perm) => {
          p.onSetPerm(perm);
          if (p.engine !== "codex") setSheetKind(null);
        }}
        currentPermissionProfile={p.permissionProfile}
        permissionProfiles={p.permissionProfiles}
        onPickPermissionProfile={p.onSetPermissionProfile}
        currentWebSearch={p.webSearch}
        onPickWebSearch={p.onSetWebSearch}
      /></Suspense>}

      {dragOver && <AttachmentDropOverlay />}
    </div>
  );
}
