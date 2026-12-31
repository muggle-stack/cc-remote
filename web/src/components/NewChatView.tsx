import { ENGINE_LABELS, isCodeOnlyEngine, type Engine, type AntigravityOption, type NativeCommandInfo } from "../protocol";
import { dshCommandMatches } from "../dsh-commands";
import type { DshCommandInfo, DshItem, DshPreset, DshPermissionOption } from "../protocol";
// Empty-state "new chat" page: a centered composer (a la Claude app / Codex)
// with a working directory, optional model/effort overrides, and attachments.
// A null override is intentional: the wrapper/engine keeps its own local default.
/* oxlint-disable react/only-export-components */
import {
  lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, type ClipboardEvent, type SetStateAction,
} from "react";
import { EngineIcon, Icon } from "../icons";
import { SpeedPicker } from "./SpeedPicker";
import { DshModelOptions } from "./DshModelOptions";
import { newChatSpeed, normalizeSpeed, speedsFor } from "../codex-speed";
import {
  isClientSlash, isGeminiGoalCommand, matchCommands, matchSkills, modelsFor, permsFor, routeComposerInput, skillToken, slashToken, dshPermissionLabel,
  CODEX_PERMISSION_PROFILES, antigravityPermissions, antigravityChoice, antigravityModelArgument,
  type Catalog, type Effort, type Model,
} from "../data";
import { attachmentBytes, snapshotAttachmentFiles } from "../img";
import {
  readClipboardImport, resolveClipboardImport, insertClipboardText,
  type ClipboardImport,
} from "../clipboard-import";
import type { AntigravityProfileInfo, ClaudeProfileInfo, PermissionMode, CodexProfileInfo, CodexServiceTier, CodexWebSearchMode, CollaborationModeName, EngineCapabilityItem, EngineCapabilityKind, PermissionProfileInfo, QueryImg, QueryFile, Space, WorkDashboard } from "../protocol";
import { ImeSubmitGuard } from "../ime-submit";
import { useClipboardPasteGuard } from "../use-clipboard-paste-guard";
import type { PasteReceipt } from "../clipboard-paste-guard";
import { PendingImageAttachments } from "./PendingImageAttachments";
import { ChatMediaUploadProgress, DraftFileAttachments } from "./ChatMediaAttachment";
import { useChatMediaUpload } from "../use-chat-media-upload";
import { useAttachmentDrop } from "../use-attachment-drop";
import { CommandSheet } from "./CommandSheet";
import { CenteredSheet } from "./CenteredSheet";
import { ChoicePicker } from "./ChoicePicker";
import { UsageMeter } from "./UsageMeter";
import type { AntigravityQuotaView } from "../antigravity-quota";
import { AttachmentDropOverlay, AttachmentPicker } from "./AttachmentPicker";
import { VoiceInputButton, VoiceInputStatus } from "./VoiceInputButton";
import { useVoiceInput, voiceInputAvailable } from "../use-voice-input";
import { permissionProfileLabel } from "../data";
import { codexProfilePresentation } from "../codex-profile-presentation";
import {
  composePastePrompt,
  LONG_PASTE_THRESHOLD,
  makeComposerPaste,
  type ComposerPaste,
} from "../composer-pastes";
import { PasteCards } from "./PasteCards";
import { uuid } from "../util";
import { ComposerDraftStore, type ComposerDraft } from "../composer-drafts";
import {
  autoCompactSelectionLabel,
  parseAutoCompactArgument,
  type AutoCompactSelection,
} from "../auto-compact";

const AutoCompactControl = lazy(() => import("./AutoCompactControl"));
const DshPresetPicker = lazy(() => import("./DshPresetPicker"));
const ComposerSnow = lazy(() => import("./ComposerSnow"));
const GeminiGoalDialog = lazy(() => import("./GeminiGoalDialog"));

import { newChatEfforts } from "../new-chat-selection";
export { compatibleNewChatEffort, newChatCatalogRequest, resolveNewChatLocalDefaults,
  reconcileNewChatSelection, newChatEfforts } from "../new-chat-selection";

interface Props {
  voiceEnabled?: boolean;
  snowEffect?: boolean;
  draftKey?: string;
  draftStore?: ComposerDraftStore;
  editPrompt?: string | null;
  onEditConsumed?: () => void;
  dshCommands?: DshCommandInfo[];
  antigravity?: { options: AntigravityOption[]; commands: NativeCommandInfo[]; error?: string | null };
  geminiSetup?: "checking" | "offline" | "unavailable";
  engineSetupError?: string;
  dshPresets?: DshPreset[];
  dshWorkspaces?: DshItem[];
  onPickDshDirectory?: (cwd: string) => void;
  dshPermissions?: DshPermissionOption[];
  dshPreset?: string | null;
  dshError?: string | null;
  onPickDshPreset?: (value: string) => void;
  cwd: string;
  /** Authorization boundary for local execution-control choices. */
  controlScopeKey: string;
  space?: Space;
  engine?: Engine;  // which backend this new chat will use
  catalog?: Catalog;
  onRequestModels?: () => void;
  antigravityQuota?: AntigravityQuotaView;
  onAntigravityQuotaOpen?: () => void;
  skills?: EngineCapabilityItem[];
  skillsOnline?: boolean;
  skillsError?: boolean;
  onRequestSkills?: () => void;
  onOpenExtensions?: (kind: EngineCapabilityKind | "all") => void;
  model?: string | null;
  effort?: string | null;
  autoCompact?: AutoCompactSelection;
  defaultModel?: string | null;
  defaultEffort?: string | null;
  antigravityProfiles?: AntigravityProfileInfo[];
  antigravityProfileWarning?: string | null;
  claudeProfiles?: ClaudeProfileInfo[];
  defaultClaudeProfileId?: string | null;
  claudeProfileId?: string | null;
  codexProfiles?: CodexProfileInfo[];
  defaultCodexProfileId?: string | null;
  codexProfileId?: string | null;
  autoFocus?: boolean;
  createError?: string | null;
  workDashboard?: WorkDashboard | null;
  selectedProjectId?: string | null;
  onSelectProject?: (projectId: string | null) => void;
  onManageWork?: () => void;
  onPickCwd: () => void;  // open the directory picker
  onPickModel?: (model: string | null, source?: "command") => void;
  onPickEffort?: (effort: string | null) => void;
  onPickAutoCompact?: (selection: AutoCompactSelection) => void;
  antigravityProfileId?: string | null;
  onPickAntigravityProfile?: (id: string) => void;
  onPickClaudeProfile?: (profileId: string) => void;
  onPickCodexProfile?: (profileId: string) => void;
  permissionProfiles?: PermissionProfileInfo[] | null;
  onGetPermissionProfiles?: (cwd: string) => void;
  onSend: (prompt: string, images?: QueryImg[], files?: QueryFile[],
           collaborationMode?: CollaborationModeName,
           permissionMode?: PermissionMode,
           permissionProfile?: string,
           webSearch?: CodexWebSearchMode,
           serviceTier?: CodexServiceTier, nativeMode?: string, dshWorkspace?: string) => boolean;
}

interface SelectorOption {
  id: string | null;
  name: string;
  description: string;
  icon: string;
}

interface NewChatExecutionControls {
  scopeKey: string;
  collaborationMode: CollaborationModeName;
  permissionMode: PermissionMode | null;
  permissionProfile: string | null;
  webSearch: CodexWebSearchMode | null;
  serviceTier: CodexServiceTier;
  serviceTierScope?: string;
}

const defaultExecutionControls = (
  scopeKey: string,
): NewChatExecutionControls => ({
  scopeKey,
  collaborationMode: "default",
  permissionMode: null,
  permissionProfile: null,
  webSearch: null,
  serviceTier: "default",
});

function NewChatSelectorSheet({
  open, kind, options, current, dshModels, onClose, onPick, catalogUnavailable, onRequestModels,
}: {
  open: boolean;
  kind: "models" | "efforts";
  options: SelectorOption[];
  current: string | null;
  dshModels?: Model[];
  onClose: () => void;
  onPick: (value: string | null) => void;
  catalogUnavailable?: boolean;
  onRequestModels?: () => void;
}) {
  const title = kind === "models" ? "选择模型" : "选择思考强度";
  return (
    <CenteredSheet open={open} label={title} onClose={onClose}>
        <div className="sheet-scroll">
          {kind === "models" && catalogUnavailable && <>
            <div className="cmd-empty" role="status">暂未读取到模型列表，可使用本机默认配置。</div>
            {onRequestModels && <button type="button" className="cmd" onClick={onRequestModels}>
              <span className="cmd-ic"><Icon name="refresh" size={17} /></span>
              <span className="cmd-tx"><span className="cmd-nm">重新读取模型列表</span></span>
            </button>}
          </>}
          {options.map((option) => (
            <button key={option.id ?? "__local_default__"}
              className={"cmd" + (option.id === current ? " sel" : "")}
              aria-pressed={option.id === current}
              onClick={() => onPick(option.id)}>
              {kind === "efforts" && <span className="cmd-ic"><Icon name={option.icon} size={17} /></span>}
              <span className="cmd-tx">
                <span className="cmd-nm">{option.name}</span>
                <span className="cmd-ds">{option.description}</span>
              </span>
              {option.id === current
                ? <span className="cmd-check"><Icon name="check" size={19} /></span>
                : <span className="cmd-kbd" />}
            </button>
          ))}
          {!!dshModels?.length && <DshModelOptions models={dshModels} current={current} onPick={onPick} />}
        </div>
    </CenteredSheet>
  );
}

function displayModel(
  id: string | null | undefined, models: Model[],
): string | null {
  if (!id) return null;
  return models.find((candidate) => candidate.id === id)?.name ?? id;
}

function displayEffort(
  id: string | null | undefined, efforts: Effort[],
): string | null {
  if (!id) return null;
  return efforts.find((candidate) => candidate.id === id)?.name ?? id;
}

export function NewChatView({ cwd, controlScopeKey, editPrompt, onEditConsumed,
  space = "code", engine = "claude",
  catalog = {}, model = null, effort = null,
  autoCompact = { mode: "inherit", thresholdTokens: null },
  defaultModel = null, defaultEffort = null, autoFocus = true, createError,
  antigravityProfiles = [], antigravityProfileId, onPickAntigravityProfile, antigravityProfileWarning,
  claudeProfiles = [], defaultClaudeProfileId = null, claudeProfileId = null,
  codexProfiles = [], defaultCodexProfileId = null, codexProfileId = null,
  workDashboard, selectedProjectId, onSelectProject, onManageWork, onPickCwd,
  onPickModel, onPickEffort, onPickAutoCompact, onPickClaudeProfile, onRequestModels,
  onPickCodexProfile, skills, skillsOnline = true, skillsError = false, onRequestSkills,
  permissionProfiles, onGetPermissionProfiles, onOpenExtensions,
  antigravity, geminiSetup, engineSetupError, dshCommands, dshWorkspaces = [], onPickDshDirectory, dshPresets = [], dshPermissions = [], dshPreset, dshError, onPickDshPreset,
  onSend, draftKey, draftStore, voiceEnabled, snowEffect, antigravityQuota, onAntigravityQuotaOpen }: Props) {
  const [quotaOpen, setQuotaOpen] = useState(false);
  useEffect(() => {
    setQuotaOpen(false);
  }, [controlScopeKey, engine]);
  useEffect(() => {
    if (!quotaOpen) return;
    const close = (event: PointerEvent) => {
      if (event.target instanceof Element && !event.target.closest(".usage-meter-wrap")) {
        setQuotaOpen(false);
      }
    };
    document.addEventListener("pointerdown", close, true);
    return () => document.removeEventListener("pointerdown", close, true);
  }, [quotaOpen]);
  const localDrafts = useRef(new ComposerDraftStore());
  const drafts = draftStore ?? localDrafts.current;
  const key = draftKey ?? "new";
  const draftKeyRef = useRef(key);
  const [draft, setDraft] = useState(() => drafts.get(key));
  const draftRef = useRef(draft);
  const updateDraft = useCallback((update: (value: ComposerDraft) => ComposerDraft) => {
    const scope = draftKeyRef.current;
    const next = update(draftRef.current);
    draftRef.current = next;
    drafts.set(scope, next);
    setDraft(next);
  }, [drafts]);
  useLayoutEffect(() => {
    if (draftKeyRef.current === key) return;
    draftKeyRef.current = key;
    draftRef.current = drafts.get(key);
    setDraft(draftRef.current);
  }, [key, drafts]);
  const text = draft.input, images = draft.images, files = draft.files, pastes = draft.pastes;
  const setText = useCallback((value: SetStateAction<string>) => updateDraft(previous => ({
    ...previous, input: typeof value === "function" ? value(previous.input) : value,
  })), [updateDraft]);
  const setImages = useCallback((value: SetStateAction<QueryImg[]>) => updateDraft(previous => ({
    ...previous, images: typeof value === "function" ? value(previous.images) : value,
  })), [updateDraft]);
  const setFiles = useCallback((value: SetStateAction<QueryFile[]>) => updateDraft(previous => ({
    ...previous, files: typeof value === "function" ? value(previous.files) : value,
  })), [updateDraft]);
  const setPastes = useCallback((value: SetStateAction<ComposerPaste[]>) => updateDraft(previous => ({
    ...previous, pastes: typeof value === "function" ? value(previous.pastes) : value,
  })), [updateDraft]);
  useEffect(() => {
    if (editPrompt != null) { setText(editPrompt); onEditConsumed?.(); }
  }, [editPrompt, onEditConsumed, setText]);
  const mediaUpload = useChatMediaUpload(key);
  const { importing } = mediaUpload;
  const [creating, setCreating] = useState(false);
  const [sheetKind, setSheetKind] =
    useState<"models" | "efforts" | null>(null);
  const [geminiGoalOpen, setGeminiGoalOpen] = useState(false);
  useLayoutEffect(() => { setGeminiGoalOpen(false); }, [key, cwd]);
  const [autoCompactOpen, setAutoCompactOpen] = useState(false);
  const [autoCompactNotice, setAutoCompactNotice] = useState<string | null>(null);
  const [executionControls, setExecutionControls] =
    useState<NewChatExecutionControls>(
      () => defaultExecutionControls(controlScopeKey));
  const [nativeModeChoice, setNativeModeChoice] = useState<{scope: string; value: string} | null>(null);
  const nativeModeScope = engine === "antigravity" ? `${controlScopeKey}\u0000${cwd}` : controlScopeKey;
  const nativeMode = nativeModeChoice?.scope === nativeModeScope ? nativeModeChoice.value : "";
  const [permissionsOpen, setPermissionsOpen] = useState(false);
  const taRef = useRef<HTMLTextAreaElement>(null);
  const pasteGuard = useClipboardPasteGuard(taRef, `${controlScopeKey}:${cwd}:${engine}`);
  const imeSubmitRef = useRef(new ImeSubmitGuard());
  const buttonSendTimerRef = useRef<number | null>(null);
  useEffect(() => {
    if (engine === "dsh" && skillsOnline && !skillsError && dshCommands === undefined) onRequestSkills?.();
  }, [engine, skillsOnline, skillsError, dshCommands, onRequestSkills]);
  const setupBlocked = !!(geminiSetup || engineSetupError);
  const commandToken = setupBlocked ? null : slashToken(text);
  const commandMatches = commandToken === null ? [] : [...matchCommands(commandToken, engine, space, antigravity?.commands),
    ...(engine === "dsh" ? dshCommandMatches(commandToken, {commands: dshCommands ?? [], agent_preset: dshPreset}) : [])];
  // Work gets a private cwd only when created; the Code cwd cannot describe it.
  const currentSkillToken = !setupBlocked && (engine === "codex" || engine === "dsh") && space === "code"
    ? skillToken(text) : null;
  const skillMatches = currentSkillToken !== null && skills ? matchSkills(currentSkillToken, skills) : [];
  const skillLoading = currentSkillToken !== null && skills === undefined;
  const skillOpen = currentSkillToken !== null
    && (skillLoading || skillsError || currentSkillToken === "" || skillMatches.length > 0);
  const suggestionOpen = commandMatches.length > 0 || skillOpen;
  // The App's request coordinator owns in-flight deduplication. A component
  // latch would outlive reads cancelled by reconnect or cache invalidation.
  useEffect(() => {
    if (currentSkillToken === null || skills !== undefined || !skillsOnline || skillsError) return;
    onRequestSkills?.();
  }, [currentSkillToken, skills, skillsOnline, skillsError, onRequestSkills]);

  useLayoutEffect(() => {
    const textarea = taRef.current;
    if (!textarea || space !== "code") return;
    const grow = () => {
      textarea.style.height = "auto";
      textarea.style.height = `${Math.min(textarea.scrollHeight, 132)}px`;
    };
    grow();
    // Rotation, desktop resizing and the phone keyboard can change wrapping
    // without changing the draft.
    window.addEventListener("resize", grow);
    return () => window.removeEventListener("resize", grow);
  }, [text, space]);

  useEffect(() => {
    if (createError) setCreating(false);
  }, [createError]);

  useEffect(() => {
    setExecutionControls((current) => (
      current.scopeKey === controlScopeKey
        ? current
        : defaultExecutionControls(controlScopeKey)
    ));
    setPermissionsOpen(false);
    setAutoCompactOpen(false);
    setAutoCompactNotice(null);
  }, [controlScopeKey]);

  useEffect(() => {
    setExecutionControls((current) => {
      const scoped = current.scopeKey === controlScopeKey
        ? current
        : defaultExecutionControls(controlScopeKey);
      return scoped.permissionProfile === null
        ? scoped
        : { ...scoped, permissionProfile: null };
    });
  }, [controlScopeKey, cwd]);

  useEffect(() => () => {
    if (buttonSendTimerRef.current !== null) {
      window.clearTimeout(buttonSendTimerRef.current);
    }
  }, []);

  const hasAttachments = images.length > 0 || files.length > 0;
  const [voiceError, setVoiceError] = useState<string | null>(null);
  const canTalk = voiceEnabled === true && !creating && !importing
    && !text.trim() && !hasAttachments && !pastes.length && voiceInputAvailable();
  const voice = useVoiceInput(canTalk, `${key}\u0000${cwd}`, setText, setVoiceError);
  const voiceActive = voice.stage !== "idle";
  useEffect(() => { setVoiceError(null); }, [key, cwd]);
  // Effects run after paint. Derive the fail-closed defaults synchronously too,
  // so a send in the first frame after a device/surface switch cannot reuse
  // another authorization scope's choices.
  const scopedExecutionControls =
    executionControls.scopeKey === controlScopeKey
      ? executionControls
      : defaultExecutionControls(controlScopeKey);
  const {
    collaborationMode,
    permissionMode,
    permissionProfile,
    webSearch,
    serviceTier: requestedServiceTier,
  } = scopedExecutionControls;
  const updateExecutionControls = (
    patch: Partial<Omit<NewChatExecutionControls, "scopeKey">>,
  ) => {
    setExecutionControls((current) => ({
      ...(current.scopeKey === controlScopeKey
        ? current
        : defaultExecutionControls(controlScopeKey)),
      ...patch,
    }));
  };
  const accountProfiles = engine === "antigravity" ? antigravityProfiles : engine === "codex" ? codexProfiles
    : engine === "claude" ? claudeProfiles : [];
  const defaultAccountProfileId = engine === "antigravity" ? "default" : engine === "codex" ? defaultCodexProfileId
    : engine === "claude" ? defaultClaudeProfileId : null;
  const accountProfileId = engine === "antigravity" ? antigravityProfileId ?? (accountProfiles.length ? "default" : null)
    : engine === "codex" ? codexProfileId
    : engine === "claude" ? claudeProfileId : null;
  const selectedAccountProfile = accountProfiles.find(
    (profile) => profile.id === accountProfileId) ?? null;
  const selectedProfileMissing = !!accountProfileId
    && selectedAccountProfile === null;
  // A catalog read can fail while direct app-server startup still succeeds.
  // Warn without treating that transient read as an authentication verdict.
  const selectedProfileWarning = selectedProfileMissing
    ? `所选 ${ENGINE_LABELS[engine]} 账号已移除，请重新选择。`
    : selectedAccountProfile?.error ?? (engine === "antigravity" && !geminiSetup ? antigravityProfileWarning : null);
  const setupNotice = geminiSetup === "checking" ? "正在检查此设备的 Gemini 状态…"
    : geminiSetup === "offline" ? "设备连接中断，连接恢复后可使用 Gemini。"
      : engineSetupError ?? (geminiSetup === "unavailable"
        ? antigravityProfileWarning || "此设备的 Gemini 尚未就绪。请检查是否安装了 Antigravity CLI（agy），并确认 Wrapper 已启用 Gemini。"
        : engine === "dsh" ? dshError : antigravity?.error);
  const setupWarning = setupNotice && <p role={geminiSetup === "checking" ? "status" : "alert"}
    className={`newchat-profile-error${geminiSetup === "checking" ? " is-checking" : ""}`}>{setupNotice}</p>;
  const [chosenWorkspace, setChosenWorkspace] = useState<{ scope: string; id: string }>();
  const workspaceScope = JSON.stringify([controlScopeKey, cwd]);
  const workspaceChoices = engine === "dsh"
    ? dshWorkspaces.filter(w => cwd === "~" ? w.data?.home : w.detail === cwd.replace(/\/+$/, "") || w.detail === cwd) : [];
  const selectedWorkspace = chosenWorkspace?.scope === workspaceScope
    ? workspaceChoices.find(w => w.id === chosenWorkspace.id) : undefined;
  const currentWorkspace = selectedWorkspace ?? (workspaceChoices.length === 1 ? workspaceChoices[0] : undefined);
  const needsWorkspace = workspaceChoices.length > 1 && !selectedWorkspace;
  const canSend = !setupBlocked && !needsWorkspace
    && !(engine === "dsh" && (dshError || !dshPresets.some(p => p.id === dshPreset && p.available)))
    && (text.trim().length > 0 || hasAttachments || pastes.length > 0)
    && !creating && !importing && !selectedProfileMissing;
  const modelList = modelsFor(engine, catalog);
  const effectiveModel = model ?? defaultModel;
  const speedScope = `${controlScopeKey}:${accountProfileId}:${effectiveModel}`;
  const serviceTier = newChatSpeed(
    scopedExecutionControls.serviceTierScope === speedScope ? requestedServiceTier : "default",
    effectiveModel, catalog);
  useEffect(() => {
    setExecutionControls((current) => current.serviceTier === "default"
      ? current : { ...current, serviceTier: "default" });
  }, [effectiveModel, accountProfileId]);
  const effortList = newChatEfforts(engine, effectiveModel, catalog);
  const localModelName = displayModel(defaultModel, modelList);
  const localEffortName = model === null
    ? displayEffort(defaultEffort, effortList) : null;
  const modelLabel = model
    ? displayModel(model, modelList) ?? model
    : localModelName ? `本机默认 · ${localModelName}` : "本机默认";
  const effortLabel = effort
    ? displayEffort(effort, effortList) ?? effort
    : localEffortName ? `默认 · ${localEffortName}` : "默认";
  const modelOptions: SelectorOption[] = [{
    id: null,
    name: "本机默认",
    description: localModelName
      ? `使用本机配置 · ${localModelName}`
      : "不发送模型覆盖，使用本机配置",
    icon: "cpu",
  }, ...(engine === "dsh" ? [] : modelList).map((candidate) => ({
    id: candidate.id,
    name: candidate.name,
    description: candidate.ds,
    icon: candidate.ic,
  }))];
  const effortOptions: SelectorOption[] = [{
    id: null,
    name: "默认",
    description: localEffortName
      ? `使用本机配置 · ${localEffortName}`
      : "不发送强度覆盖，使用所选模型或本机配置",
    icon: "gauge3",
  }, ...effortList.map((candidate) => ({
    id: candidate.id,
    name: candidate.name,
    description: candidate.ds,
    icon: candidate.ic,
  }))];

  const onPick = async (fl: FileList | File[] | null, clipboard?: ClipboardImport, paste?: PasteReceipt) => {
    const targetDraftKey = draftKeyRef.current;
    const operation = mediaUpload.begin(targetDraftKey);
    if (!operation) return;
    const finishImport = drafts.beginImport();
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
        if (batch.images.length) setImages(previous => [...previous, ...batch.images]);
        if (batch.files.length) setFiles(previous => [...previous, ...batch.files]);
      } else if (batch.images.length || batch.files.length) {
        const prior = drafts.get(targetDraftKey);
        drafts.set(targetDraftKey, { ...prior,
          images: [...prior.images, ...batch.images], files: [...prior.files, ...batch.files] });
      }
      const errors = [...imported.errors, ...batch.errors];
      if (errors.length && draftKeyRef.current === targetDraftKey && !operation.signal.aborted) {
        window.alert(errors.join("；"));
      }
    } catch {
      if (draftKeyRef.current === targetDraftKey && !operation.signal.aborted) {
        window.alert("附件导入失败，请重新添加；已输入的文字会保留。");
      }
    } finally {
      operation.finish();
      finishImport();
    }
  };
  const dragOver = useAttachmentDrop("main", creating || importing, onPick);

  const onPaste = (e: ClipboardEvent<HTMLTextAreaElement>) => {
    const clipboard = readClipboardImport(e.clipboardData, images.length + files.length);
    const paste = pasteGuard.capture(e.currentTarget, clipboard);
    const pastedText = clipboard.text;
    const attachments = clipboard.files.length || clipboard.images.length
      || clipboard.errors.length;
    const inlineGoal = isGeminiGoalCommand(engine, e.currentTarget.value.trim() || pastedText);
    if (!paste.acceptText) {
      e.preventDefault();
      if (!attachments) return;
    }
    if (!attachments && (pastedText.length <= LONG_PASTE_THRESHOLD || inlineGoal)) return;
    e.preventDefault();
    if (paste.acceptText && pastedText.length > LONG_PASTE_THRESHOLD && !inlineGoal) {
      setPastes((current) => [...current, makeComposerPaste(pastedText, uuid())]);
    } else if (paste.acceptText && pastedText) insertClipboardText(e.currentTarget, pastedText, setText);
    if (attachments) void onPick(null, clipboard, paste);
  };

  const submitPrompt = (value: string, mode = collaborationMode, permission = permissionMode): boolean => {
    if (setupBlocked || needsWorkspace) return false;
    const raw = value.trim();
    const composed = composePastePrompt(pastes, raw, isGeminiGoalCommand(engine, raw));
    if (!composed.ok) {
      window.alert(`消息内容超过上限（最多 ${composed.maxChars.toLocaleString()} 个字符）`);
      return false;
    }
    const prompt = composed.prompt;
    if ((!prompt && !hasAttachments) || creating || mediaUpload.isImporting()
        || selectedProfileMissing) return false;
    setCreating(true);
    const queued = onSend(
      prompt, images.length ? images : undefined, files.length ? files : undefined,
      engine === "codex" ? mode : undefined,
      engine === "codex" ? permission ?? "never" : permission ?? undefined,
      engine === "codex" ? permissionProfile ?? undefined : undefined,
      engine === "codex" ? webSearch ?? undefined : undefined,
      engine === "codex" ? serviceTier : undefined, isCodeOnlyEngine(engine) ? nativeMode || undefined : undefined,
      selectedWorkspace?.id);
    if (!queued) setCreating(false);
    return queued;
  };

  const runClientSlash = (slash: string, args: string) => {
    if (engine === "antigravity" && slash === "goal") {
      if (!antigravity?.commands.some(command => command.name === "goal")) {
        setAutoCompactNotice("当前 Gemini 尚未提供 /goal 命令。");
        return;
      }
      setGeminiGoalOpen(true);
      setText("");
      setAutoCompactNotice(null);
      return;
    }
    const extensionKinds: Partial<Record<string, EngineCapabilityKind | "all">> = {
      extensions: "all", skills: "skill", plugins: "plugin",
      apps: "app", mcp: "mcp", hooks: "hook",
    };
    const extensionKind = extensionKinds[slash];
    if (extensionKind) {
      if (space === "work") {
        setAutoCompactNotice("Work 会在创建后分配独立目录，请开始对话后查看扩展。");
      } else if (onOpenExtensions) {
        onOpenExtensions(extensionKind);
        setText("");
        setAutoCompactNotice(null);
      } else setAutoCompactNotice("扩展目录当前不可用。");
      return;
    }
    if (slash === "model") {
      if (args && engine === "antigravity") {
        if (!antigravity?.options.length) {
          setAutoCompactNotice(antigravity?.error || "Gemini 模型目录尚未就绪。");
          return;
        }
        const choice = antigravityModelArgument(antigravity.options, args);
        if (!choice) {
          setAutoCompactNotice("当前 Gemini 模型目录没有这个模型或思考档位。");
          return;
        }
        const pick = choice.category === "model" ? onPickModel : onPickEffort;
        if (!pick) {
          setAutoCompactNotice("模型设置当前不可用。");
          return;
        }
        pick(choice.value);
        setAutoCompactNotice(null);
      } else if (args) {
        const selected = modelList.find(candidate =>
          candidate.id === args || candidate.name.toLowerCase() === args.toLowerCase());
        if (!onPickModel) {
          setAutoCompactNotice("模型设置当前不可用。");
          return;
        }
        // Native engines accept hidden/provider IDs that discovery may omit.
        onPickModel(selected?.id ?? args, "command");
        setAutoCompactNotice(`已选择模型：${selected?.name ?? args}`);
      } else {
        onRequestModels?.();
        setSheetKind("models");
      }
      setText("");
      return;
    }
    if (slash === "open") {
      onPickCwd();
      setAutoCompactNotice(args ? "请在目录选择器中选择工作目录。" : null);
      setText("");
      return;
    }
    if (slash === "clear") {
      setText(""); setImages([]); setFiles([]); setPastes([]);
      setAutoCompactNotice(null);
      return;
    }
    if (slash === "permissions") {
      if (args && engine === "antigravity") {
        const choice = antigravityChoice(antigravity?.options, "mode", args);
        if (!choice) {
          setAutoCompactNotice(antigravity?.options.length
            ? "当前 Gemini 会话没有这个权限模式。"
            : "Gemini 权限模式尚未就绪。");
          return;
        }
        setNativeModeChoice({ scope: nativeModeScope, value: choice.value });
        setAutoCompactNotice(null);
      } else {
        setPermissionsOpen(true);
        if (engine === "codex") onGetPermissionProfiles?.(cwd);
      }
      setText("");
      return;
    }
    if ((slash === "plan" || slash === "normal") && engine === "claude") {
      const permission = slash === "plan" ? "plan" : "bypassPermissions";
      updateExecutionControls({ permissionMode: permission });
      if (args) submitPrompt(args, collaborationMode, permission);
      else {
        setText("");
        setAutoCompactNotice(slash === "plan" ? "新会话将使用计划模式。" : "已切换为 Bypass Permissions。");
      }
      return;
    }
    if ((slash === "plan" || slash === "normal") && engine === "codex") {
      const nextMode = slash === "plan" ? "plan" : "default";
      updateExecutionControls({ collaborationMode: nextMode });
      if (args) submitPrompt(args, nextMode);
      else {
        setText("");
        setAutoCompactNotice(nextMode === "plan" ? "新会话将使用计划模式。" : "已切换为普通模式。");
      }
      return;
    }
    if (slash === "fast" && engine === "codex") {
      const available = speedsFor(effectiveModel, catalog);
      const fastTier = normalizeSpeed("fast");
      if (!available.known) {
        onRequestModels?.();
        setAutoCompactNotice("正在读取当前模型支持的速度，请稍后重试。");
        return;
      }
      if (!available.options.some(option => option.id === fastTier)) {
        setAutoCompactNotice("当前模型不支持快速模式。");
        return;
      }
      const nextTier = serviceTier === fastTier ? "default" : fastTier;
      updateExecutionControls({ serviceTier: nextTier, serviceTierScope: speedScope });
      setText("");
      setAutoCompactNotice(nextTier === fastTier ? "已切换为快速模式。" : "已切换为标准速度。");
      return;
    }
    if (slash === "autocompact") {
      if (engine !== "claude") {
        setAutoCompactNotice("创建 Codex 会话后，可单独设置压缩阈值。");
        setText("");
        return;
      }
      if (!args) {
        setAutoCompactOpen(true);
        setAutoCompactNotice(null);
        setText("");
        return;
      }
      const parsed = parseAutoCompactArgument(args);
      if (!parsed.ok) {
        setAutoCompactNotice(parsed.error);
        return;
      }
      if (!onPickAutoCompact) {
        setAutoCompactNotice("自动压缩设置当前不可用。");
        return;
      }
      onPickAutoCompact(parsed.selection);
      setAutoCompactNotice(
        `已设置自动压缩：${autoCompactSelectionLabel(parsed.selection)}`,
      );
      setText("");
      return;
    }
    // These act on a native session. Keep the draft (including any arguments)
    // and do not create a model turn pretending that the command was executed.
    setAutoCompactNotice(`/${slash} 需要已有会话，请开始对话后使用。`);
  };

  const send = (value = taRef.current?.value ?? text) => {
    if (creating || mediaUpload.isImporting() || selectedProfileMissing || setupBlocked) return;
    const route = routeComposerInput(value, engine, space);
    if (route.kind === "empty") return;
    if (route.kind === "blocked") { setAutoCompactNotice(route.message); return; }
    if (route.kind === "client") { runClientSlash(route.slash, route.args); return; }
    submitPrompt(route.prompt);
  };

  const pickCommand = (slash: string) => {
    if (commandMatches.find(command => command.slash === slash)?.unavailable) return;
    if (creating || mediaUpload.isImporting() || selectedProfileMissing) return;
    if (slash !== "autocompact" && isClientSlash(engine, slash)) {
      runClientSlash(slash, "");
    } else {
      setText(`/${slash} `);
      taRef.current?.focus();
    }
  };
  const pickSkill = (name: string) => {
    setText(`${engine === "dsh" ? "/" : "$"}${name} `);
    taRef.current?.focus();
  };

  const requestButtonSend = () => {
    if (buttonSendTimerRef.current !== null) return;
    buttonSendTimerRef.current = window.setTimeout(() => {
      buttonSendTimerRef.current = null;
      send();
    }, 0);
  };
  const cwdButton = (
    <button className="newchat-cwd" onClick={onPickCwd}
      title="更改工作目录" disabled={creating}>
      <Icon name="folder" size={16} />
      <span className="newchat-cwd-path">
        {cwd === "~" ? "~ · 主目录" : (cwd || "未指定目录")}
      </span>
      <Icon name="edit" size={13} />
    </button>
  );
  const showProfileSelector = accountProfiles.length > 1
    || selectedProfileMissing;
  const pickAccountProfile = engine === "antigravity" ? onPickAntigravityProfile : engine === "codex"
    ? onPickCodexProfile : onPickClaudeProfile;
  const profileSelector = engine === "dsh" ? (
    <Suspense fallback={null}><DshPresetPicker presets={dshPresets} value={dshPreset}
      onChange={onPickDshPreset} disabled={creating || importing} /></Suspense>
  ) : showProfileSelector ? (
    <ChoicePicker key={`${controlScopeKey}:account`} className="newchat-profile"
      showChevron={space === "work"}
      label={`选择 ${ENGINE_LABELS[engine]} 账号`}
      value={accountProfileId ?? ""} onChange={value => pickAccountProfile?.(value)}
      disabled={creating || importing || !pickAccountProfile}
      options={[
        ...(selectedProfileMissing && accountProfileId
          ? [{ value: accountProfileId, label: "已移除账号", disabled: true }] : []),
        ...(engine === "antigravity" && !accountProfiles.length
          ? [{ value: "default", label: "default", icon: "user" as const }] : []),
        ...accountProfiles.map(profile => ({ value: profile.id,
          label: codexProfilePresentation(accountProfiles, defaultAccountProfileId, profile.id, engine === "antigravity")?.fullLabel ?? profile.label,
          description: profile.error ? "目录暂不可用" : undefined, icon: "user",
        })),
      ]}>
      <Icon name="user" size={14} />{space === "work" && <span>账号</span>}
      <b>{selectedProfileMissing ? "已移除账号" : codexProfilePresentation(
        accountProfiles, defaultAccountProfileId, accountProfileId, engine === "antigravity",
      )?.fullLabel ?? "选择账号"}</b>
    </ChoicePicker>
  ) : null;
  const profileWarning = selectedProfileWarning && !engineSetupError ? (
    <div className="newchat-profile-error" role="status">
      <Icon name="warning" size={14} />
      <span>{selectedProfileWarning}</span>
    </div>
  ) : null;
  const input = (
    <textarea className="newchat-input" data-chat-composer
      placeholder={space === "work" ? "描述要完成的工作，或上传文档、表格、演示…"
        : engine === "codex" ? "输入 / 命令，$ Skill" : "输入 / 命令"}
      aria-label="新会话消息" ref={taRef}
      value={voiceActive ? voice.transcript : text} onChange={(e) => {
        setText(e.target.value);
        setAutoCompactNotice(null);
        setVoiceError(null);
      }} onPaste={(event) => { if (voiceActive) event.preventDefault(); else onPaste(event); }}
      autoFocus={autoFocus} rows={space === "work" ? 3 : 1}
      disabled={creating || importing}
      readOnly={voiceActive}
      onCompositionStart={() => imeSubmitRef.current.startComposition()}
      onCompositionEnd={(e) => {
        imeSubmitRef.current.endComposition();
        setText(e.currentTarget.value);
      }}
      onKeyDown={(e) => {
        if (voiceActive) {
          if (e.key === "Escape") voice.cancel();
          if (e.key === "Enter" || e.key === "Escape") e.preventDefault();
          return;
        }
        if (e.key === "Tab" && e.shiftKey) {
          e.preventDefault();
          if (engine === "codex") {
            updateExecutionControls({ collaborationMode: collaborationMode === "plan" ? "default" : "plan" });
          } else if (isCodeOnlyEngine(engine)) {
            const modes = engine === "antigravity" ? geminiModes.map(mode => mode.id)
              : dshPermissions.filter(mode => mode.value !== "custom").map(mode => mode.value);
            const current = modes.indexOf((engine === "antigravity" ? geminiMode : nativeMode) ?? "");
            if (modes.length) setNativeModeChoice({
              scope: nativeModeScope, value: modes[(current + 1) % modes.length],
            });
          } else {
            const modes = permsFor(engine);
            const current = modes.findIndex(mode => mode.id === permissionMode);
            updateExecutionControls({ permissionMode: modes[(current + 1) % modes.length].id as PermissionMode });
          }
          return;
        }
        if (e.key === "Escape" && suggestionOpen) {
          e.preventDefault(); setText(""); return;
        }
        if (!imeSubmitRef.current.shouldSubmitKey({
          key: e.key, shiftKey: e.shiftKey,
          isComposing: e.nativeEvent.isComposing, keyCode: e.nativeEvent.keyCode,
        })) return;
        e.preventDefault();
        if (commandMatches.length && commandToken) {
          pickCommand(commandMatches[0].slash);
          return;
        }
        if (skillMatches.length && currentSkillToken !== null) {
          pickSkill(skillMatches[0].name); return;
        }
        if (commandToken === "" || currentSkillToken === "") return;
        send(e.currentTarget.value);
      }} />
  );
  const attachmentPicker = (
    <AttachmentPicker key={controlScopeKey} onPick={onPick}
      label={space === "work" ? "添加资料" : "添加附件"}
      disabled={creating || importing} />
  );
  const sendButton = canTalk || voiceActive ? (
    <VoiceInputButton stage={voice.stage}
      start={(gesture) => { setVoiceError(null); voice.start(gesture); }}
      release={voice.release} cancel={voice.cancel} />
  ) : (
    <button className="newchat-send" aria-label="开始" title="开始新对话"
      onPointerDown={() => {
        if (imeSubmitRef.current.shouldCommitBeforeButtonSubmit()) taRef.current?.blur();
      }}
      onClick={requestButtonSend} disabled={!canSend}>
      <Icon name="send" size={20} />{space === "work" && "开始"}
    </button>
  );
  const geminiModes = antigravityPermissions(antigravity?.options);
  const geminiMode = nativeMode || antigravity?.options.find(option => option.category === "mode")?.current;
  const accessControl = engine === "antigravity" ? (geminiModes.length > 0 && (
    <button type="button" className="newchat-access" title="选择权限模式"
      onClick={() => setPermissionsOpen(true)} disabled={creating || importing}>
      <Icon name="shield" size={14} /><span>{geminiModes.find(mode => mode.id === geminiMode)?.name ?? "默认权限"}</span>
    </button>
  )) : engine === "dsh" ? (
    <button type="button" className="newchat-access" title="选择权限模式"
      onClick={() => setPermissionsOpen(true)} disabled={creating || importing}>
      <Icon name="shield" size={14} /><span>{nativeMode ? dshPermissionLabel(nativeMode,
        dshPermissions.find(p => p.value === nativeMode)?.name) : "默认权限"}</span>
    </button>
  ) : engine === "codex" ? (
    <button type="button" className="newchat-access"
      onClick={() => {
        setPermissionsOpen(true);
        onGetPermissionProfiles?.(cwd);
      }}
      disabled={creating || importing}
      title={`执行环境：${permissionProfileLabel(permissionProfile) ?? "默认"}；审批：${permissionMode ?? "never"}；网页搜索：${webSearch ?? "默认"}`}>
      <Icon name="shield" size={14} />
      <span>{permissionProfileLabel(permissionProfile) ?? (space === "work" ? "Work 私有工作区" : "默认环境")}</span>
    </button>
  ) : (
    <button type="button" className="newchat-access" title="选择权限模式"
      onClick={() => setPermissionsOpen(true)} disabled={creating || importing}>
      <Icon name={permsFor(engine).find(mode => mode.id === permissionMode)?.ic ?? "shield"} size={14} />
      <span>{permsFor(engine).find(mode => mode.id === permissionMode)?.short ?? (space === "work" ? "Accept Edits" : "默认权限")}</span>
    </button>
  );

  return (
    <div className={"newchat " + (space === "work" ? "work-newchat" : "code-newchat")}>
      {dragOver && <AttachmentDropOverlay />}
      <div className="newchat-card">
        <div className="newchat-greet">
          <EngineIcon engine={engine} size={30} />
          <span>{space === "work" ? "开始一项工作" : "开始新对话"}</span>
        </div>
        {space === "work" ? (
          <>
            <div className="work-private-note"><Icon name="lock" size={14} />
              默认只访问这项工作的私有目录；需要其他资料时直接上传。
            </div>
            {(profileSelector || profileWarning || setupWarning) && (
              <div className="newchat-context work-profile-context">
                {profileSelector}
                {profileWarning}
                {setupWarning}
              </div>
            )}
            <div className="work-project-bar">
              <select value={selectedProjectId ?? ""}
                onChange={(event) => onSelectProject?.(event.target.value || null)}>
                <option value="">不归入项目</option>
                {(workDashboard?.projects ?? []).map((project) =>
                  <option key={project.project_id} value={project.project_id}>{project.name}</option>)}
              </select>
              <button type="button" onClick={onManageWork}><Icon name="folder" size={15} />管理项目与资料</button>
            </div>
            {workDashboard && <div className="work-overview">
              <span>{workDashboard.projects.length} 个项目</span>
              <span>{workDashboard.sources.length} 份资料</span>
              <span>{workDashboard.schedules.length} 个定时任务</span>
              <span>{workDashboard.plugins.length} 个工作模板</span>
            </div>}
          </>
        ) : (
          <div className="newchat-context">
            {profileSelector}
            {cwdButton}
            {engine === "dsh" && dshWorkspaces.length > 0 && <ChoicePicker className="newchat-profile"
              label="选择 DSH 工作区"
              value={currentWorkspace?.id ?? ""}
              disabled={creating || importing}
              options={dshWorkspaces.map(w => ({
                value: w.id, label: w.title,
                description: [w.data?.unavailable && "主目录不可用", w.detail, w.id].filter(Boolean).join(" · "),
              }))}
              onChange={id => {
                const directory = dshWorkspaces.find(w => w.id === id)?.detail;
                if (!directory) return;
                setChosenWorkspace({ scope: JSON.stringify([controlScopeKey, directory]), id });
                onPickDshDirectory?.(directory);
              }}>
              <b>{currentWorkspace?.title ?? "选择工作区"}</b>
            </ChoicePicker>}
            {currentWorkspace?.data?.unavailable === true && <p className="newchat-profile-error" role="status">
              DSH 无法访问工作区主目录，请检查目录或选择其他工作区。
            </p>}
            {needsWorkspace && <p className="newchat-profile-error" role="status">
              此目录对应多个 DSH 工作区，请先选择工作区。
            </p>}
            {profileWarning}
            {setupWarning}
          </div>
        )}

        {space === "work" && !text && !hasAttachments && pastes.length === 0 && (
          <div className="work-starters" aria-label="常用工作类型">
            {[
              ["read", "整理文档", "帮我整理这份资料，输出一份结构清晰的文档。"],
              ["plan", "分析表格", "分析我上传的表格，找出关键结论并生成图表。"],
              ["book", "建立资料库", "把我提供的资料整理成可持续补充的知识库。"],
              ["spark", "制作演示", "根据我提供的内容制作一份演示文稿。"],
            ].map(([icon, label, prompt]) => (
              <button key={label} type="button" onClick={() => {
                setText(prompt); window.setTimeout(() => taRef.current?.focus(), 0);
              }}><Icon name={icon} size={16} /><span>{label}</span></button>
            ))}
          </div>
        )}

        {mediaUpload.progress && <ChatMediaUploadProgress progress={mediaUpload.progress} onCancel={mediaUpload.cancel} />}
        {(hasAttachments || pastes.length > 0) && (
          <div className="attach show newchat-attach">
            <PendingImageAttachments images={images}
              onRemove={(index) => setImages((previous) =>
                previous.filter((_, candidate) => candidate !== index))} />
            <DraftFileAttachments draftKey={key} files={files} onRemove={(index) =>
              setFiles(previous => previous.filter((_, i) => i !== index))} />
            <PasteCards pastes={pastes} onChange={setPastes}
              disabled={creating || importing} />
          </div>
        )}

        <div className="newchat-editor">
          <VoiceInputStatus stage={voice.stage} />
          {suggestionOpen && !creating && !importing && (
            <div className="cmd-pop" role="listbox" aria-label={skillOpen ? "Skills" : "命令"} data-lock-horizontal-swipe>
              {commandMatches.map(command => (
                <button key={command.slash} type="button" className="cmd" disabled={command.unavailable}
                  onClick={() => pickCommand(command.slash)}>
                  <span className="cmd-ic"><Icon name={command.ic} size={17} /></span>
                  <span className="cmd-tx">
                    <span className="cmd-nm"><span className="slash">/{command.slash}</span></span>
                    <span className="cmd-ds">{command.slash === "model"
                      ? "选择模型，或输入 /model 模型名称"
                      : `${command.name} — ${command.ds}`}</span>
                  </span>
                  <span className="cmd-kbd">↵</span>
                </button>
              ))}
              {skillOpen && (!skillsOnline ? (
                <div className="cmd-empty">连接恢复后将重新读取 Skills…</div>
              ) : skillsError ? (
                <>
                  <div className="cmd-empty" role="status">Skills 读取失败，请重试。</div>
                  <button type="button" className="cmd" onClick={onRequestSkills}>
                    <span className="cmd-tx"><span className="cmd-nm">重试读取 Skills</span></span>
                  </button>
                </>
              ) : skillLoading ? (
                <div className="cmd-empty">正在读取 Skills…</div>
              ) : skillMatches.length > 0 ? skillMatches.map(skill => (
                <button key={skill.name} type="button" className="cmd" onClick={() => pickSkill(skill.name)}>
                  <span className="cmd-ic"><Icon name="spark" size={17} /></span>
                  <span className="cmd-tx">
                    <span className="cmd-nm"><span className="slash">${skill.name}</span></span>
                    <span className="cmd-ds">{skill.description || "调用此 Skill"}</span>
                  </span>
                  <span className="cmd-kbd">↵</span>
                </button>
              )) : <div className="cmd-empty">当前目录没有已启用的 Skills</div>)}
            </div>
          )}
          {space === "code" ? (
            <div className={snowEffect ? "newchat-inputbar snow-composer" : "newchat-inputbar"}>
              {snowEffect && <Suspense fallback={null}><ComposerSnow /></Suspense>}
              {attachmentPicker}{input}{sendButton}
            </div>
          ) : input}
        </div>

        <div className="newchat-foot">
          {accessControl}
          <div className="newchat-ctls">
            {space === "work" && attachmentPicker}
            {space === "code" && engine === "codex" && collaborationMode === "plan" && (
              <button type="button" className="hint-ctl newchat-plan"
                disabled={creating || importing}
                title="计划模式，点击切换为普通模式"
                onClick={() => updateExecutionControls({ collaborationMode: "default" })}>
                <Icon name="plan" size={13} />计划
              </button>
            )}
            <button type="button" className="hint-ctl"
              onClick={() => { onRequestModels?.(); setSheetKind("models"); }}
              title="选择模型" disabled={creating || importing || !onPickModel || setupBlocked}>
              <span title={modelLabel}>{space === "code"
                ? displayModel(effectiveModel, modelList) ?? "本机默认" : modelLabel}</span>
            </button>
            {(engine !== "antigravity" || (antigravity && effortList.length > 0)) && (
              <button type="button" className="hint-ctl"
                onClick={() => setSheetKind("efforts")}
                title="选择思考强度"
                disabled={creating || importing || !onPickEffort}>
                <span title={effortLabel}>{space === "code"
                  ? displayEffort(effort, effortList) ?? localEffortName ?? "默认" : effortLabel}</span>
              </button>
            )}
            {engine === "codex" && (
              <SpeedPicker newSession model={effectiveModel} catalog={catalog}
                value={serviceTier} scopeKey={`${controlScopeKey}:${accountProfileId}`}
                disabled={creating || importing} onRefresh={onRequestModels}
                onChange={(tier) => updateExecutionControls({
                  serviceTier: tier, serviceTierScope: speedScope,
                })} />
            )}
            {space === "code" && engine === "antigravity" && !geminiSetup && (
              <UsageMeter engine="antigravity" report={null} open={quotaOpen}
                antigravityQuota={antigravityQuota} model={displayModel(effectiveModel, modelList)}
                onRefresh={onAntigravityQuotaOpen}
                disabled={creating || importing} onToggle={() => {
                  if (!quotaOpen) onAntigravityQuotaOpen?.();
                  setQuotaOpen(!quotaOpen);
                }} />
            )}
          </div>
          {(space === "work" || createError || importing || creating || autoCompactNotice || voiceError) && (
            <div className="newchat-foot-right">
            <span className="newchat-hint" role="status">{createError
              ? `创建失败：${createError}`
              : importing ? "正在导入附件…"
                : creating ? "正在创建会话…"
                  : voiceError ?? autoCompactNotice ?? "Enter 发送"}</span>
            {space === "work" && sendButton}
          </div>
          )}
        </div>
      </div>

      {engine === "antigravity" && geminiGoalOpen && <Suspense fallback={null}>
        <GeminiGoalDialog disabled={creating || importing || selectedProfileMissing}
          onClose={() => setGeminiGoalOpen(false)} onSend={prompt => {
            // Creation failure recovery uses the main composer's saved draft.
            setText(prompt);
            return submitPrompt(prompt);
          }} />
      </Suspense>}

      <NewChatSelectorSheet
        open={sheetKind !== null}
        kind={sheetKind ?? "models"}
        dshModels={sheetKind === "models" && engine === "dsh" ? modelList : undefined}
        options={sheetKind === "efforts" ? effortOptions : modelOptions}
        catalogUnavailable={(engine === "codex" || engine === "antigravity") && modelList.length === 0}
        onRequestModels={onRequestModels}
        current={sheetKind === "efforts" ? effort : model}
        onClose={() => setSheetKind(null)}
        onPick={(value) => {
          if (sheetKind === "efforts") onPickEffort?.(value);
          else onPickModel?.(value);
          setSheetKind(null);
        }}
      />
      <CenteredSheet open={autoCompactOpen} label="新会话自动压缩"
        className="auto-compact-sheet" onClose={() => setAutoCompactOpen(false)}>
          <div className="sheet-scroll">
            <Suspense fallback={
              <div className="ctx-pop-loading">读取自动压缩设置…</div>}>
              <AutoCompactControl value={autoCompact}
                newSession
                disabled={creating || importing}
                onChange={(selection) => {
                  onPickAutoCompact?.(selection);
                  setAutoCompactNotice(
                    `已设置自动压缩：${autoCompactSelectionLabel(selection)}`,
                  );
                }} />
            </Suspense>
          </div>
      </CenteredSheet>
      <CommandSheet
        open={permissionsOpen}
        kind="perms"
        engine={engine}
        dshPermissions={engine === "dsh" ? dshPermissions : undefined}
        antigravityOptions={antigravity?.options}
        onClose={() => setPermissionsOpen(false)}
        currentPerm={engine === "antigravity" ? geminiMode : engine === "dsh" ? nativeMode : permissionMode ?? (engine === "codex" ? "never" : undefined)}
        onPickPerm={(mode) => {
          if (isCodeOnlyEngine(engine)) {
            setNativeModeChoice({ scope: nativeModeScope, value: mode });
            setPermissionsOpen(false);
            return;
          }
          updateExecutionControls({ permissionMode: mode as PermissionMode });
          if (engine === "claude") setPermissionsOpen(false);
        }}
        onUseDefaultPerm={engine === "claude" || isCodeOnlyEngine(engine) ? () => {
          if (isCodeOnlyEngine(engine)) setNativeModeChoice({ scope: nativeModeScope, value: "" });
          else updateExecutionControls({ permissionMode: null });
          setPermissionsOpen(false);
        } : undefined}
        currentPermissionProfile={permissionProfile ?? (space === "work" ? "cc_remote_work" : null)}
        permissionProfiles={space === "work" ? [
          { id: "cc_remote_work", allowed: true },
          ...(permissionProfiles ?? CODEX_PERMISSION_PROFILES).filter(profile => profile.id !== "cc_remote_work"),
        ] : permissionProfiles}
        onPickPermissionProfile={(profile) => updateExecutionControls({
          permissionProfile: profile,
        })}
        currentWebSearch={webSearch}
        onPickWebSearch={(mode) => updateExecutionControls({
          webSearch: mode,
        })}
      />
    </div>
  );
}
