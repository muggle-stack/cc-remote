import { AsyncQuestionStore } from "./async-question-state";
import { QuestionNotificationGate, questionNotificationId, questionNotificationPresentation } from "./question-notification";
import { SessionStatus } from "./components/SessionStatus";
import { canSubmitSteer } from "./pending-steers";
import { useWebUpdate } from "./use-web-update";
import { WEB_BUILD } from "./web-build";
import { useAppUpdates } from "./use-app-updates";
import { appUpdateFeedback, newerVersion, UPDATE_TERMINAL } from "./app-updates";
const AppUpdateSheet = lazy(() => import("./components/AppUpdateSheet"));
import { useDshSidechats } from "./use-dsh-sidechats";
import { useBtwActivity } from "./use-btw-activity";
import { lazyDshApi } from "./lazy-dsh-api";
import type { DshPanelSelection } from "./components/DshPanel";
import {
  harmonyPushSnapshot, subscribeHarmonyPush, hasHarmonyPush,
  requestHarmonyPermission, confirmHarmonyPermission,
} from "./harmony-push";
import { RightPanelPresentation, RetainedPanelData, rekeyPanelScope } from "./right-panel-presentation";
import { RetainedPanel } from "./components/RetainedPanel";
import { ArtifactReadingMemory, type ArtifactReadingState } from "./artifact-reading-state";
import { ENGINE_LABELS, PROTOCOL_VERSION, type DshCommandInfo, type FilePreview, type DirectoryActionScope, type PreviewAsset, type ServerEvent } from "./protocol";
import type { PreviewDeviceSelection } from "./components/ArtifactHeader";
const DirectoryActionSheet = lazy(() => import("./components/DirectoryActionSheet"));
import { resolveRelatedSession, relatedSessionTitle } from "./session-messages";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useEffectEvent,
  useLayoutEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { RelayWs, sessionScopeKey, type EventOwnership } from "./ws";
import { useAntigravityQuota } from "./antigravity-quota";
import { DeviceViewCache } from "./device-view-cache";
import {
  composerContextReadout, readComposerReadout, saveComposerReadout,
} from "./composer-readout-cache";
import type { QueryAcceptanceResult } from "./outbox";
import { forgetQuery, QueryRecovery, saveQuery, type SavedQuery } from "./query-recovery";
import { RemoteViewerContext, useRemoteViewerLinks } from "./remote-viewer-context";
import { supportsQuestionHistory } from "./appearance";
import { compactProcess, ProcessAppearance } from "./process-appearance";
// Header layout is shared by all engines. Only load the question browser when enabled.
import "./components/ClaudeQuestionHistory.css";
const ClaudeQuestionHistory = lazy(() => import("./components/ClaudeQuestionHistory").then(
  m => ({ default: m.ClaudeQuestionHistory })));
import { ViewerPagesProvider } from "./components/ViewerPagesProvider";
import { MANUAL_UNREAD_STORAGE } from "./manual-unread-storage";
import type { ViewerPage } from "./remote-viewer";
import { readViewerSelections, writeViewerSelections, viewerScopeKey, setViewerSelection,
  type ViewerSelection } from "./remote-viewer";
import {
  createRuntime,
  deferredQueueCapacity,
  detailViewKey,
  initialState,
  modelCatalogScopeKey,
  nativeProfileSessionId,
  reduce,
  type Action,
  type AppState,
  type FilePreviewSource,
  type PendingQuery,
  type PreviewAuthorizationState,
  type SessionRuntime,
} from "./reducer";
import type { Turn } from "./domain/conversation";
import { matchesPinnedTurn, pinnedTurnsShortcut, samePinSource, usePinnedTurns, type PinnedTurn, type PinSource } from "./turn-pins";
import type { SearchRead, SearchTarget } from "./use-session-search";
import { matchesNavigationTurn, TURN_NAVIGATION_LATEST, type TurnNavigationMark } from "./turn-navigation";
import { mergeNavigationArchive, useNavigationArchive, useTurnNavigation, useTurnNavigationMarks,
  type TurnNavigationResult, type TurnNavigationSource } from "./use-turn-navigation";
import { uuid } from "./util";
import { TurnFilePageRequests, type LoadTurnFilePage } from "./turn-file-pages";
import { Icon } from "./icons";
import type { ChatViewHandle } from "./components/ChatView";
const ChatView = lazy(() => import("./components/ChatView").then(m => ({ default: m.ChatView })));
import { useChatReadingMemory } from "./chat-reading-memory";
import type { QuestionDraft } from "./components/QuestionSheet";
import { Composer, type SidechatDraft } from "./components/Composer";
import { SidebarToggle } from "./components/SidebarToggle";
import { SidebarShell, SidebarState } from "./components/SidebarLayout";
import { useSidebarController } from "./sidebar-state";

const BackgroundTaskControl = lazy(() => import("./components/BackgroundTaskControl"));
import type { QueuedQueryEditor } from "./components/QueuedQueryDialog";
import { HeaderFeedback } from "./components/HeaderFeedback";
import { headerConnectionPhase, isHeaderNotice } from "./header-feedback";
import { presentCommandProblem, presentSidechatOpenProblem } from "./problem-presentation";
import { sessionControlHasOtherWriter, sessionControlNeedsCwd } from "./session-control-ui";
const LoginForm = lazy(() => import("./components/LoginForm").then(m => ({ default: m.LoginForm })));
import {
  compatibleNewChatEffort,
  newChatCatalogRequest,
  reconcileNewChatSelection,
  resolveNewChatLocalDefaults,
} from "./new-chat-selection";
const NewChatView = lazy(() => import("./components/NewChatView").then(m => ({ default: m.NewChatView })));
const AsyncQuestionHost = lazy(() => import("./components/AsyncQuestionDialog"));
const QuestionSheet = lazy(() => import("./components/QuestionSheet").then(
  m => ({ default: m.QuestionSheet })));
const WorkDashboardSheet = lazy(() => import("./components/WorkDashboardSheet").then(m => ({ default: m.WorkDashboardSheet })));
import type { HookDraft, SkillDraft } from "./components/CapabilitiesSheet";
import { TerminalControl, TerminalControlPlaceholder } from "./components/TerminalControl";
import type { PairingState, RemoteDevice } from "./components/DeviceSheet";
const DeviceSheet = lazy(() => import("./components/DeviceSheet").then(m => ({ default: m.DeviceSheet })));
import { deviceProtocolBlocked, deviceVersionNotice } from "./device-version";
import { EngineSelector } from "./components/EngineSelector";
import {
  geminiProfileIdForSession,
  claudeProfileIdForSession,
  codexProfileIdForSession,
} from "./codex-profile-presentation";
import type { GoalApi } from "./goal-api";
import { parseGoalCommand } from "./goal-command";
import {
  BTW_PANEL_SCOPES_KEY, btwPanelScopeKey, readBtwPanelScopes,
  rekeyBtwPanelScope, setBtwPanelScope,
} from "./btw-panel-state";
import {
  dismissGoalUi,
  goalStableIdentity,
  goalUiScopeForEvent,
  goalUiScopeKey,
  readGoalUiPreferences,
  reconcileGoalUiPreference,
  shouldRecoverGoalUi,
  rekeyGoalUiPreference,
  rememberGoalUi,
  resetGoalDismissMigrationTracking,
  writeGoalUiPreferences,
  type GoalUiPreferences,
} from "./scoped-goal-ui";
import { shouldOpenCodexStatus } from "./status-capabilities";
import { matchModelId, permsFor, type Catalog } from "./data";
import type { AutoCompactSelection } from "./auto-compact";
import {
  normalizeSessionList,
  scopedFocusForSessionList,
  shouldAcceptSessionList,
  shortSessionId,
  updateScopedSessionLifecycle,
} from "./session-list";
import { clearLegacyAuthMarkers, probeSessionIdentity } from "./session-auth";
import {
  nextActiveDetailRequest,
  nextAutoLoadDetailTurn,
} from "./history-detail-projection";
import {
  canEnqueueQuery,
  collectUnconfirmedQueries,
} from "./runtime-drain";
import { browserResourceMode, subscribeResourceMode, WEB_RESOURCE_PROFILES } from "./resource-profiles";
import type { ResourceProfile } from "./protocol";
import {
  FORK_FOCUS_REFRESH_MS,
  forkFocusLeaseSession,
  isSessionDeleteBlockedByState,
  isTerminalSessionMigrationError,
  isTerminalWorktreeForkError,
  matchesSessionForkRequest,
  matchesSessionMigrationRequest,
  matchesWorktreeForkRequest,
  reconcileOpenMigrationSession,
  type PendingSessionFork,
  type ForkFocusLease,
  type PendingSessionMigration,
  type PendingWorktreeFork,
  withoutForkFocusPlaceholder,
} from "./session-worktree";
import { matchesBtwRequest,
  normalizeEngine, isCodeOnlyEngine, type Snapshot, type QueryImg,
  type QueryFile, type SessionInfo, type PermissionMode,
  type CodexWebSearchMode, type PermissionProfileInfo,
  type CodexServiceTier, type CollaborationModeName,
  type Engine, type Space,
  type SessionControl, type History, type TurnNavigation, type TurnNavigationPage,
  sessionControlLocksInput } from "./protocol";
import type { AntigravityAuthMethod, EngineCapabilities, EngineCapabilityItem, EngineCapabilityKind, WorkArtifactInfo, WorkDashboard } from "./protocol";
import { isAbsolutePreviewPath, isDevicePreviewArtifact, isMarkdownPath } from "./preview-path";
import { viewerRequest } from "./viewer-request";
import { parseGitDiff } from "./diff";
import {
  bumpSessionActivity,
  mergeSessionActivityState,
  selectSurfaceSession,
  sessionCommandTarget,
  setSessionPinned,
} from "./session-order";
import {
  disableRemotePush,
  enableRemotePush,
  PushBindingCoordinator,
  type PushBindingSnapshot,
} from "./push";
import {
  protectedHistoryTurnIds,
  type TextSelectionGuard,
} from "./history-selection-guard";
import {
  readNotificationMode,
  writeNotificationMode,
  type NotificationMode,
} from "./notification-mode";
import {
  captureNotificationFragment,
  consumeNotificationTarget,
  encodeNotificationRoute,
  NOTIFICATION_TARGET_KEY,
  parseNotificationRoute,
  storeNotificationTarget,
  type NotificationRoute,
} from "./notification-route";
import {
  NotificationClickGate,
  resolveNotificationNavigation,
  type NotificationOrigin,
} from "./notification-navigation";
import {
  turnNotificationPresentation,
  turnNotificationTag,
} from "./turn-notification";
import {
  HistoryRequestCoordinator,
  HistoryDetailRequestCoordinator,
  HISTORY_REQUEST_TIMEOUT_MS,
  resolveHistoryCwdHint,
  type CancelledHistoryBrowseRequest,
  type HistoryBrowseRequestContext,
  type HistoryDetailRequestContext,
  type HistoryRequestOptions,
  type HistoryRequestKey,
} from "./history-requests";
import type { HistoryPagePrefetch } from "./history-prefetch";
import { pendingCodexToolReplay } from "./history-merge";
import { RecoverableReadCoordinator } from "./recoverable-read";
import { InlineImageAssetCache } from "./inline-image-assets";
import { HistoryImageAssetCache } from "./history-image-assets";
import {
  displayHistoryProjection,
  historyConfirmsRecovery,
  historyConfirmsRuntimeRecovery,
  historyNeedsConfirmationRequest,
  isHistoryRecoveryPending,
  isRuntimeHistoryRecoveryPending,
} from "./history-recovery";
import {
  acceptsCachedNewerPage,
  appendNewerPage,
  cachedLatestRequiresLiveRuntime,
  canonicalTurnId,
  createHistoryBrowse,
  openHistoryBrowsePage,
  prependOlderPage,
  type HistoryBrowsePage,
  type CreateHistoryBrowseInput,
} from "./history-browse";
import {
  HistoryPageCache,
  historyPageCacheScopeKey,
  type HistoryPageCacheScope,
  type HistoryPageCacheSessionScope,
} from "./history-page-cache";
import {
  HISTORY_INITIAL_PAGE,
  HISTORY_LATEST_PAGE_KEY,
  HISTORY_MORE_PAGE,
  HISTORY_PROVISIONAL_WATCHDOG_MS,
  conversationTurns,
  historyPageKey,
  summaryHistoryTurns,
} from "./history-summary";
import { ComposerDraftStore, composerDraftKey } from "./composer-drafts";
import { clearChatMediaResumes } from "./media-upload";
import { useClaudeRewind } from "./use-claude-rewind";
import { rewindChoices } from "./claude-rewind";
const RollbackSheet = lazy(() => import("./components/RollbackSheet").then(m => ({ default: m.RollbackSheet })));
import {
  acknowledgeCompletion,
  acknowledgeMatchingCompletion,
  BtwCompletionTracker,
  catalogCompletionProjection,
  completionAcknowledgementId,
  completionBadgeKind,
  completionNeedsHistoryRepair,
  discardBtwCompletionReceipts,
  idleTurnNeedsHistoryRepair,
  markCompletionUnread,
  nextTerminalHistoryRepairAttempt,
  newestCompletionProjection,
  rekeyCompletionReceipts,
  settleTerminalHistoryRepairAttempt,
  type CompletionBadgeKind,
  type CompletionReceipts,
  type TerminalHistoryRepairAttempt,
} from "./completion-badges";
import {
  cacheSkillCatalog,
  SkillCatalogRequestCoordinator,
  skillCatalogFresh,
  skillCatalogKey,
  skillCatalogRefreshSucceeded,
  type SkillCatalogCacheEntry,
  type SkillCatalogRequest,
} from "./skill-catalog-cache";
import {
  canShowPlanInline,
  claudePlanProgress,
  completedGoalHasNewerUserTurn,
  latestPlanProgress,
  planFollowsCompletedGoal,
  SessionPlanProgressCache,
} from "./plan-progress";
import {
  ENGINE_SPACES_KEY,
  LEGACY_SPACE_KEY,
  readDeviceSurface,
  readEngineSpaces,
  rememberEngineSpace,
  writeDeviceSurface,
  type DeviceSurfacePreference,
} from "./surface-preferences";
import {
  activeTurnCandidateIds,
  displayActiveTurnOwnerId,
} from "./process-blocks";
import { AgentSettingsProvider, WithoutAgentSettings } from "./components/AgentSettings";
import type { AgentDetail, AgentSettings, FilesListed, ProcessEvent, SessionArtifacts, SessionArtifactInfo } from "./protocol";
import type { AgentDetailSelection } from "./components/AgentDetailController";
import type { RightPanelView } from "./components/PanelTabs";
import { useTheme } from "./use-theme";
import { useBoldText } from "./use-bold-text";

const HeaderMenu = lazy(() => import("./components/HeaderMenu").then(
  ({ HeaderMenu: Menu }) => ({ default: Menu }),
));
const PinnedTurnsPanel = lazy(() => import("./components/PinnedTurnsPanel").then(
  ({ PinnedTurnsPanel: Panel }) => ({ default: Panel }),
));

const ENGINE_KEY = "cc_remote_engine";  // which backend the NEXT new session uses
const MACHINE_KEY = "cc_remote_machine";
const DshQuestions = lazy(() => import("./components/DshQuestions"));
const DshGoalPanel = lazy(() => import("./components/DshGoalPanel"));
const GoalPanel = lazy(() => import("./components/GoalPanel").then(
  ({ GoalPanel: Panel }) => ({ default: Panel }),
));
const loadBtwPanel = () => import("./components/BtwPanel");
const BtwPanel = lazy(() => loadBtwPanel().then(
  ({ BtwPanel: Panel }) => ({ default: Panel }),
));
const ArtifactPanel = lazy(() => import("./components/ArtifactPanel").then(
  ({ ArtifactPanel: Panel }) => ({ default: Panel }),
));
const SessionArtifactsPanel = lazy(() => import("./components/SessionArtifactsPanel"));
const SessionFilesPanel = lazy(() => import("./components/SessionFilesPanel"));
const DirPicker = lazy(() => import("./components/DirPicker").then(
  ({ DirPicker }) => ({ default: DirPicker }),
));
const QueuedQueryDialog = lazy(() => import("./components/QueuedQueryDialog").then(
  ({ QueuedQueryDialog: Dialog }) => ({ default: Dialog }),
));
const RetainedViewerPanels = lazy(() => import("./components/RetainedViewerPanels").then(
  ({ RetainedViewerPanels: Panels }) => ({ default: Panels }),
));
const StatusSheet = lazy(() => import("./components/StatusSheet").then(
  ({ StatusSheet: Sheet }) => ({ default: Sheet }),
));
const ForkWorktreeSheet = lazy(() => import("./components/ForkWorktreeSheet").then(
  ({ ForkWorktreeSheet: Sheet }) => ({ default: Sheet }),
));
const UsageActivitySheet = lazy(() => import("./components/UsageActivitySheet").then(
  ({ UsageActivitySheet: Sheet }) => ({ default: Sheet }),
));
const WorkArtifactsSheet = lazy(() => import("./components/WorkArtifactsSheet").then(
  ({ WorkArtifactsSheet: Sheet }) => ({ default: Sheet }),
));
const CapabilitiesSheet = lazy(() => import("./components/CapabilitiesSheet").then(
  ({ CapabilitiesSheet: Sheet }) => ({ default: Sheet }),
));
const CenteredSheet = lazy(() => import("./components/CenteredSheet").then(
  ({ CenteredSheet: Sheet }) => ({ default: Sheet }),
));
const AgentDetailController = lazy(() => import("./components/AgentDetailController").then(
  ({ AgentDetailController: Controller }) => ({ default: Controller }),
));
const DshPanel = lazy(() => import("./components/DshPanel"));
const SessionDeleteSheet = lazy(() => import("./components/SessionDeleteSheet"));
const SearchLocation = lazy(() => import("./components/SearchLocation"));
const SessionsSidebar = lazy(() => import("./components/SessionsSidebar").then(
  ({ SessionsSidebar: Sidebar }) => ({ default: Sidebar }),
));

interface QueuedQueryEditorState extends QueuedQueryEditor {
  detailRequestId: string | null;
  updateRequestId: string | null;
  pendingPrompt: string | null;
}

const MAX_TERMINAL_HISTORY_REPAIR_ATTEMPTS = 2;

// The sidebar pushes the page on mobile (<980px, matches index.css) but is a
// persistent column on desktop. So auto-close it after picking a session
// ONLY on mobile; on desktop keep it open.
const isMobile = () => window.matchMedia("(max-width: 979px)").matches;

/** Present one account's catalog under the historical engine key used by
 * model pickers. The underlying cache remains profile-keyed, so a missing
 * secondary-account response never falls back to another account's models. */
function catalogForEngineProfile(
  catalog: Catalog,
  engine: Engine,
  profileId?: string | null,
  cwd?: string | null,
  sessionId?: string | null,
): Catalog {
  const scoped = catalog[modelCatalogScopeKey(engine, profileId, cwd, sessionId)];
  return {
    ...catalog,
    [engine]: scoped ?? [],
  };
}

function retainedCodexComposerState(runtime: SessionRuntime | undefined) {
  return runtime && !runtime.replaying && !runtime.mirroredRunning
    ? runtime.confirmedState : null;
}

function codexComposerState(runtime: SessionRuntime | undefined) {
  return runtime?.awaitingFocusState ? null : retainedCodexComposerState(runtime);
}

export default function App() {
  const initialEngineRef = useRef(normalizeEngine(localStorage.getItem(ENGINE_KEY)));
  const initialSpacesRef = useRef(readEngineSpaces(localStorage, initialEngineRef.current));
  const [engine, setEngine] = useState<Engine>(initialEngineRef.current);
  const appearance = useTheme(engine);
  const { mode: theme, selectTheme } = appearance;
  const { boldText, setBoldText } = useBoldText();
  const [space, setSpace] = useState<Space>(initialSpacesRef.current[initialEngineRef.current]);
  const spacesByEngineRef = useRef<Record<Engine, Space>>(initialSpacesRef.current);
  const [authed, setAuthed] = useState(false);
  const [pinAccount, setPinAccount] = useState<string | null>();
  const [authCheck, recheckAuth] = useReducer((value: number) => value + 1, 0);
  const [voiceConfig, setVoiceConfig] = useState<{ transcription: boolean; speech: boolean } | null>(null);
  useEffect(() => {
    setVoiceConfig(null);
    if (!authed) return;
    const controller = new AbortController();
    void fetch("/api/voice-config", { cache: "no-store", signal: controller.signal })
      .then((response) => response.ok ? response.json() : null)
      .then((config) => {
        if (!controller.signal.aborted && config) {
          setVoiceConfig({ transcription: config.transcription === true, speech: config.speech === true });
        }
      }).catch(() => {});
    return () => controller.abort();
  }, [authed]);
  const changingNotificationModeRef = useRef(false);
  const [notificationBindingRevision, recheckNotificationBinding] = useReducer((value: number) => value + 1, 0);
  const [harmonyPush, setHarmonyPush] = useState(harmonyPushSnapshot);
  useEffect(() => subscribeHarmonyPush(() => setHarmonyPush(harmonyPushSnapshot())), []);
  const [authReady, setAuthReady] = useState(false);
  const sidebar = useSidebarController();
  const setSidebarOpen = sidebar.setOpen;
  const [dirPickerOpen, setDirPickerOpen] = useState(false);
  const [dshPresetSelection, setDshPresetSelection] = useState<{ scope: string; value: string } | null>(null);
  const [createError, setCreateError] = useState<string | null>(null);
  const [newChatAutoFocus, setNewChatAutoFocus] = useState(true);
  // A cold Work/Code or engine switch has no trustworthy row to paint until
  // its scoped SessionList arrives. Keep that gap non-interactive: rendering a
  // default `~` composer here can create a real session in the wrong cwd before
  // the wrapper has had a chance to restore the remembered conversation.
  const [restoringSurfaceScope, setRestoringSurfaceScope] =
    useState<string | null>(null);
  const [editPrompt, setEditPrompt] = useState<string | null>(null);
  const [queuedQueryEditor, setQueuedQueryEditor] =
    useState<QueuedQueryEditorState | null>(null);
  // File panels share one slot; centered BTW is an independent overlay above it.
  const [expandedPanelScopes, setExpandedPanelScopes] = useState<string[]>([]);
  const [centeredBtwScopes, setCenteredBtwScopes] = useState<string[]>([]);
  // A user action owns one focus request; restored panels and streaming updates
  // must not move the caret away from whatever the user is editing.
  const [btwFocusScope, setBtwFocusScope] = useState<string | null>(null);
  const consumeBtwFocus = useCallback(() => setBtwFocusScope(null), []);
  const [btwPanelScopes, setBtwPanelScopes] = useState(
    () => readBtwPanelScopes(sessionStorage));
  const [rightView, setRightView] = useState<RightPanelView>(
    btwPanelScopes.length ? "btw" : "diff");
  const [pinnedPanel, setPinnedPanel] = useState<string | null>(null);
  const [pinJump, setPinJump] = useState<{
    pin: PinnedTurn; navigating?: boolean; fromLatest?: boolean; before?: string; revealing?: boolean;
  } | null>(null);
  const [searchJump, setSearchJump] = useState<(SearchTarget & {
    scope: string; sid: string; before?: string; located?: string; resolving?: boolean; indexedId?: string; failed?: boolean;
  }) | null>(null);
  const [pinNotice, setPinNotice] = useState("");
  const pinnedChatRef = useRef<ChatViewHandle>(null);
  const [agentPanel, setAgentPanel] = useState<AgentDetailSelection | null>(null);
  const [fileBrowser, setFileBrowser] = useState<{
    sid: string; machineId: string; engine: string; space: string;
    path: string; preview: boolean; id: string;
  } | null>(null);
  const [sessionArtifacts, setSessionArtifacts] = useState<{
    parentSid: string; sid: string; machineId: string; engine: Engine; space: Space;
    selected: SessionArtifactInfo | null; previewDeviceId: string; id: string;
    devicePaths: Record<string, string>;
  } | null>(null);
  const panelViewsBySurfaceRef = useRef(new Map<string, {
    rightView: RightPanelView;
    fileBrowser: typeof fileBrowser;
    sessionArtifacts: typeof sessionArtifacts;
  }>());
  const artifactsListenerRef = useRef(new Set<(message: SessionArtifacts | FilePreview) => boolean>());
  const listenArtifacts = useCallback((listener: (message: SessionArtifacts | FilePreview) => boolean) => {
    artifactsListenerRef.current.add(listener);
    return () => { artifactsListenerRef.current.delete(listener); };
  }, []);
  const filesListenerRef = useRef(new Set<(message: FilesListed) => void>());
  const [directoryScope, setDirectoryScope] = useState<(DirectoryActionScope & { machineId: string }) | null>(null);
  const [deleteSession, setDeleteSession] = useState<{
    id: string; title: string; cwd: string; scope: string; engine: Engine; space: Space;
  } | null>(null);
  const pendingSessionDeletes = useRef(new Map<string, { sid: string; scope: string }>());
  const directoryListenerRef = useRef<((message: ServerEvent) => boolean) | null>(null);
  const listenDirectory = useCallback((listener: ((message: ServerEvent) => boolean) | null) => {
    directoryListenerRef.current = listener;
  }, []);
  const listenFiles = useCallback((listener: (message: FilesListed) => void) => {
    filesListenerRef.current.add(listener);
    return () => { filesListenerRef.current.delete(listener); };
  }, []);
  const [viewerSelections, setViewerSelections] = useState(() => readViewerSelections(sessionStorage));
  const [viewerUrl, setViewerUrl] = useState<{ key: string; href: string; openId: string } | null>(null);
  useEffect(() => writeViewerSelections(sessionStorage, viewerSelections), [viewerSelections]);
  const agentSettingsListenerRef = useRef<((message: AgentSettings) => void) | null>(null);
  const agentDetailListenerRef = useRef(new Set<(message: AgentDetail) => void>());
  const setAgentDetailListener = useCallback(
    (listener: (message: AgentDetail) => void) => {
      agentDetailListenerRef.current.add(listener);
      return () => { agentDetailListenerRef.current.delete(listener); };
    }, []);
  // true from the moment /btw is clicked until the fork's btw_opened arrives — so
  // the panel appears instantly (spinner) instead of waiting ~1s for the fork.
  // A failed DSH fork leaves its message with that parent until dismissed or retried.
  const [btwOpeningByParentSid, setBtwOpeningByParentSid] = useState<Record<string, true | string>>({});
  // Goal remains opt-in, but its reveal preference is scoped across machines,
  // Work/Code and engines so a refresh can restore the correct session only.
  const [goalUiByScope, setGoalUiByScope] = useState<Record<string, {
    revealed: boolean;
    open: boolean;
    loading: boolean;
  }>>({});
  const [statusOpenSid, setStatusOpenSid] = useState<string | null>(null);
  const [usageActivityOpen, setUsageActivityOpen] = useState(false);
  const [forkWorktreeSession, setForkWorktreeSession] = useState<SessionInfo | null>(null);
  const [forkWorktreeCreating, setForkWorktreeCreating] = useState(false);
  const [forkWorktreeError, setForkWorktreeError] = useState<string | null>(null);
  const [migrateSession, setMigrateSession] = useState<SessionInfo | null>(null);
  const [migrateCreating, setMigrateCreating] = useState(false);
  const [migrateError, setMigrateError] = useState<string | null>(null);
  const [forkingPointId, setForkingPointId] = useState<string | null>(null);
  const [workManagerOpen, setWorkManagerOpen] = useState(false);
  const [workArtifactsOpen, setWorkArtifactsOpen] = useState(false);
  const [capabilitiesOpen, setCapabilitiesOpen] = useState(false);
  const [geminiLogin, setGeminiLogin] = useState<{
    device: string; request: string | null; starting: boolean;
    methods: AntigravityAuthMethod[]; signedIn?: boolean; error?: string | null;
  } | null>(null);
  const [capabilitiesKind, setCapabilitiesKind] = useState<EngineCapabilityKind | "all">("all");
  const [capabilitiesLoading, setCapabilitiesLoading] = useState(false);
  // Load on first open, then keep the active pairing code across reopenings.
  const [deviceSheetOpen, setDeviceSheetOpen] = useState<boolean>();
  const [capabilitiesByScope, setCapabilitiesByScope] =
    useState<Record<string, EngineCapabilities>>({});
  const [skillCatalogs, setSkillCatalogs] =
    useState<Record<string, SkillCatalogCacheEntry>>({});
  const [skillCatalogErrors, setSkillCatalogErrors] = useState<Record<string, boolean>>({});
  const [notificationMode, setNotificationMode] = useState<NotificationMode>(
    () => readNotificationMode(localStorage));
  const questionNotificationsRef = useRef(new QuestionNotificationGate());
  const [pushBinding, setPushBinding] = useState<PushBindingSnapshot>({
    state: "off", target: null, bound: null,
  });
  const [machineId, setMachineId] = useState(
    () => localStorage.getItem(MACHINE_KEY) || "default");
  const queryRecovery = useMemo(() => new QueryRecovery(JSON.stringify([pinAccount, machineId])),
    [pinAccount, machineId]);
  const savedQueries = useSyncExternalStore(queryRecovery.subscribe, queryRecovery.snapshot);
  useEffect(() => { setDirectoryScope(null); setDeleteSession(null); }, [machineId, engine, space]);
  const artifactReadingMemory = useMemo(() => ({
    machineId, entries: new Map<string, ArtifactReadingState>(),
  }), [machineId]);
  const [remoteDevices, setRemoteDevices] = useState<RemoteDevice[]>([]);
  const hasSelectedDevice = remoteDevices.some(device => device.machine_id === machineId);
  const notificationMachineIdsKey = JSON.stringify(
    [...new Set(remoteDevices.map(device => device.machine_id))].sort(),
  );
  const notificationScopeRef = useRef({ authed, machineIdsKey: notificationMachineIdsKey });
  notificationScopeRef.current = { authed, machineIdsKey: notificationMachineIdsKey };
  const [devicesLoadState, setDevicesLoadState] = useState<
    "idle" | "loading" | "ready" | "error"
  >("idle");
  const [pendingNotificationTarget, setPendingNotificationTarget] = useState<
    NotificationRoute | null
  >(() => {
    let captured: NotificationRoute | null = null;
    try {
      captured = captureNotificationFragment(
        window.location, sessionStorage, window.history);
    } catch {
      // Keep trying the in-memory capture below.
    }
    try {
      return consumeNotificationTarget(sessionStorage) ?? captured;
    } catch {
      return captured;
    }
  });
  const pinNavigationTarget = !pendingNotificationTarget && pinJump?.navigating ? pinJump.pin.source : null;
  const sessionNavigationTarget = pendingNotificationTarget ?? pinNavigationTarget;
  const sessionNavigationTargetRef = useRef(sessionNavigationTarget);
  sessionNavigationTargetRef.current = sessionNavigationTarget;
  const pendingNotificationTargetRef = useRef(pendingNotificationTarget);
  pendingNotificationTargetRef.current = pendingNotificationTarget;
  const [notificationListRevision, bumpNotificationListRevision] = useReducer(
    (value: number) => value + 1, 0);
  const refreshDevicesRef = useRef<(() => Promise<RemoteDevice[] | null>) | null>(null);
  const notificationClicksRef = useRef(new NotificationClickGate());
  const [notificationDevices, setNotificationDevices] = useState<{
    target: NotificationRoute;
    ids: string[];
    status: "ready" | "error";
  } | null>(null);
  const [devicePairing, setDevicePairing] = useState<PairingState>({
    enabled: false, expires_at: null,
  });
  const [workProjectId, setWorkProjectId] = useState<string | null>(null);
  const [workDashboards, setWorkDashboards] = useState<Partial<Record<Engine, WorkDashboard>>>({});
  const [workDashboardMachineId, setWorkDashboardMachineId] =
    useState(machineId);
  const [workArtifactsBySid, setWorkArtifactsBySid] = useState<Record<string, WorkArtifactInfo[]>>({});
  const [completionReceipts, setCompletionReceipts] = useState<CompletionReceipts>({});
  const completionReceiptsRef = useRef(completionReceipts);
  const btwCompletionsRef = useRef(new BtwCompletionTracker());
  completionReceiptsRef.current = completionReceipts;
  const [newChatPermissionCatalog, setNewChatPermissionCatalog] = useState<{
    machineId: string;
    cwd: string;
    codexProfileId: string | null;
    profiles: PermissionProfileInfo[];
  } | null>(null);
  const browserMode = useSyncExternalStore(subscribeResourceMode, browserResourceMode);
  const budget = WEB_RESOURCE_PROFILES[browserMode];
  const [state, dispatch] = useReducer(
    (s: AppState, action: Action) => reduce(s, action, budget.previews), initialState);
  const deviceFileRead = useRef<{ id: string; controller: AbortController } | null>(null);
  const fileRequestId = state.artifact?.requestId;
  useEffect(() => () => {
    if (deviceFileRead.current?.id === fileRequestId) {
      deviceFileRead.current?.controller.abort();
      deviceFileRead.current = null;
    }
  }, [fileRequestId]);
  const resourceListener = useRef<((event: ResourceProfile) => boolean) | null>(null);
  const [searchMode, setSearchMode] = useState<ResourceProfile["mode"] | "loading">();
  const searchModeRequest = useRef<{ id: string; timer: number } | null>(null);
  const inlineImageAssetsRef = useRef(new InlineImageAssetCache(budget.inlineImages));
  const [, bumpInlineImageRevision] = useReducer((value: number) => value + 1, 0);
  const historyImageAssetsRef = useRef(new HistoryImageAssetCache(budget.historyImages));
  const composerDraftsRef = useRef(new ComposerDraftStore());
  const btwDraftsRef = useRef(new ComposerDraftStore());
  const questionDraftsRef = useRef(new Map<string, QuestionDraft>());
  const [asyncQuestions] = useState(() => new AsyncQuestionStore());
  const artifactDirtyRef = useRef(false);
  const [, bumpHistoryImageRevision] = useReducer((value: number) => value + 1, 0);
  const pushCoordinatorRef = useRef<PushBindingCoordinator | null>(null);
  const harmonyBindingRevisionRef = useRef<number | null>(null);
  if (pushCoordinatorRef.current === null) {
    pushCoordinatorRef.current = new PushBindingCoordinator(async (target) => (
      target
        ? enableRemotePush(target.machineIds, target.mode)
        : disableRemotePush()
    ));
  }
  const stateRef = useRef(state);
  stateRef.current = state;
  const wsRef = useRef<RelayWs | null>(null);
  const readSearch = useCallback<SearchRead>((...args) => wsRef.current?.searchSessions(...args), []);
  const { view: geminiQuota, request: requestGeminiQuota, reset: resetGeminiQuota,
    accept: acceptGeminiQuota } = useAntigravityQuota(machineId, wsRef);
  const webUpdate = useWebUpdate(authed, state.connState, () => {
    if (artifactDirtyRef.current) return "Markdown 有未保存的修改，请先保存或放弃修改，再更新页面。";
    if (asyncQuestions.hasDrafts || composerDraftsRef.current.hasDrafts || btwDraftsRef.current.hasDrafts
        || [...questionDraftsRef.current.values()].some(draft =>
          draft.text || draft.selected.length || draft.pages?.some(page => page.text || page.selected.length))) {
      return "还有未发送的内容或正在导入的附件，请先发送或自行保存并清空，再更新页面。";
    }
    if (wsRef.current?.hasPendingUpdateCommands) return "有操作正在等待确认，请稍后再更新。";
    if (document.querySelector('dialog[open], [role="dialog"][aria-modal="true"]:not(.header-feedback-popover):not(.app-update-sheet)')) {
      return "请先完成或关闭当前对话框，再更新页面。";
    }
    return null;
  });
  const [appUpdateOpen, setAppUpdateOpen] = useState(false);
  const appUpdates = useAppUpdates(authed, machineId, appUpdateOpen);
  const serverUpdates = useAppUpdates(authed, "", appUpdateOpen, "server");
  const appUpdatesRef = useRef(appUpdates); appUpdatesRef.current = appUpdates;
  const serverUpdateFeedback = appUpdateFeedback(serverUpdates.data, undefined, "服务器");
  const serverUpdateActive = !!serverUpdates.data?.job && !UPDATE_TERMINAL.has(serverUpdates.data.job.phase);
  const maintenanceFeedback = appUpdates.maintenance && !appUpdates.data?.maintenance ? {
    id: "maintenance:recovering", label: "正在更新", tone: "info" as const,
    message: "设备正在更新，完成后会自动恢复会话。",
  } : serverUpdateActive ? serverUpdateFeedback : appUpdateFeedback(appUpdates.data) ?? serverUpdateFeedback;
  // Release the socket guard before device settings re-read their state
  // in a child effect, including when maintenance ended without reconnecting.
  useLayoutEffect(() => {
    wsRef.current?.setMaintenance(appUpdates.maintenance);
  }, [appUpdates.maintenance, machineId, state.connState]);
  const finishedUpdate = !appUpdates.maintenance && appUpdates.data?.job?.phase === "succeeded" ? appUpdates.data.job.id : null;
  const finishedServerUpdate = serverUpdates.data?.job?.phase === "succeeded" ? serverUpdates.data.job.id : null;
  const checkWebUpdate = webUpdate.check;
  const checkDeviceUpdate = appUpdates.check;
  useEffect(() => { setAppUpdateOpen(false); }, [machineId, authed]);
  useEffect(() => { if (finishedUpdate) checkWebUpdate(); }, [finishedUpdate, checkWebUpdate]);
  useEffect(() => { if (finishedServerUpdate) { checkWebUpdate(); void checkDeviceUpdate(); } }, [finishedServerUpdate, checkWebUpdate, checkDeviceUpdate]);
  const goalApiRef = useRef<GoalApi | null>(null);
  const getGoalApi = useCallback(async () => {
    const transport = wsRef.current;
    const { GoalApi } = await import("./goal-api");
    if (!transport || transport !== wsRef.current) throw new Error("连接已切换，请重试。");
    return goalApiRef.current ??= new GoalApi(() => wsRef.current);
  }, []);
  const [dshApi] = useState(() => lazyDshApi(() => wsRef.current));
  const sidebarSelect = useRef<((session: SessionInfo, target?: SearchTarget) => boolean) | null>(null);
  const [dshPanel, setDshPanel] = useState<{
    sid: string; scope: string; selection: DshPanelSelection;
    search?: { parent: string | null; term: string };
  } | null>(null);
  const [permissionProfileRequests, setPermissionProfileRequests] =
    useState<Record<string, string>>({});
  const archivedBrowseRef = useRef<string | null>(null);
  // Reducer state becomes visible after React commits. Keep the command id in a
  // synchronous ref as well so a close/reopen double click (or two idle frames
  // in one WebSocket batch) cannot enqueue duplicate native Context RPCs.
  const contextRequestLaunchesRef = useRef<Map<string, string>>(new Map());
  const pendingClaudeTurnReadsRef = useRef(new Set<string>());
  // An idle State can be published a few milliseconds before the managed
  // Claude runner drops its final task/write claims.  Bound the compensating
  // retries for that narrow finalizer race; a genuinely active turn still
  // waits for its next authoritative idle frame.
  const contextDeferredRetryAttemptsRef = useRef<Map<string, number>>(new Map());
  const wsLifecycleEpochRef = useRef(0);
  const goalUiPreferencesRef = useRef<GoalUiPreferences>(
    readGoalUiPreferences(localStorage));
  const goalRecoveryRequestsRef = useRef<Set<string>>(new Set());
  const goalDismissMigrationsRef = useRef<Set<string>>(new Set());
  const goalDismissMigrationByRequestRef = useRef<Map<string, string>>(
    new Map());
  const planProgressCacheRef = useRef(new SessionPlanProgressCache());
  const goalRequestScopeByIdRef = useRef<Map<
    string, { scopeKey: string; sid: string }
  >>(new Map());
  const persistGoalUiPreferences = useCallback((next: GoalUiPreferences) => {
    goalUiPreferencesRef.current = writeGoalUiPreferences(localStorage, next);
  }, []);
  const sendContextRequestTo = useCallback((
    sid: string,
    refresh: boolean,
    transport: RelayWs | null = wsRef.current,
  ): string | null => {
    const runtime = stateRef.current.runtimes[sid];
    if (runtime?.contextRequestId
        || contextRequestLaunchesRef.current.has(sid)) return null;
    const requestId = transport?.sendGetContextTo(sid, refresh) ?? null;
    if (!requestId) return null;
    contextRequestLaunchesRef.current.set(sid, requestId);
    dispatch({ type: "begin_context_request", sid, requestId, refresh });
    return requestId;
  }, []);
  const skillCatalogsRef =
    useRef<Record<string, SkillCatalogCacheEntry>>({});
  const skillCatalogRequestsRef =
    useRef<SkillCatalogRequestCoordinator | null>(null);
  if (skillCatalogRequestsRef.current === null) {
    skillCatalogRequestsRef.current = new SkillCatalogRequestCoordinator(
      (request) => wsRef.current?.sendGetEngineCapabilities(
        request.engine,
        request.space,
        request.cwd,
        request.skillsOnly,
        request.codexProfileId,
        request.claudeProfileId,
        request.sid, request.dshPreset, request.antigravityProfileId,
      ) ?? null,
    );
  }
  const focusedSkillScopeRef = useRef<{
    key: string;
    engine: Engine;
    space: Space;
    cwd: string;
    skillsOnly: boolean;
    sid?: string | null;
    claudeProfileId?: string | null;
    codexProfileId?: string | null;
  } | null>(null);
  const capabilitiesScopeRef = useRef<SkillCatalogRequest | null>(null);
  const historyRequestsRef = useRef(new HistoryRequestCoordinator());
  const turnNavigationReads = useRef(new Map<string, (history: History | null) => void>());
  const turnNavigationFrames = useRef(new Map<string, (frame: TurnNavigation | null) => void>());
  const clearTurnNavigationReads = useCallback(() => {
    for (const finish of turnNavigationReads.current.values()) finish(null);
    for (const finish of turnNavigationFrames.current.values()) finish(null);
  }, []);
  const historyPrefetchRef = useRef<HistoryPagePrefetch | null>(null);
  const historyPrefetchLoaderRef = useRef<Promise<HistoryPagePrefetch> | null>(null);
  useEffect(() => {
    historyPrefetchRef.current?.clear();
  }, [machineId, engine, space, state.focusedSid, budget.prefetch]);
  useLayoutEffect(() => {
    if (inlineImageAssetsRef.current.setLimit(budget.inlineImages)) bumpInlineImageRevision();
    if (historyImageAssetsRef.current.setLimit(budget.historyImages)) bumpHistoryImageRevision();
  }, [budget]);
  const turnFileRequestsRef = useRef(new TurnFilePageRequests());
  const terminalHistoryRepairRef = useRef<Map<
    string, TerminalHistoryRepairAttempt
  >>(new Map());
  const [terminalHistoryRepairEpoch, setTerminalHistoryRepairEpoch] =
    useState(0);
  const btwHydrationKeyRef = useRef("");
  const historyDetailRequestsRef = useRef(new HistoryDetailRequestCoordinator(
    (context) => {
      dispatch({ type: "history_detail_cancelled", context });
    },
  ));
  const historyDetailResetAttemptsRef = useRef(new Set<string>());
  // A revision rejection echoes the *old* revision. Only a new summary can
  // authorize another detail read. Drop these intents on view/transport change.
  const claudeDetailRefreshes = useRef(new Map<string, {
    revision: string; generation: string | null; retryRevision?: string;
  }>());
  const clearHistoryDetailRequests = useCallback(() => {
    claudeDetailRefreshes.current.clear();
    for (const context of historyDetailRequestsRef.current.clear()) {
      dispatch({ type: "history_detail_cancelled", context });
    }
  }, []);
  const settleCancelledHistoryBrowse = useCallback((
    cancelled: readonly CancelledHistoryBrowseRequest[],
  ) => {
    for (const request of cancelled) {
      const browse = request.browse;
      if (browse.turnNavigationRequest) turnNavigationReads.current.get(browse.turnNavigationRequest)?.(null);
      if (browse.cacheOnly) continue;
      dispatch({
        type: "history_browse_page_failed",
        sid: request.sid,
        scopeKey: browse.scopeKey,
        revision: request.revision,
        generation: request.generation,
        viewId: browse.viewId,
        windowEpoch: browse.windowEpoch,
        before: browse.pendingBefore,
      });
    }
  }, []);
  const historyPageCacheRef = useRef(new HistoryPageCache());
  const historyPageScopesRef =
    useRef(new Map<string, HistoryPageCacheScope>());
  const textSelectionGuardRef = useRef<TextSelectionGuard | null>(null);
  const updateTextSelectionGuard = useCallback(
    (guard: TextSelectionGuard | null) => {
      textSelectionGuardRef.current = guard;
    },
    [],
  );
  const pendingCreateRef = useRef<string | null>(null);
  const createRequestsRef = useRef<Map<string, {
    draftKey: string;
    draft: string;
    scopeKey: string;
    cwdSource: "default" | "inherited" | "explicit";
  }>>(new Map());
  const pendingBtwByParentRef = useRef(new Map<string, {
    requestId: string; space: Space; quote?: string; input?: SidechatDraft;
  }>());
  const pendingSessionForkRef = useRef<PendingSessionFork | null>(null);
  const forkFocusLeaseRef = useRef<ForkFocusLease | null>(null);
  const forkFocusLeaseTimerRef = useRef<number | null>(null);
  const pendingWorktreeForkRef = useRef<PendingWorktreeFork | null>(null);
  const pendingSessionMigrationRef =
    useRef<PendingSessionMigration | null>(null);
  const sessionListsBySurfaceRef = useRef<Record<string, SessionInfo[]>>({});
  const historySessionListsRef = useRef<Record<string, SessionInfo[]>>({});
  const deviceViewsRef = useRef(new DeviceViewCache());
  const deviceSurfacesRef = useRef(new Map<string, DeviceSurfacePreference>());
  const discoveredDevicesRef = useRef(false);
  const findMessageSession = (id: string) => resolveRelatedSession(id, focusedSid,
    [...state.sessions, ...Object.values(sessionListsBySurfaceRef.current).flat()]);
  // Cached lists are paint-only during a surface switch. A surface may choose
  // its remembered/latest focus only after a fresh wrapper list is accepted.
  const authoritativeSurfaceListsRef = useRef<Set<string>>(new Set());
  const sessionActivityPendingRef = useRef<Set<string>>(new Set());
  const deferredStatusRefreshRef = useRef<Set<string>>(new Set());
  const prefetchedSurfacesRef = useRef<Set<string>>(new Set());
  const lastFocusBySurfaceRef = useRef<Record<string, string>>({});
  const preferredSurfaceFocusRef = useRef<{
    key: string; sid: string; resumeRequired?: boolean;
  } | null>(null);
  useLayoutEffect(() => {
    deviceViewsRef.current.clear();
    deviceSurfacesRef.current.clear();
    lastFocusBySurfaceRef.current = {};
    discoveredDevicesRef.current = false;
  }, [authed, pinAccount]);
  const deviceSurfaceFor = useCallback((id: string) => (
    deviceSurfacesRef.current.get(id)
      ?? (pinAccount === undefined ? undefined : readDeviceSurface(localStorage, pinAccount, id))
  ), [pinAccount]);
  const openRememberedDevice = useCallback((id: string) => {
    const surface = deviceSurfaceFor(id);
    preferredSurfaceFocusRef.current = surface?.sid ? {
      key: sessionScopeKey(id, surface.engine, surface.space), sid: surface.sid,
    } : null;
    if (surface) {
      setEngine(surface.engine);
      setSpace(surface.space);
    }
    setMachineId(id);
  }, [deviceSurfaceFor]);
  const activeBtwByParentRef = useRef<Map<
    string, { requestId: string; sid: string }
  >>(new Map());
  // Correlate each pending creation with its original parent. Navigating away
  // never destroys the result: the owner-scoped open remains pinned there
  // until its explicit close button is used.
  const btwRequestParentsRef = useRef<Map<string, string>>(new Map());
  // A marker may arrive while its session is in the background and while an
  // IndexedDB read is already in flight. The set blocks new cache use; the
  // epoch rejects reads that started before the destructive mutation.
  // sid -> exact revision required by a rollback marker. null means a replay
  // gap hid the revision, so the next authoritative first page may satisfy it.
  const historyInvalidationsRef = useRef<Map<string, string | null>>(new Map());
  const historyInvalidationGenerationsRef =
    useRef<Map<string, string | null>>(new Map());
  const historyCacheEpochRef = useRef<Map<string, number>>(new Map());
  const previousMachineRef = useRef(machineId);
  const ownsDeviceState = previousMachineRef.current === machineId;
  const notificationListRequestRef = useRef<string | null>(null);
  const notificationOriginRef = useRef<NotificationOrigin | null>(null);
  const pendingNotificationErrorRef = useRef<string | null>(null);
  const setArtifactDirty = useCallback((dirty: boolean) => {
    artifactDirtyRef.current = dirty;
  }, []);
  const confirmArtifactDiscard = useCallback(() => {
    if (!artifactDirtyRef.current) return true;
    if (!window.confirm("Markdown 有未保存的修改，确定放弃吗？")) return false;
    artifactDirtyRef.current = false;
    dispatch({ type: "clear_artifact" });
    setFileBrowser(current => current ? { ...current, preview: false } : current);
    setSessionArtifacts(current => current ? { ...current, selected: null } : current);
    return true;
  }, []);
  const setBtwOpeningFor = useCallback((parentSid: string, opening: boolean | string) => {
    setBtwOpeningByParentSid((current) => {
      if (opening) {
        return current[parentSid] === opening ? current : { ...current, [parentSid]: opening };
      }
      if (!current[parentSid]) return current;
      const next = { ...current };
      delete next[parentSid];
      return next;
    });
  }, []);
  const clearForkFocusLease = useCallback((
    refresh = false,
    dropPlaceholder = true,
  ) => {
    const lease = forkFocusLeaseRef.current;
    if (forkFocusLeaseTimerRef.current !== null) {
      window.clearTimeout(forkFocusLeaseTimerRef.current);
      forkFocusLeaseTimerRef.current = null;
    }
    if (!lease) return;
    forkFocusLeaseRef.current = null;
    if (!dropPlaceholder) return;
    const surfaceKey = `${lease.space}:${lease.engine}`;
    const current = sessionListsBySurfaceRef.current[surfaceKey] ?? [];
    const sessions = withoutForkFocusPlaceholder(current, lease);
    sessionListsBySurfaceRef.current[surfaceKey] = sessions;
    historySessionListsRef.current[surfaceKey] = sessions;
    dispatch({
      type: "drop_fork_placeholder",
      sid: lease.childSessionId,
      parentSid: lease.parentSessionId,
    });
    if (refresh) wsRef.current?.sendListSessions(lease.engine, lease.space);
  }, []);
  const startForkFocusLease = useCallback((lease: ForkFocusLease) => {
    // Replacing one successful fork with another is explicit navigation. The
    // old synthetic row no longer has a lease and must not linger undeletable.
    clearForkFocusLease(false, true);
    forkFocusLeaseRef.current = lease;
    const refresh = () => {
      const current = forkFocusLeaseRef.current;
      if (current?.requestId !== lease.requestId
          || current.childSessionId !== lease.childSessionId) return;
      wsRef.current?.sendListSessions(current.engine, current.space);
      current.refreshAt = Date.now() + FORK_FOCUS_REFRESH_MS;
      forkFocusLeaseTimerRef.current = window.setTimeout(
        refresh, FORK_FOCUS_REFRESH_MS);
    };
    forkFocusLeaseTimerRef.current = window.setTimeout(
      refresh, Math.max(0, lease.refreshAt - Date.now()));
  }, [clearForkFocusLease]);
  useEffect(() => () => {
    if (forkFocusLeaseTimerRef.current !== null) {
      window.clearTimeout(forkFocusLeaseTimerRef.current);
    }
  }, []);
  // A cold agy fork can have a native database but no transcript. Wait for
  // switch_session to replay it before any read, including paint and retry.
  const forkHistoryAfterFocus = useRef<{ sid: string; generation?: string | null } | null>(null);
  const requestHistory = useCallback((
    sid: string,
    before: string | null | undefined,
    limit: number,
    generation?: string | null,
    revision?: string | null,
    browse?: HistoryBrowseRequestContext,
    options?: HistoryRequestOptions,
  ) => {
    const ws = wsRef.current;
    if (!ws || forkHistoryAfterFocus.current?.sid === sid) return false;
    const current = stateRef.current;
    const completion = newestCompletionProjection(
      current.runtimes[sid]?.completion,
      catalogCompletionProjection(current.sessions.find(
        (session) => session.session_id === sid)),
    );
    const requestOptions: HistoryRequestOptions = {
      ...options,
      causalKey: options?.causalKey === undefined
        ? completion?.id ?? null
        : options.causalKey,
    };
    return historyRequestsRef.current.request({
      sid, before, limit,
      generation: generation ?? ws.generationFor(sid),
      revision,
      browse,
    }, () => ws.sendGetHistory(
      sid,
      before,
      limit,
      resolveHistoryCwdHint(historySessionListsRef.current, sid),
    ), settleCancelledHistoryBrowse, requestOptions);
  }, [settleCancelledHistoryBrowse]);
  const resumeListedSession = useCallback((
    session: SessionInfo,
    targetEngine: Engine,
    targetSpace: Space,
    transport: RelayWs | null = wsRef.current,
  ) => {
    const archived = session.tag === "archived";
    archivedBrowseRef.current = archived ? session.session_id : null;
    forkHistoryAfterFocus.current = !archived && targetEngine === "antigravity" && session.forked_from_id
      ? { sid: session.session_id } : null;
    if (!forkHistoryAfterFocus.current) requestHistory(session.session_id, undefined, HISTORY_INITIAL_PAGE);
    if (archived) return;
    transport?.sendSwitchSession(session.session_id, targetEngine, targetSpace);
  }, [requestHistory]);
  const requestTurnNavigation = useCallback((
    source: TurnNavigationSource, before: string, limit?: number, archive?: boolean,
  ): Promise<{ index: TurnNavigationResult; history: History | null; archive?: Turn[] }> => {
    const { sid, revision } = source.cacheScope;
    const current = stateRef.current;
    const runtime = current.runtimes[sid];
    const failure = { index: { status: "error" } as const, history: null };
    if (current.focusedSid !== sid || current.connState !== "connected" || !current.wrapperOnline
        || !runtime || runtime.historyInvalidated || runtime.historyRevision !== revision
        || runtime.historyGeneration !== source.generation
        || isHistoryRecoveryPending(current.historyRecovery, sid)) return Promise.resolve(failure);
    return new Promise(resolve => {
      const id = uuid();
      const pages: TurnNavigationPage[] = [];
      const turns: Turn[] = [];
      const finish = (result: { index: TurnNavigationResult; history: History | null; archive?: Turn[] }) => {
        window.clearTimeout(timer);
        turnNavigationFrames.current.delete(id);
        resolve(result);
      };
      let timer = window.setTimeout(() => finish(failure),
        limit ? HISTORY_REQUEST_TIMEOUT_MS : 65_000);
      turnNavigationFrames.current.set(id, frame => {
        if (!frame || frame.session_id !== sid || frame.revision !== revision) {
          finish(failure);
          return;
        }
        if (frame.status === "unsupported") {
          finish({ index: { status: "unsupported" }, history: null });
          return;
        }
        if (source.generation && frame.generation !== source.generation) {
          finish(failure);
          return;
        }
        if (archive) {
          if (frame.status === "archive" && Array.isArray(frame.archive_turns)) {
            if (stateRef.current.focusedSid !== sid) {
              finish(failure);
              return;
            }
            turns.push(...conversationTurns(frame.archive_turns));
            if (frame.archive_wait && !wsRef.current?.sendGetTurnNavigation(
              sid, revision, before, id, undefined, undefined, true, turns.length,
            )) {
              finish(failure);
              return;
            }
            window.clearTimeout(timer);
            timer = window.setTimeout(() => finish(failure), 23_000);
          } else if (frame.status === "complete" && frame.archive_total === turns.length
              && new Set(turns.map(turn => turn.id)).size === turns.length) {
            finish({ ...failure, archive: turns });
          } else finish(failure);
          return;
        }
        if (frame.status === "page" && frame.page && !limit) pages.push(frame.page);
        else if (frame.status === "complete" && !limit) {
          finish({ index: { status: "ready", pages }, history: null });
        } else if (frame.status === "history" && frame.history?.before === before
            && frame.history.session_id === sid && frame.history.revision === revision && limit) {
          finish({ ...failure, history: frame.history });
        } else {
          finish(failure);
        }
      });
      if (!wsRef.current?.sendGetTurnNavigation(sid, revision, before, id,
        resolveHistoryCwdHint(historySessionListsRef.current, sid), limit, archive)) finish(failure);
    });
  }, []);
  const readTurnNavigationIndex = useCallback(async (source: TurnNavigationSource, before: string) =>
    (await requestTurnNavigation(source, before)).index, [requestTurnNavigation]);
  const readNavigationArchive = useCallback(async (source: TurnNavigationSource, before: string) => {
    const result = await requestTurnNavigation(source, before, undefined, true);
    return result.index.status === "unsupported" ? "unsupported" as const : result.archive ?? null;
  }, [requestTurnNavigation]);
  const readTurnNavigationPage = useCallback((
    source: TurnNavigationSource, before: string, limit?: number,
  ): Promise<History | null> => {
    if (limit) return requestTurnNavigation(source, before, limit).then(result => result.history);
    const { sid, revision } = source.cacheScope;
    const current = stateRef.current;
    const runtime = current.runtimes[sid];
    if (current.focusedSid !== sid || current.connState !== "connected" || !current.wrapperOnline
        || !runtime || runtime.historyInvalidated || runtime.historyRevision !== revision
        || runtime.historyGeneration !== source.generation
        || isHistoryRecoveryPending(current.historyRecovery, sid)) return Promise.resolve(null);
    return new Promise(resolve => {
      const id = uuid();
      const finish = (history: History | null) => {
        window.clearTimeout(timer);
        turnNavigationReads.current.delete(id);
        resolve(history);
      };
      const timer = window.setTimeout(() => finish(null), HISTORY_REQUEST_TIMEOUT_MS);
      turnNavigationReads.current.set(id, finish);
      if (!requestHistory(sid, before, HISTORY_MORE_PAGE, source.generation, revision, {
        scopeKey: source.scopeKey, viewId: "", windowEpoch: 0, pendingBefore: before,
        sourcePageKey: null, cacheOnly: true, turnNavigationRequest: id,
      })) finish(null);
    });
  }, [requestHistory, requestTurnNavigation]);
  const settleTerminalHistoryRepair = useCallback((
    sid: string,
    causalKey: string,
  ) => {
    const current = terminalHistoryRepairRef.current.get(sid);
    if (!current || causalKey !== current.key) return;
    const settled = settleTerminalHistoryRepairAttempt(current);
    if (!settled) return;
    terminalHistoryRepairRef.current.set(sid, settled);
    // The matching History reducer runs in the same inbound-message batch.
    // This local epoch gives the repair effect an explicit response boundary,
    // including when the reducer correctly rejects an older build_seq page.
    setTerminalHistoryRepairEpoch((value) => value + 1);
  }, []);
  const cancelPendingNotificationTarget = useCallback((keepPinJump = false) => {
    if (!keepPinJump) setPinJump(null);
    pendingNotificationTargetRef.current = null;
    setPendingNotificationTarget(null);
    notificationListRequestRef.current = null;
    notificationOriginRef.current = null;
    try { sessionStorage.removeItem(NOTIFICATION_TARGET_KEY); }
    catch { /* private browsing storage may be unavailable */ }
  }, []);
  // guards the once-per-connection "land on the latest session" auto-focus below
  const didInitFocusRef = useRef(false);
  const shortcutRef = useRef<{
    artifact: typeof state.artifact;
    btwSid: string | null;
    btwAvailable: boolean;
    newDshSidechat?: () => void;
    rightView: RightPanelView;
    getDiff: (file: string) => void;
    openBtw: () => void;
    collapseBtw: () => void;
    toggleCenteredBtw: () => void;
    togglePinnedTurns: () => boolean;
  }>({ artifact: null, btwSid: null, btwAvailable: false, rightView: "diff",
    getDiff: () => {}, openBtw: () => {}, collapseBtw: () => {},
    toggleCenteredBtw: () => {}, togglePinnedTurns: () => false });

  useEffect(() => {
    const current = reconcileOpenMigrationSession(
      migrateSession,
      state.sessions,
      migrateCreating,
    );
    if (current === migrateSession) return;
    setMigrateSession(current);
    setMigrateError(null);
  }, [migrateCreating, migrateSession, state.sessions]);

  useLayoutEffect(() => {
    const previous = previousMachineRef.current;
    if (previous === machineId) return;
    const departing = stateRef.current;
    const departingSession = departing.sessions.find(
      session => session.session_id === departing.focusedSid);
    if (authed && departingSession && remoteDevices.some(device => device.machine_id === previous)) {
      deviceViewsRef.current.remember(previous,
        departingSession.engine ?? "claude",
        departingSession.space ?? "code", departing);
    }
    const scope = sessionScopeKey(machineId, engineRef.current, spaceRef.current);
    const requested = preferredSurfaceFocusRef.current?.key === scope
      ? preferredSurfaceFocusRef.current : null;
    const cached = deviceViewsRef.current.get(machineId, engineRef.current, spaceRef.current);
    const restored = cached && (!requested || cached.sid === requested.sid) ? cached : undefined;
    const sid = restored?.sid ?? requested?.sid ?? lastFocusBySurfaceRef.current[scope];
    // Engine effects must not send the destination's requests on the old socket.
    wsLifecycleEpochRef.current += 1;
    const departingWs = wsRef.current;
    wsRef.current = null;
    departingWs?.stop();
    previousMachineRef.current = machineId;
    panelViewsBySurfaceRef.current.clear();
    localStorage.setItem(MACHINE_KEY, machineId);
    pendingCreateRef.current = null;
    createRequestsRef.current.clear();
    pendingSessionDeletes.current.clear();
    pendingSessionMigrationRef.current = null;
    clearForkFocusLease(false);
    setMigrateSession(null);
    setMigrateCreating(false);
    setMigrateError(null);
    pendingBtwByParentRef.current.clear();
    activeBtwByParentRef.current.clear();
    btwRequestParentsRef.current.clear();
    setBtwOpeningByParentSid({});
    setQueuedQueryEditor(null);
    btwDraftsRef.current.clear();
    questionDraftsRef.current.clear();
    setCenteredBtwScopes([]);
    setCompletionReceipts({});
    resetGoalDismissMigrationTracking(
      goalDismissMigrationsRef.current,
      goalDismissMigrationByRequestRef.current,
    );
    planProgressCacheRef.current.reset();
    sessionListsBySurfaceRef.current = deviceViewsRef.current.sessionLists(machineId);
    historySessionListsRef.current = { ...sessionListsBySurfaceRef.current };
    forkHistoryAfterFocus.current = null;
    preferredSurfaceFocusRef.current = sid ? {
      key: scope, sid, resumeRequired: !!restored,
    } : null;
    authoritativeSurfaceListsRef.current.clear();
    notificationListRequestRef.current = null;
    setRestoringSurfaceScope(null);
    sessionActivityPendingRef.current.clear();
    skillCatalogsRef.current = {};
    skillCatalogRequestsRef.current?.reset();
    setSkillCatalogs({});
    setSkillCatalogErrors({});
    setCapabilitiesByScope({});
    setStatusOpenSid(null);
    setUsageActivityOpen(false);
    setWorkManagerOpen(false);
    setWorkProjectId(null);
    setWorkDashboards({});
    setWorkDashboardMachineId(machineId);
    setWorkArtifactsOpen(false);
    setWorkArtifactsBySid({});
    setGoalUiByScope((current) => Object.fromEntries(
      Object.entries(current).map(([key, value]) => [
        key, { ...value, open: false },
      ]),
    ));
    deferredStatusRefreshRef.current.clear();
    historyRequestsRef.current.clear();
    clearTurnNavigationReads();
    clearHistoryDetailRequests();
    historyPageScopesRef.current.clear();
    prefetchedSurfacesRef.current.clear();
    historyInvalidationsRef.current.clear();
    historyInvalidationGenerationsRef.current.clear();
    historyCacheEpochRef.current.clear();
    inlineImageAssetsRef.current.clear();
    historyImageAssetsRef.current.clear();
    bumpInlineImageRevision();
    bumpHistoryImageRevision();
    dispatch(restored
      ? { type: "restore_device_view", view: restored }
      : { type: "reset" });
    if (pendingNotificationErrorRef.current) {
      dispatch({
        type: "command_error",
        detail: pendingNotificationErrorRef.current,
      });
      pendingNotificationErrorRef.current = null;
    }
  }, [authed, clearForkFocusLease, clearHistoryDetailRequests, clearTurnNavigationReads, machineId, remoteDevices]);

  // The focused session's runtime (turns/state/model/perm/queue/...). Falls back
  // to an empty runtime before any session is focused.
  const focusedSid = state.focusedSid;
  const visibleParentSid = state.newChat || previousMachineRef.current !== machineId
    ? null : focusedSid;
  const pinPanelScope = authed && pinAccount !== undefined ? JSON.stringify(["pins", pinAccount]) : null;
  const pinsShowing = pinPanelScope !== null && pinnedPanel === pinPanelScope;
  const focusedSession = state.sessions.find(
    (session) => session.session_id === focusedSid);
  const archivedBrowse = focusedSession?.tag === "archived";
  const { available: dshSides, problem: dshSidechatProblem } = useDshSidechats(dshApi, JSON.stringify([pinAccount, machineId, space]),
    authed && engine === "dsh" && !archivedBrowse ? visibleParentSid : null,
    state.btwRevision, state.connState === "connected" && state.wrapperOnline);
  const btwPanelKey = visibleParentSid && (!isCodeOnlyEngine(engine) || dshSides)
    ? btwPanelScopeKey(machineId, space, engine, visibleParentSid) : null;
  const canOpenCodexBtw = !!btwPanelKey && engine === "codex";
  useEffect(() => {
    if (canOpenCodexBtw) void loadBtwPanel().catch(() => {});
  }, [canOpenCodexBtw]);
  const btwPanelVisible = !!btwPanelKey && btwPanelScopes.includes(btwPanelKey);
  const btwPanelVisibleRef = useRef(btwPanelVisible);
  btwPanelVisibleRef.current = btwPanelVisible;
  const activeBtwGroup = visibleParentSid
    ? state.btwByParentSid[visibleParentSid] : undefined;
  const selectedBtw = activeBtwGroup?.chats.find(
    (chat) => chat.sid === activeBtwGroup.activeSid);
  const btwOpenState = visibleParentSid ? btwOpeningByParentSid[visibleParentSid] : undefined;
  const btwOpening = btwOpenState === true;
  // A catalog sync can select a sibling before our own open reply arrives.
  // Keep every action detached from real threads until that reply is matched.
  const activeBtw = btwOpening && engine === "codex" ? undefined : selectedBtw;
  const activeBtwSid = activeBtw?.sid ?? null;
  // The rendered slot owns desktop split space, never retained chat data.
  // A hidden BTW can keep running; an empty/opening visible BTW still needs room.
  const btwShowing = btwPanelVisible && !!visibleParentSid;
  const viewerKey = visibleParentSid
    ? viewerScopeKey({ machineId, space, engine, sid: visibleParentSid }) : null;
  const viewerShowing = !!viewerKey && Object.hasOwn(viewerSelections, viewerKey);
  const closeViewer = useCallback(() => {
    if (!viewerKey) return;
    setViewerSelections((current) => {
      const next = { ...current };
      delete next[viewerKey];
      return next;
    });
    setViewerUrl(null);
  }, [viewerKey]);
  const openViewer = useCallback((href?: string) => {
    if (!viewerKey || !confirmArtifactDiscard()) return;
    setPinnedPanel(null);
    setPinJump(null);
    setAgentPanel(null);
    setViewerSelections((current) => setViewerSelection(current, viewerKey, href ? null : current[viewerKey] ?? null));
    setViewerUrl(href ? { key: viewerKey, href, openId: uuid() } : null);
  }, [viewerKey, confirmArtifactDiscard]);
  const openViewerLink = useRemoteViewerLinks(
    authed && state.connState === "connected" ? viewerKey : null, openViewer);
  const openViewerPage = useCallback((page: ViewerPage) => {
    if (!viewerKey || !confirmArtifactDiscard()) return;
    setPinnedPanel(null);
    setPinJump(null);
    setAgentPanel(null);
    setViewerUrl(null);
    setViewerSelections((current) => setViewerSelection(current, viewerKey,
      { machine_id: page.machine_id, site_id: page.site_id, entry: page.entry }));
  }, [viewerKey, confirmArtifactDiscard]);
  const selectViewer = (key: string, selection: ViewerSelection | null) => {
    setViewerSelections((current) => setViewerSelection(current, key, selection));
  };
  const filesShowing = fileBrowser?.sid === visibleParentSid
    && fileBrowser?.machineId === machineId && fileBrowser?.engine === engine
    && fileBrowser?.space === space;
  const artifactsShowing = sessionArtifacts?.parentSid === visibleParentSid
    && sessionArtifacts?.machineId === machineId && sessionArtifacts?.engine === engine
    && sessionArtifacts?.space === space;
  const showDshPanel = dshPanel?.scope === sessionScopeKey(machineId, engine, space)
    && (dshPanel.search ? dshPanel.search.parent === visibleParentSid : dshPanel.sid === visibleParentSid);
  useEffect(() => {
    if (dshPanel?.search && !showDshPanel) setDshPanel(null);
  }, [dshPanel, showDshPanel]);
  const visibleRightPanel = pinsShowing ? "pins"
    : showDshPanel ? "dsh" : viewerShowing ? "viewer" : agentPanel ? "agent"
    : artifactsShowing ? "artifacts" : filesShowing ? "files"
    : rightView === "btw" && btwShowing ? "btw"
      : state.artifact ? "diff" : btwShowing ? "btw" : null;
  const panelScope = (kind: string, identity?: string) =>
    JSON.stringify([machineId, space, engine, visibleParentSid, kind, identity ?? null]);
  const rightPanelKey = pinsShowing ? pinPanelScope : visibleRightPanel ? panelScope(visibleRightPanel,
    visibleRightPanel === "artifacts" ? sessionArtifacts?.id
      : visibleRightPanel === "files" ? fileBrowser?.id
      : visibleRightPanel === "agent" ? agentPanel?.runId : undefined) : null;
  const btwScope = panelScope("btw");
  const btwChatViewRef = useMemo(() => ({ scope: btwScope, sid: activeBtwSid, current: null as ChatViewHandle | null }),
    [btwScope, activeBtwSid]);
  // Keep each surface's presentation when navigating away; only an explicit
  // open/close changes it. Returning must not request composer autofocus.
  const setCenteredBtw = (visible: boolean) => setCenteredBtwScopes(
    current => setBtwPanelScope(current, btwScope, visible));
  const btwExpanded = !!btwPanelKey && centeredBtwScopes.includes(btwScope);
  const btwRendered = visibleRightPanel === "btw" || btwExpanded;
  const panelExpanded = !!rightPanelKey && expandedPanelScopes.includes(rightPanelKey);
  const openPinnedTurns = () => {
    if (!pinPanelScope || !confirmArtifactDiscard()) return false;
    if (!pinsShowing) {
      pinnedChatRef.current?.prepareLayoutChange();
      setPinnedPanel(pinPanelScope);
      setPinNotice("");
      void turnPins.reload();
    }
    return true;
  };
  const hidePinnedTurns = (keepJump = false) => {
    pinnedChatRef.current?.prepareLayoutChange();
    setExpandedPanelScopes(current => current.filter(scope => scope !== pinPanelScope));
    setPinnedPanel(null);
    if (!keepJump) {
      if (pinNavigationTarget) cancelPendingNotificationTarget();
      else setPinJump(null);
    }
  };
  useEffect(() => {
    setBtwFocusScope(current => current === btwScope ? current : null);
  }, [btwScope]);
  // Questions, hydration and completion receipts must agree with the rendered
  // slot, including when an agent or artifact covers a retained side chat.
  const visibleBtwSid = btwRendered ? activeBtwSid : null;
  const visibleBtwSidRef = useRef(visibleBtwSid);
  visibleBtwSidRef.current = visibleBtwSid;
  const activeBtwQuestionVisible = !!(
    visibleBtwSid && state.runtimes[visibleBtwSid]?.pendingQuestion
  );
  useEffect(() => {
    if (!visibleBtwSid
        || state.connState !== "connected" || !state.wrapperOnline) {
      btwHydrationKeyRef.current = "";
      return;
    }
    if (btwHydrationKeyRef.current === visibleBtwSid) return;
    if (wsRef.current?.sendSyncBtw(visibleBtwSid)) {
      btwHydrationKeyRef.current = visibleBtwSid;
    }
  }, [
    visibleBtwSid,
    state.connState,
    state.wrapperOnline,
  ]);
  const completionBadgeSids = new Set([
    ...Object.keys(completionReceipts),
    ...state.sessions.filter(
      (session) => session.completion_unread === true,
    ).map((session) => session.session_id),
    ...Object.keys(state.runtimes).filter(
      (sid) => state.runtimes[sid]?.completion?.unread === true),
  ]);
  const catalogCompletionBySid = new Map(state.sessions.flatMap((session) => {
    const completion = catalogCompletionProjection(session);
    return completion
      ? [[session.session_id, completion] as const]
      : [];
  }));
  const completionBadges = Object.fromEntries(
    [...completionBadgeSids].flatMap((sid) => {
      const local = completionReceipts[sid] ?? {
        main: false, mainCompletionId: null,
        mainTurnEndSeq: null, mainTurnEndGeneration: null, btwSids: [],
      };
      const authoritative = newestCompletionProjection(
        state.runtimes[sid]?.completion,
        catalogCompletionBySid.get(sid),
      );
      const kind = completionBadgeKind(local, authoritative?.unread);
      return kind ? [[sid, kind]] : [];
    }),
  ) as Record<string, CompletionBadgeKind>;
  const activeScopeKey = sessionScopeKey(machineId, engine, space);
  const activeDeviceOnline = ownsDeviceState && state.connState === "connected" && state.wrapperOnline;
  const canReadMode = activeDeviceOnline && !appUpdates.maintenance;
  const finishSearchMode = useCallback((mode: ResourceProfile["mode"]) => {
    window.clearTimeout(searchModeRequest.current?.timer);
    searchModeRequest.current = null;
    setSearchMode(mode);
  }, []);
  const requestSearchMode = useCallback(() => {
    if (!canReadMode || searchModeRequest.current) return;
    const id = "search-mode-" + uuid();
    setSearchMode("loading");
    searchModeRequest.current = { id, timer: window.setTimeout(() => {
      if (searchModeRequest.current?.id === id) finishSearchMode(null);
    }, 10_000) };
    if (!wsRef.current?.requestResourceProfile(machineId, id)) finishSearchMode(null);
  }, [canReadMode, finishSearchMode, machineId]);
  useEffect(() => {
    if (!canReadMode) finishSearchMode(undefined);
  }, [canReadMode, finishSearchMode, machineId]);
  useEffect(() => () => goalApiRef.current?.reset(), [activeScopeKey]);
  useEffect(() => () => dshApi.reset(), [activeScopeKey, dshApi]);
  const activeWorkDashboard = workDashboardMachineId === machineId
    ? workDashboards[engine] ?? null
    : null;
  const activeWorkProjectId = workDashboardMachineId === machineId
    ? workProjectId
    : null;
  const currentCwd = state.cwdByScope[activeScopeKey] ?? "";
  const newChatCwd = state.newChat?.cwd ?? null;
  // An explicitly chosen account remains selected even if it disappears from
  // a later registry. Never send its draft using a fallback identity.
  const newChatClaudeProfileId = engine === "claude"
    ? state.newChat?.claudeProfileId ?? state.claudeProfileByScope[activeScopeKey]
      ?? state.defaultClaudeProfileId ?? state.claudeProfiles[0]?.id ?? null
    : null;
  const newChatCodexProfileId = engine === "codex"
    ? state.newChat?.codexProfileId ?? state.codexProfileByScope[activeScopeKey]
      ?? state.defaultCodexProfileId ?? state.codexProfiles[0]?.id ?? null
    : null;
  const newChatGeminiProfileId = engine === "antigravity" ? state.newChat?.antigravityProfileId ?? null : null;
  const newChatProfileId = newChatGeminiProfileId ?? newChatCodexProfileId ?? newChatClaudeProfileId;
  const newChatProfiles = engine === "antigravity" ? state.antigravityProfiles
    : engine === "codex" ? state.codexProfiles : state.claudeProfiles;
  const newChatProfileMissing = !!newChatProfileId && !newChatProfiles?.some(profile => profile.id === newChatProfileId);
  const geminiAccount = state.newChat ? newChatGeminiProfileId : geminiProfileIdForSession(focusedSid);
  const gatewayAccount = geminiAccount && geminiAccount !== "default" ? geminiAccount : null;
  const accountQuota = gatewayAccount ? { gateway: gatewayAccount, reading: null, loading: false } : geminiQuota;
  const newDraftKey = composerDraftKey(machineId, space, engine, newChatGeminiProfileId ? "new:" + newChatGeminiProfileId : "new");
  const engineSetupError = ownsDeviceState ? state.engineSetupErrors?.[engine] : undefined;
  const geminiReady = ownsDeviceState && state.connState === "connected"
    && state.wrapperOnline && state.antigravityAvailable === true && !state.engineSetupErrors?.antigravity;
  const geminiOffline = state.connState === "disconnected"
    || (!state.wrapperOnline && state.wrapperConnection === "offline");
  const geminiSetup = engine !== "antigravity" || geminiReady ? undefined
    : geminiOffline ? "offline"
      : ownsDeviceState && (state.antigravityAvailable === false || engineSetupError) ? "unavailable" : "checking";
  const newChatAntigravityModel = engine === "antigravity" ? state.newChat?.model : undefined;
  const antigravityCatalog = engine === "antigravity" && geminiReady && state.antigravityCatalog?.cwd === newChatCwd
    && (state.antigravityCatalog?.profileId ?? null) === newChatGeminiProfileId
    && (state.antigravityCatalog?.model ?? null) === (newChatAntigravityModel ?? null)
    ? state.antigravityCatalog : undefined;
  const newChatCatalogScopeKey = modelCatalogScopeKey(
    engine, newChatProfileId);
  const newChatCatalog = catalogForEngineProfile(
    state.catalog, engine, newChatProfileId,
    space === "code" ? newChatCwd : undefined);
  const newChatDefaults = resolveNewChatLocalDefaults(
    engine,
    space,
    newChatCwd ?? "",
    state.catalogDefault,
    state.catalogDefaultEffort,
    state.catalogDefaultCwd,
    newChatCatalogScopeKey,
  );
  const rt = state.runtimes[focusedSid ?? ""] ?? createRuntime();
  const baseHistoryView = displayHistoryProjection(
    state.historyRecovery,
    focusedSid,
    rt,
    state.historyBrowse,
    state.retainedHistoryBrowse,
  );
  const focusedEngine = (focusedSession?.engine ?? engine) as Engine;
  const recoveredQueries = useMemo(() => savedQueries.filter(q => authed && q.sid === visibleParentSid
    && q.engine === focusedEngine && q.space === space), [savedQueries, authed, visibleParentSid, focusedEngine, space]);
  const devicePreferenceSid = visibleParentSid && !visibleParentSid.startsWith("tmp-")
    && (focusedSession?.engine ?? "claude") === engine
    && (focusedSession?.space ?? "code") === space
    ? focusedSession?.session_id : undefined;
  useEffect(() => {
    if (!authed || !hasSelectedDevice || !ownsDeviceState || sessionNavigationTarget) return;
    const saved = deviceSurfaceFor(machineId);
    const sameSurface = saved?.engine === engine && saved.space === space;
    const sid = devicePreferenceSid ?? (sameSurface ? saved.sid : undefined);
    if (sameSurface && saved.sid === sid) return;
    const surface = { engine, space, sid };
    deviceSurfacesRef.current.set(machineId, surface);
    if (pinAccount !== undefined) writeDeviceSurface(localStorage, pinAccount, machineId, surface);
  }, [
    authed, devicePreferenceSid, deviceSurfaceFor, engine, hasSelectedDevice,
    machineId, ownsDeviceState, pinAccount, sessionNavigationTarget, space,
  ]);
  const pinSourceTitle = (focusedSession?.summary || focusedSession?.first_prompt || "")
    .slice(0, 512).replace(/[\uD800-\uDBFF]$/, "");
  const pinSource = useMemo<PinSource | null>(() => visibleParentSid && !visibleParentSid.startsWith("tmp-")
    ? { machine_id: machineId, space, engine: focusedEngine, session_id: visibleParentSid, title: pinSourceTitle }
    : null, [visibleParentSid, machineId, space, focusedEngine, pinSourceTitle]);
  const turnNavigationSource = useMemo<TurnNavigationSource | null>(() => {
    if (!authed || pinAccount === undefined || !visibleParentSid || visibleParentSid.startsWith("tmp-")
        || !rt.historyRevision || rt.historyInvalidated) return null;
    const cacheScope = { machineId, space, engine: focusedEngine, sid: visibleParentSid, revision: rt.historyRevision };
    const scopeKey = historyPageCacheScopeKey(cacheScope);
    // Only an explicit continuity proof permits keeping the visible rail
    // when Codex attaches a client message id to an existing native turn.
    const continuity = focusedEngine === "codex" && rt.historyGeneration && rt.historyContinuityRevision;
    const viewScope = continuity ? historyPageCacheScopeKey({ ...cacheScope, revision: continuity }) : scopeKey;
    return { key: JSON.stringify([pinAccount, scopeKey, rt.historyGeneration]),
      viewKey: JSON.stringify([pinAccount, viewScope, rt.historyGeneration]),
      scopeKey, cacheScope, generation: rt.historyGeneration };
  }, [authed, pinAccount, visibleParentSid, rt.historyRevision, rt.historyContinuityRevision, rt.historyGeneration,
    rt.historyInvalidated, machineId, space, focusedEngine]);
  const navigationDevice = remoteDevices.find(device => device.machine_id === machineId);
  const archiveSupported = navigationDevice?.history_archive === true;
  // A DSH page cursor can denote turn/start, while the rendered row owns the
  // later user/message id. Prove overlap by a displayed canonical identity.
  const archiveAnchor = rt.turns.find(turn => turn.prompt || turn.imageRefs?.length
    || turn.files?.length || turn.detailReasons?.includes("image_deferred")) ?? rt.turns[0];
  // The question browser shares the rail's paged summary archive. Opening
  // it must not enable the rail or read the detail of every turn.
  const questionHeaderEnabled = supportsQuestionHistory(focusedEngine) && !state.newChat && appearance.questionHeader;
  const questionScope = focusedSid && questionHeaderEnabled
    ? JSON.stringify([pinAccount, activeScopeKey, focusedSid]) : null;
  const [questionArchive, requestQuestionArchive] = useState<string | null>(null);
  const readingQuestions = !!questionScope && questionArchive === questionScope;
  const navigationArchive = useNavigationArchive(
    appearance.turnNavigation || readingQuestions ? turnNavigationSource : null,
    rt.historyHeadKnown ? archiveAnchor?.historyTurnId ?? archiveAnchor?.id ?? null : null,
    rt.turns, rt.historyHeadTurns, historyPageCacheRef.current, readNavigationArchive,
    archiveSupported && state.connState === "connected" && state.wrapperOnline && !baseHistoryView.recovering,
  );
  // The rail can display rows that have never been in the paged history.
  // Overlay only explicitly requested details, leaving the cached archive intact.
  const archiveDetails = turnNavigationSource && navigationArchive.turns
    && state.archiveDetails?.viewId === turnNavigationSource.key ? state.archiveDetails : null;
  const archive = useMemo(() => {
    const rows = navigationArchive.turns;
    if (!rows || !archiveDetails) return rows;
    const details = new Map(archiveDetails.turns.map(turn => [canonicalTurnId(turn), turn]));
    return rows.map(turn => details.get(canonicalTurnId(turn)) ?? turn);
  }, [navigationArchive.turns, archiveDetails]);
  const archiveRef = useRef({ source: turnNavigationSource, rows: archive });
  archiveRef.current = { source: turnNavigationSource, rows: archive };
  const settledCodex = focusedEngine === "codex" && rt.state === "idle"
    && rt.historyHeadKnown && rt.historyLiveSeq >= rt.lastNarrativeSeq;
  const archiveTurns = useMemo(() => archive && !baseHistoryView.recovering
    ? mergeNavigationArchive(archive, baseHistoryView.turns === rt.turns
      ? rt.turns : [...baseHistoryView.turns, ...rt.turns], rt.historyHeadTurns, settledCodex) : null,
  [archive, baseHistoryView.recovering, baseHistoryView.turns, rt.historyHeadTurns, rt.turns, settledCodex]);
  const completeTurns = navigationArchive.complete ? archiveTurns : null;
  // A hot archive can supply the rail immediately. Mount the regular page
  // first so WebKit measures the tail before the virtualizer adds older
  // rows, using the same guarded prepend as a disk or network restore.
  const historyView = navigationArchive.restoring ? baseHistoryView : completeTurns ? {
    ...baseHistoryView, turns: completeTurns,
    hasMore: false, hasNewer: false, browsing: false,
    oldestId: completeTurns[0]?.id ?? null,
  } : archiveTurns && !baseHistoryView.browsing
    ? { ...baseHistoryView, turns: archiveTurns } : baseHistoryView;
  const verifyingReplay = activeDeviceOnline && settledCodex && !rt.historyInvalidated
    && !historyView.browsing && !historyView.recovering
    ? pendingCodexToolReplay(rt.turns, rt.historyNewestId) : undefined;
  const chatTurns = useMemo(() => verifyingReplay && historyView.turns.at(-1)?.id === verifyingReplay
    ? historyView.turns.slice(0, -1) : historyView.turns, [historyView.turns, verifyingReplay]);
  const chatTurnsRef = useRef(chatTurns);
  chatTurnsRef.current = chatTurns;
  const chatReadingMemory = useChatReadingMemory(
    activeScopeKey, focusedSid, rt, state.historyBrowse, dispatch,
    !state.newChat && !isHistoryRecoveryPending(state.historyRecovery, focusedSid), authed,
    historyPageCacheScopeKey({ machineId, engine, space, sid: focusedSid ?? "", revision: rt.historyRevision ?? "" }),
    completeTurns,
  );
  const pinSources = useMemo(() => completeTurns ?? (historyView.turns === rt.turns ? rt.turns
    : [...rt.turns, ...historyView.turns]), [completeTurns, historyView.turns, rt.turns]);
  const turnPins = usePinnedTurns(authed ? pinAccount : undefined, pinSource, pinSources);
  const btwRuntime = visibleBtwSid ? state.runtimes[visibleBtwSid] : undefined;
  const btwView = btwRuntime?.btwReplayView ?? (btwRuntime?.loading || btwRuntime?.replaying ? null : btwRuntime);
  const btwReadingMemory = useChatReadingMemory(
    btwScope, visibleBtwSid, btwRuntime, null, null,
    appearance.turnNavigation && !!btwView?.turns.length, authed,
  );
  const retainNavigation = navigationArchive.retained && historyView.turns === archiveTurns;
  const navigationTurns = retainNavigation ? archiveTurns : completeTurns;
  const archiveMarks = useTurnNavigationMarks(navigationTurns);
  const searchTarget = searchJump?.scope === activeScopeKey && searchJump.sid === visibleParentSid
    ? searchJump : null;
  const pendingHit = searchTarget && !searchTarget.failed && !searchTarget.located ? searchTarget.hit : null;
  const pendingHitRef = useRef(pendingHit);
  pendingHitRef.current = pendingHit;
  const turnNavigation = useTurnNavigation(turnNavigationSource,
    rt.historyHeadKnown && rt.hasMore ? rt.oldestId ?? null : null, historyPageCacheRef.current,
    readTurnNavigationPage, readTurnNavigationIndex,
    !completeTurns && (!!pendingHit || (!!pinJump && !pinJump.navigating && samePinSource(pinSource, pinJump.pin.source)))
      && state.connState === "connected" && state.wrapperOnline && !historyView.recovering);
  const clearTurnNavigation = turnNavigation.clear;
  const turnNavigationKey = turnNavigationSource?.key;
  const turnNavigationKeyRef = useRef(turnNavigationKey);
  turnNavigationKeyRef.current = turnNavigationKey;
  const navigationReady = !!archiveMarks && archiveMarks.length > 1;
  const turnNavigationStatus = appearance.turnNavigation && visibleParentSid && !visibleParentSid.startsWith("tmp-")
    ? navigationArchive.failed ? "历史索引读取失败"
      : retainNavigation ? "正在补全历史索引"
      : navigationReady ? undefined
      : navigationDevice && !archiveSupported ? "请更新此设备的 Wrapper"
      : archiveMarks || (rt.historyHeadKnown && !rt.turns.length) ? "此会话的可导航问答不足两轮"
      : !navigationDevice || state.connState !== "connected" || !state.wrapperOnline ? "等待设备连接"
      : "正在读取完整历史索引"
    : undefined;
  const turnNavigationJump = useRef<object | null>(null);
  const navigationReveal = useRef<{ key: string; viewId: string | null; id: string } | null>(null);
  useLayoutEffect(() => {
    turnNavigationJump.current = null;
    navigationReveal.current = null;
  }, [turnNavigationKey, appearance.turnNavigation]);
  useEffect(() => {
    if (authed && engine === "antigravity" && geminiReady && !gatewayAccount) requestGeminiQuota();
  }, [authed, engine, geminiReady, gatewayAccount, requestGeminiQuota]);
  useEffect(() => {
    if (space !== "code" || state.connState !== "connected" || !state.wrapperOnline) return;
    if (!historyView.turns.some((turn) => turn.sourceThreadId?.startsWith("ccr:")
      || turn.sessionMessages?.some((receipt) => receipt.threadId.startsWith("ccr:"))
      || turn.blocks.some((block) => block.kind === "tool" && (block.tool.includes("cc_remote_messages")
        || block.tool === "mcp__cc-remote-ask__send_message")))) return;
    for (const other of ["claude", "codex", "antigravity"] as const) {
      if (other === focusedEngine || (other === "antigravity" && !state.antigravityAvailable)) continue;
      const key = `code:${other}`;
      if (!prefetchedSurfacesRef.current.has(key) && wsRef.current?.sendListSessions(other, "code")) {
        prefetchedSurfacesRef.current.add(key);
      }
    }
  }, [space, focusedEngine, historyView.turns, state.connState, state.wrapperOnline, state.antigravityAvailable]);
  useEffect(() => {
    if (!focusedSid || state.newChat) {
      archivedBrowseRef.current = null;
      return;
    }
    const focusedSpace = focusedSession?.space === "work" ? "work" : space;
    if (focusedSession?.tag === "archived") {
      archivedBrowseRef.current = focusedSid;
      if (forkHistoryAfterFocus.current?.sid === focusedSid) forkHistoryAfterFocus.current = null;
      return;
    }
    const archivedBrowse = archivedBrowseRef.current;
    if (archivedBrowse !== focusedSid) return;
    if (state.connState !== "connected" || !state.wrapperOnline) return;
    archivedBrowseRef.current = null;
    if (focusedEngine === "antigravity" && focusedSession?.forked_from_id) {
      forkHistoryAfterFocus.current = { sid: focusedSid };
    }
    wsRef.current?.sendSwitchSession(
      focusedSid, focusedEngine, focusedSpace);
  }, [
    focusedEngine,
    focusedSession?.forked_from_id,
    focusedSession?.space,
    focusedSession?.tag,
    focusedSid,
    space,
    state.connState,
    state.newChat,
    state.wrapperOnline,
  ]);
  useEffect(() => {
    setAgentPanel(null);
  }, [activeScopeKey, focusedSid, focusedEngine, space, rt.historyRevision]);
  const focusedCodexProfileId = focusedEngine === "codex"
    ? focusedSession?.codex_profile_id
      ?? codexProfileIdForSession(focusedSid, state.defaultCodexProfileId)
    : null;
  const focusedClaudeProfileId = focusedEngine === "claude"
    ? focusedSession?.claude_profile_id
      ?? claudeProfileIdForSession(focusedSid, state.defaultClaudeProfileId)
    : null;
  const focusedAccountProfileId = focusedEngine === "codex"
    ? focusedCodexProfileId : focusedClaudeProfileId;
  const composerReadoutKey = authed && pinAccount !== undefined && ownsDeviceState
    && devicePreferenceSid && !state.newChat
    ? JSON.stringify([pinAccount, machineId, focusedEngine, space,
      focusedAccountProfileId, devicePreferenceSid]) : null;
  const cachedComposerReadout = useMemo(() => composerReadoutKey
    ? readComposerReadout(localStorage, composerReadoutKey) : undefined, [composerReadoutKey]);
  const liveComposerContext = rt.contextExactReport ?? rt.contextReport;
  const liveComposerSettings = (rt.perm !== "" || !!rt.dsh || !!rt.antigravity)
    && rt.syncReady && !rt.awaitingFocusState && !rt.external && activeDeviceOnline;
  useEffect(() => {
    if (!composerReadoutKey || !liveComposerSettings || archivedBrowse) return;
    saveComposerReadout(localStorage, composerReadoutKey, {
      model: rt.model, effort: rt.effort, perm: rt.perm,
      permissionProfile: rt.permissionProfile ?? undefined,
      context: rt.model && (!liveComposerContext?.model
        || matchModelId(liveComposerContext.model) === rt.model)
        ? composerContextReadout(focusedEngine, liveComposerContext) : undefined,
    });
  }, [composerReadoutKey, liveComposerSettings, archivedBrowse, focusedEngine,
    liveComposerContext, rt.model, rt.effort, rt.perm, rt.permissionProfile]);
  const focusedNativeSessionId = focusedSession?.native_session_id
    ?? (rt.ccSessionId
      ? nativeProfileSessionId(rt.ccSessionId)
      : rt.ccSessionId);
  const focusedCatalog = catalogForEngineProfile(
    state.catalog, focusedEngine, focusedAccountProfileId,
    space === "code" ? focusedSession?.cwd || currentCwd : undefined,
    focusedEngine === "codex" || focusedEngine === "antigravity" ? focusedSid : undefined);
  const completedGoalRetired = completedGoalHasNewerUserTurn(
    rt.goal, rt.turns,
  ) || completedGoalHasNewerUserTurn(rt.goal, historyView.turns);
  // A live plan always wins over plans found while browsing older history.
  // When the runtime's small newest-turn window has no plan, the displayed
  // history may still reveal the plan which owns this session's long task.
  const runtimePlanProgress = latestPlanProgress(rt.turns);
  const historyPlanProgress = historyView.browsing || historyView.recovering
    ? latestPlanProgress(historyView.turns) : null;
  let planProgress = focusedSid
      ? planProgressCacheRef.current.resolve({
        machineId,
        engine: focusedEngine,
        space,
        sid: focusedSid,
        runtime: runtimePlanProgress,
        history: historyPlanProgress,
        runtimeTurns: rt.turns,
        historyTurns: historyView.turns,
        recovering: historyView.recovering,
        runtimeLoading: rt.loading === true,
        permissionMode: rt.perm,
      })
    : null;
  // An unfinished snapshot from the completed Goal must not briefly become the
  // standalone monitor for the next task. Keep only a Plan whose owning user
  // turn starts after the authoritative Goal completion boundary.
  if (focusedEngine !== "claude" && completedGoalRetired && planProgress
      && !planFollowsCompletedGoal(rt.goal, planProgress)) {
    planProgressCacheRef.current.clear({
      machineId, engine: focusedEngine, space, sid: focusedSid!,
    });
    planProgress = null;
  }
  if (focusedEngine === "claude") planProgress = claudePlanProgress(rt.claudePlan);
  if (planProgress && focusedEngine === "codex" && appearance.processAppearance.codexStyle === "grouped"
      && canShowPlanInline(chatTurns, planProgress)) planProgress = null;
  const planProgressSource = planProgress?.source ?? null;
  const capabilityCwd = focusedSession?.cwd || currentCwd;
  const requestFocusedModels = () => wsRef.current?.sendGetModels(
    focusedEngine, focusedEngine === "claude" && space === "code" ? capabilityCwd : undefined,
    focusedCodexProfileId, focusedClaudeProfileId,
    focusedEngine === "codex" || focusedEngine === "antigravity" ? focusedSid : undefined);
  const focusedComposerDraftKey = composerDraftKey(
    machineId, space, focusedEngine, focusedSid ?? "",
  );
  const sessionOpenError = activeDeviceOnline && !archivedBrowse ? rt.sessionOpenError : null;
  const otherCodexWriter = activeDeviceOnline && !archivedBrowse && focusedEngine === "codex"
    && sessionControlHasOtherWriter(rt.control);
  const rewindDisabledReason = state.connState !== "connected" || !state.wrapperOnline
    ? "请等待连接恢复后回退"
    : historyView.recovering || rt.loading || !rt.syncReady
    ? "正在同步会话，请稍后回退"
    : rt.state !== "idle" || rt.acceptancePending || rt.queue.length > 0
      || rt.pendingSend || rt.backgroundProcesses.some(task => task.status === "running")
    ? "会话有运行中或排队中的任务，请等待完成后回退"
    : (rt.control ? sessionControlLocksInput(rt.control) : rt.external)
    ? "请先退出正在控制此会话的本机终端"
    : focusedSession?.tag === "archived" ? "请先取消归档后回退" : null;
  const rewind = useClaudeRewind({ scope: focusedComposerDraftKey, sid: focusedSid,
    disabledReason: rewindDisabledReason, ws: wsRef, drafts: composerDraftsRef.current,
    onPrefill: setEditPrompt });
  const newChatDshPreset = dshPresetSelection?.scope === activeScopeKey
    ? dshPresetSelection.value : state.dshPresets?.find(preset => preset.is_default)?.id ?? null;
  const focusedSkillCatalogKey = skillCatalogKey(
    machineId, focusedEngine, space, capabilityCwd,
    focusedCodexProfileId, focusedClaudeProfileId,
    focusedEngine === "dsh" || focusedEngine === "antigravity" ? focusedSid : undefined);
  const newChatSkillCatalogKey = skillCatalogKey(
    machineId, engine, space, state.newChat?.cwd ?? currentCwd,
    newChatCodexProfileId, newChatClaudeProfileId,
    engine === "dsh" ? `preset:${newChatDshPreset ?? ""}` : newChatGeminiProfileId);
  focusedSkillScopeRef.current = {
    key: focusedSkillCatalogKey,
    engine: focusedEngine,
    space,
    cwd: capabilityCwd,
    skillsOnly: true,
    claudeProfileId: focusedClaudeProfileId,
    codexProfileId: focusedCodexProfileId,
    sid: focusedSid,
  };
  // New-chat account/cwd overrides belong to the draft, not the last focused
  // session. Work has no private cwd until creation, so cannot read a catalog.
  const capabilitiesScope = useMemo<SkillCatalogRequest | null>(() => {
    if (newChatCwd !== null) {
      if (space === "work" || newChatProfileMissing) return null;
      return { key: newChatSkillCatalogKey, engine, space, cwd: newChatCwd,
        skillsOnly: false, claudeProfileId: newChatClaudeProfileId,
        codexProfileId: newChatCodexProfileId, antigravityProfileId: newChatGeminiProfileId, dshPreset: newChatDshPreset };
    }
    return { key: focusedSkillCatalogKey, engine: focusedEngine, space,
      cwd: capabilityCwd, skillsOnly: false,
      claudeProfileId: focusedClaudeProfileId, codexProfileId: focusedCodexProfileId, sid: focusedSid };
  }, [newChatCwd, space, newChatProfileMissing, newChatGeminiProfileId,
    newChatSkillCatalogKey, engine, newChatClaudeProfileId, newChatCodexProfileId,
    focusedSkillCatalogKey, focusedEngine, capabilityCwd,
    focusedClaudeProfileId, focusedCodexProfileId, focusedSid, newChatDshPreset]);
  capabilitiesScopeRef.current = capabilitiesOpen ? capabilitiesScope : null;
  const activeBtwDraftKey = composerDraftKey(
    machineId, space,
    (activeBtw?.engine ?? focusedEngine),
    activeBtwSid ? `btw:${activeBtwSid}` : `btw-opening:${visibleParentSid}`,
  );
  const inlineImageAssets = focusedSid
    ? inlineImageAssetsRef.current.forSession(focusedSid) : {};
  const btwInlineImageAssets = activeBtwSid
    ? inlineImageAssetsRef.current.forSession(activeBtwSid) : {};
  const historyImageAssets = focusedSid
    ? historyImageAssetsRef.current.forSession(focusedSid) : {};
  const currentWorkArtifacts = focusedSid ? (workArtifactsBySid[focusedSid] ?? []) : [];
  const unconfirmedQueued = collectUnconfirmedQueries(state.runtimes);
  const unconfirmedReplaceable = collectUnconfirmedQueries(
    state.runtimes, focusedSid);
  const btwUnconfirmedReplaceable = collectUnconfirmedQueries(
    state.runtimes, activeBtwSid);
  const queueCapacity = deferredQueueCapacity(state);
  const replaceQueueCapacity = deferredQueueCapacity(state, focusedSid);
  const btwReplaceQueueCapacity = deferredQueueCapacity(
    state, activeBtwSid);
  const focusedGoalScopeKey = focusedSid
    ? goalUiScopeKey(machineId, space, focusedEngine, focusedSid) : null;
  const storedGoalPreference = focusedGoalScopeKey
    ? goalUiPreferencesRef.current[focusedGoalScopeKey] : undefined;
  const storedGoalIdentity = goalStableIdentity(rt.goal);
  const goalUi = focusedGoalScopeKey
    ? goalUiByScope[focusedGoalScopeKey] ?? (storedGoalPreference?.known
      ? {
          revealed: rt.goalDismissed ? false : storedGoalPreference.hiddenGoal
            ? !!rt.goal && storedGoalPreference.hiddenGoal !== storedGoalIdentity
            : !!rt.goal || shouldRecoverGoalUi(storedGoalPreference),
          open: false,
          loading: !rt.goal,
        }
      : undefined)
    : undefined;
  const focusedCompletion = newestCompletionProjection(
    rt.completion,
    catalogCompletionProjection(focusedSession),
  );
  const terminalRepairState = mergeSessionActivityState(
    focusedSession?.state,
    rt.state,
    rt.mirroredRunning,
  );

  useEffect(() => {
    setQueuedQueryEditor((current) => (
      current
      && ((current.sid !== focusedSid && current.sid !== activeBtwSid)
        || (current.deliveryUnknown && !recoveredQueries.some(q => q.msg_id === current.msgId)))
        ? null
        : current
    ));
  }, [activeBtwSid, focusedSid, recoveredQueries]);

  useEffect(() => {
    if (focusedEngine === "claude" && authed && focusedSid && !state.newChat
        && state.connState === "connected" && state.wrapperOnline) {
      wsRef.current?.sendGetClaudePlanTo(focusedSid);
    }
  }, [authed, focusedEngine, focusedSid, machineId, state.connState, state.wrapperOnline, state.newChat]);

  useEffect(() => {
    if (isCodeOnlyEngine(focusedEngine) || !authed || !focusedSid || !focusedGoalScopeKey || state.newChat
        || archivedBrowse || otherCodexWriter
        || state.connState !== "connected" || !state.wrapperOnline) {
      return;
    }
    const requestKey = `${wsLifecycleEpochRef.current}\0${focusedGoalScopeKey}`;
    if (goalRecoveryRequestsRef.current.has(requestKey)) return;
    const requestId = wsRef.current?.sendGetGoalTo(focusedSid) ?? null;
    if (!requestId) return;
    goalRecoveryRequestsRef.current.add(requestKey);
    goalRequestScopeByIdRef.current.set(requestId, {
      scopeKey: focusedGoalScopeKey,
      sid: focusedSid,
    });
    setGoalUiByScope((current) => {
      if (current[focusedGoalScopeKey]?.open) return current;
      const preference = goalUiPreferencesRef.current[focusedGoalScopeKey];
      const runtime = stateRef.current.runtimes[focusedSid];
      const goal = runtime?.goal;
      return {
        ...current,
        [focusedGoalScopeKey]: {
          // Discover an existing Goal silently on a new browser/device. The
          // authoritative non-null response reveals it unless the wrapper says
          // this exact generation was dismissed. Legacy local dismissals are
          // migrated when that response arrives.
          revealed: goal
            ? !runtime.goalDismissed
              && preference?.hiddenGoal !== goalStableIdentity(goal)
            : shouldRecoverGoalUi(preference),
          open: false,
          loading: !goal,
        },
      };
    });
  }, [
    authed,
    archivedBrowse,
    focusedEngine,
    focusedGoalScopeKey,
    focusedSid,
    otherCodexWriter,
    state.connState,
    state.newChat,
    state.wrapperOnline,
  ]);

  useEffect(() => {
    // Request/build ordering is scoped to one wrapper connection. Keep each
    // sid's bounded attempts across ordinary focus changes so a legacy receipt
    // outside the newest page cannot rescan a multi-megabyte transcript every
    // time the user returns to the session.
    terminalHistoryRepairRef.current.clear();
  }, [machineId, state.connState]);

  useEffect(() => {
    const completionId = focusedCompletion?.id ?? null;
    if (!focusedSid || state.newChat
        || historyView.browsing || state.connState !== "connected"
        || !state.wrapperOnline || !rt.syncReady
        || terminalRepairState !== "idle" || rt.acceptancePending) return;
    const completionMissing = completionNeedsHistoryRepair(
      historyView.turns, completionId);
    const idleTailMissing = idleTurnNeedsHistoryRepair(historyView.turns);
    if (!completionMissing && !idleTailMissing) {
      terminalHistoryRepairRef.current.delete(focusedSid);
      return;
    }
    const latest = historyView.turns[historyView.turns.length - 1];
    // A successful completion receipt is the strongest post-TurnEnd causal
    // key. Failed/interrupted turns have no unread receipt, so bind their
    // fallback to the exact idle generation/lifecycle and newest display row.
    const repairKey = completionMissing && completionId
      ? completionId
      : [
          "idle",
          wsRef.current?.generationFor(focusedSid) ?? "",
          rt.lastLifecycleSeq,
          latest?.clientMsgId ?? latest?.historyTurnId ?? latest?.id ?? "",
        ].join("\0");
    const attempt = nextTerminalHistoryRepairAttempt(
      terminalHistoryRepairRef.current.get(focusedSid),
      repairKey,
      MAX_TERMINAL_HISTORY_REPAIR_ATTEMPTS,
    );
    if (!attempt) return;
    const accepted = requestHistory(
      focusedSid,
      undefined,
      HISTORY_INITIAL_PAGE,
      wsRef.current?.generationFor(focusedSid),
      undefined,
      undefined,
      { supersedePending: true, causalKey: repairKey },
    );
    if (accepted) {
      terminalHistoryRepairRef.current.set(focusedSid, attempt);
    }
  }, [
    focusedCompletion?.id,
    focusedSid,
    historyView.browsing,
    historyView.turns,
    requestHistory,
    rt.acceptancePending,
    rt.lastLifecycleSeq,
    rt.syncReady,
    state.connState,
    state.newChat,
    state.wrapperOnline,
    terminalHistoryRepairEpoch,
    terminalRepairState,
  ]);

  useEffect(() => {
    const acknowledgeVisible = () => {
      if (document.hidden) return;
      const current = stateRef.current;
      const parentSid = current.newChat ? null : current.focusedSid;
      if (!parentSid) return;
      const btwSid = visibleBtwSidRef.current;
      const completion = newestCompletionProjection(
        current.runtimes[parentSid]?.completion,
        catalogCompletionProjection(current.sessions.find(
          (session) => session.session_id === parentSid)),
      );
      const completionId = completionAcknowledgementId(
        completionReceiptsRef.current[parentSid], completion);
      const mainAcknowledgementQueued = completionId !== null
        && wsRef.current?.sendAcknowledgeCompletionTo(
          parentSid, completionId) !== null;
      setCompletionReceipts((receipts) => {
        let next = acknowledgeCompletion(
          receipts, parentSid, { main: mainAcknowledgementQueued });
        if (btwSid) {
          next = acknowledgeCompletion(
            next, parentSid, { btwSid });
        }
        return next;
      });
    };
    acknowledgeVisible();
    document.addEventListener("visibilitychange", acknowledgeVisible);
    return () => document.removeEventListener(
      "visibilitychange", acknowledgeVisible);
  }, [
    visibleParentSid,
    visibleBtwSid,
    rt.completion?.id,
    rt.completion?.unread,
    focusedSession?.completion_id,
    focusedSession?.completion_revision,
    focusedSession?.completion_unread,
  ]);

  const clearSkillCatalogError = useCallback((key: string) => {
    setSkillCatalogErrors(current => {
      if (!current[key]) return current;
      const next = { ...current };
      delete next[key];
      return next;
    });
  }, []);
  const storeSkillCatalog = useCallback((
    key: string,
    items: EngineCapabilityItem[], dshCommands?: DshCommandInfo[],
  ) => {
    const next = cacheSkillCatalog(
      skillCatalogsRef.current, key, items, Date.now(), dshCommands);
    skillCatalogsRef.current = next;
    setSkillCatalogs(next);
    clearSkillCatalogError(key);
  }, [clearSkillCatalogError]);
  const requestSkillCatalog = useCallback((
    request: SkillCatalogRequest,
    force = false,
  ) => {
    const cached = skillCatalogsRef.current[request.key];
    if (request.skillsOnly && !force && skillCatalogFresh(cached)) return false;
    return skillCatalogRequestsRef.current?.request(request) ?? false;
  }, []);
  const acceptSkillCatalog = useCallback((msg: EngineCapabilities) => {
    const coordinator = skillCatalogRequestsRef.current;
    if (!coordinator) return;
    const accepted = coordinator.accept(msg);
    if (!accepted) return;
    const matchedScope = accepted.request;
    if (!accepted.superseded && skillCatalogRefreshSucceeded(msg)) {
      storeSkillCatalog(
        matchedScope.key,
        msg.items.filter((item) => item.kind === "skill"), msg.dsh_commands);
    } else if (!accepted.superseded && msg.skills_only) {
      setSkillCatalogErrors(current => ({ ...current, [matchedScope.key]: true }));
    }
    if (!accepted.superseded && !msg.skills_only) {
      setCapabilitiesByScope((current) => ({
        ...current,
        [matchedScope.key]: msg,
      }));
    }
    if (capabilitiesScopeRef.current?.key === matchedScope.key
        && !coordinator.hasPendingMutation(matchedScope.key)
        && !coordinator.hasPendingRead(matchedScope.key, false)) {
      setCapabilitiesLoading(false);
    }
  }, [storeSkillCatalog]);
  const trackCapabilityMutation = useCallback((
    requestId: string | null | undefined,
    request: SkillCatalogRequest,
  ) => {
    if (!skillCatalogRequestsRef.current?.trackMutation(requestId, request)) {
      setCapabilitiesLoading(false);
    }
  }, []);
  const loadMessageImage = useCallback((
    sid: string,
    path: string,
    stablePreviewId?: string,
  ): boolean => {
    const ws = wsRef.current;
    const current = stateRef.current;
    const focusedSid = current.newChat ? null : current.focusedSid;
    const activeBtwSid = focusedSid
      ? current.btwByParentSid[focusedSid]?.activeSid ?? null : null;
    if (!ws || (focusedSid !== sid && activeBtwSid !== sid)) return false;
    const cache = inlineImageAssetsRef.current;
    const assetKey = stablePreviewId ?? path;
    if (cache.has(sid, path, assetKey)) return true;
    const previewId = stablePreviewId ?? uuid();
    const requestId = uuid();
    if (!cache.begin({
      sid, path, assetKey, previewId, requestId,
    })) return false;
    if (!ws.sendGetPreviewAsset(path, previewId, requestId, sid)) {
      cache.cancel(requestId);
      return false;
    }
    bumpInlineImageRevision();
    return true;
  }, []);
  const loadFocusedMessageImage = useCallback((
    path: string,
    stablePreviewId?: string,
  ) => (
    focusedSid
      ? loadMessageImage(focusedSid, path, stablePreviewId)
      : false
  ), [focusedSid, loadMessageImage]);
  const loadBtwMessageImage = useCallback((
    path: string,
    stablePreviewId?: string,
  ) => (
    activeBtwSid
      ? loadMessageImage(activeBtwSid, path, stablePreviewId)
      : false
  ), [activeBtwSid, loadMessageImage]);
  const authorizeMessageImage = useCallback((
    authorization: PreviewAuthorizationState,
    decision: "allow" | "deny",
  ): boolean => {
    const cache = inlineImageAssetsRef.current;
    const request = cache.authorizationRequest(authorization);
    if (!request) return false;
    if (!wsRef.current?.sendAuthorizePreview(
      authorization.authorizationId,
      authorization.requestId,
      decision,
      request.sid,
    )) return false;
    if (!cache.markAuthorizationSubmitting(authorization)) return false;
    bumpInlineImageRevision();
    return true;
  }, []);
  const loadHistoryImage = useCallback((
    turnId: string,
    imageId: string,
    variant: "thumbnail" | "full",
  ): boolean => {
    const sid = stateRef.current.focusedSid;
    const ws = wsRef.current;
    if (!sid || !ws) return false;
    const revision = stateRef.current.runtimes[sid]?.historyRevision;
    if (!revision) return false;
    const cache = historyImageAssetsRef.current;
    if (cache.has(sid, turnId, imageId, variant)) return true;
    const requestId = uuid();
    if (!cache.begin({
      sid, turnId, imageId, variant, requestId, revision,
    })) return false;
    if (!ws.sendGetHistoryImage(
      sid, turnId, imageId, variant, requestId, revision,
    )) {
      cache.cancel(requestId);
      return false;
    }
    bumpHistoryImageRevision();
    return true;
  }, []);

  // HttpOnly cookies can't be inspected from JS. Ask the relay whether this
  // browser session is still registered before opening a WebSocket; this also
  // makes relay restarts (which intentionally revoke old sessions) fail closed.
  useEffect(() => {
    // Never retain credentials/markers from the pre-HttpOnly implementation.
    clearLegacyAuthMarkers(localStorage);
    let cancelled = false;
    let timer: number | null = null;
    let backoff = 1000;
    const check = async () => {
      const result = await probeSessionIdentity();
      if (cancelled) return;
      if (result.status === "unavailable") {
        setAuthReady(false);
        timer = window.setTimeout(check, backoff);
        backoff = Math.min(backoff * 2, 5000);
        return;
      }
      if (result.status === "unauthorized") {
        clearLegacyAuthMarkers(localStorage);
        // Clear transient history and attachments before a new login can
        // hydrate the cache. Account-scoped bookmarks survive reauthentication.
        try { await import("./cache").then((module) => module.clearCache()); }
        catch { /* best-effort local cleanup */ }
        if (cancelled) return;
      }
      setPinAccount(result.status === "authenticated" ? result.username : undefined);
      setAuthed(result.status === "authenticated");
      setAuthReady(true);
    };
    void check();
    return () => {
      cancelled = true;
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [authCheck]);

  useEffect(() => {
    if (!authed) {
      setRemoteDevices([]);
      setDevicesLoadState("idle");
      return;
    }
    setDevicesLoadState("loading");
    let cancelled = false;
    const refreshDevices = async (): Promise<RemoteDevice[] | null> => {
      const controller = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), 5000);
      try {
        const response = await fetch("/api/devices", {
          credentials: "same-origin", cache: "no-store", signal: controller.signal,
        });
        const payload = response.ok ? await response.json() : null;
        if (!payload || !Array.isArray(payload.devices)) {
          if (!cancelled) setDevicesLoadState("error");
          return null;
        }
        const validDevices: RemoteDevice[] = (payload.devices as unknown[]).filter((value: unknown): value is RemoteDevice => {
          if (!value || typeof value !== "object") return false;
          const item = value as Partial<RemoteDevice>;
          return typeof item.machine_id === "string"
            && /^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$/.test(item.machine_id)
            && typeof item.label === "string" && typeof item.online === "boolean";
        });
        // An in-flight notification verification still owns this fresh HTTP
        // result when a WebSocket/machine transition replaces the poll effect.
        if (cancelled) return validDevices;
        const available = validDevices.map((device) => device.machine_id);
        deviceViewsRef.current.retainMachines(available);
        const selected = available.includes(machineId) ? machineId : available[0];
        if (selected && (!discoveredDevicesRef.current || selected !== machineId)) {
          discoveredDevicesRef.current = true;
          if (!sessionNavigationTargetRef.current) openRememberedDevice(selected);
          else if (selected !== machineId) setMachineId(selected);
        }
        setRemoteDevices(validDevices);
        setDevicesLoadState("ready");
        setDevicePairing(payload.pairing ?? { enabled: false, expires_at: null });
        return validDevices;
      } catch {
        if (!cancelled) setDevicesLoadState("error");
        return null;
      } finally {
        window.clearTimeout(timeout);
      }
    };
    refreshDevicesRef.current = refreshDevices;
    void refreshDevices();
    const timer = window.setInterval(() => void refreshDevices(), 15000);
    return () => {
      cancelled = true;
      refreshDevicesRef.current = null;
      window.clearInterval(timer);
    };
  }, [authed, machineId, openRememberedDevice, state.connState, state.wrapperOnline]);

  useEffect(() => {
    const target = sessionNavigationTarget;
    if (!target || !authed) return;
    let cancelled = false;
    const verify = async () => {
      // A click validates its own device snapshot. A failed earlier poll, or a
      // later background poll, cannot decide this navigation's authorization.
      for (const delay of [0, 300, 1000]) {
        if (delay) await new Promise(resolve => window.setTimeout(resolve, delay));
        if (cancelled) return;
        const devices = await refreshDevicesRef.current?.();
        if (cancelled) return;
        if (devices) {
          setNotificationDevices({
            target, ids: devices.map(device => device.machine_id), status: "ready",
          });
          return;
        }
      }
      setNotificationDevices({ target, ids: [], status: "error" });
    };
    void verify();
    return () => { cancelled = true; };
  }, [authed, sessionNavigationTarget]);

  useEffect(() => {
    const onMessage = (event: MessageEvent | CustomEvent) => {
      if (event instanceof CustomEvent) {
        if (!hasHarmonyPush()) return;
        event = { data: { type: "cc-remote-notification", route: event.detail } } as MessageEvent;
      }
      if (event.data?.type !== "cc-remote-notification") return;
      const target = parseNotificationRoute(event.data.route);
      if (!target) return;
      if (!notificationClicksRef.current.take(target, event.data.notification_id)) return;
      const pending = pendingNotificationTargetRef.current;
      if (pending && encodeNotificationRoute(pending) === encodeNotificationRoute(target)) return;
      setPinJump(null);
      setPinnedPanel(null);
      pendingNotificationTargetRef.current = target;
      notificationListRequestRef.current = null;
      notificationOriginRef.current = null;
      try { storeNotificationTarget(sessionStorage, target); }
      catch { /* retain the in-memory route below */ }
      setPendingNotificationTarget(target);
    };
    const onNative = () => {
      if (!hasHarmonyPush() || !window.ccRemoteHarmonyNotification) return;
      onMessage(new CustomEvent("cc-remote-harmony-notification", {
        detail: window.ccRemoteHarmonyNotification,
      }));
      delete window.ccRemoteHarmonyNotification;
    };
    window.addEventListener("cc-remote-harmony-notification", onNative);
    window.addEventListener("cc-remote-harmony-ready", onNative);
    onNative();
    navigator.serviceWorker?.addEventListener("message", onMessage);
    return () => {
      window.removeEventListener("cc-remote-harmony-notification", onNative);
      window.removeEventListener("cc-remote-harmony-ready", onNative);
      navigator.serviceWorker?.removeEventListener("message", onMessage);
    };
  }, []);

  useEffect(() => pushCoordinatorRef.current?.subscribe(setPushBinding), []);

  useEffect(() => {
    if (changingNotificationModeRef.current) return;
    const enabled = notificationMode !== "off"
      && (harmonyPush.available ? harmonyPush.granted
        : typeof Notification !== "undefined" && Notification.permission === "granted");
    if (authed && enabled && devicesLoadState !== "ready") return;
    const machineIds = JSON.parse(notificationMachineIdsKey) as string[];
    const refreshNative = harmonyPush.available && authed
      && harmonyBindingRevisionRef.current !== harmonyPush.revision;
    harmonyBindingRevisionRef.current = authed && harmonyPush.available ? harmonyPush.revision : null;
    void pushCoordinatorRef.current?.setTarget(
      authed && enabled && machineIds.length
        ? { machineIds, mode: notificationMode }
        : null,
      // Reconcile native bindings after reload/foreground, including stored Off.
      refreshNative,
    );
  }, [authed, devicesLoadState, notificationMachineIdsKey, notificationMode,
    harmonyPush.available, harmonyPush.granted, harmonyPush.revision, notificationBindingRevision]);

  useEffect(() => {
    try {
      sessionStorage.setItem(
        BTW_PANEL_SCOPES_KEY, JSON.stringify(btwExpanded && btwPanelKey
          ? setBtwPanelScope(btwPanelScopes, btwPanelKey, true) : btwPanelScopes));
    } catch { /* storage is best-effort in private browsing */ }
  }, [btwPanelScopes, btwExpanded, btwPanelKey]);
  const toggleTheme = () => selectTheme(theme === "dark" ? "light" : "dark");

  // `engine` selects the backend (Claude Code / Codex): the whole UI re-skins via
  // data-engine, and the sidebar re-lists that engine's own sessions.
  const engineRef = useRef(engine);
  engineRef.current = engine;
  const spaceRef = useRef(space);
  spaceRef.current = space;
  const historyPageScopeFor = useCallback((
    sid: string,
    revision: string,
    fallbackEngine: Engine = engineRef.current,
    fallbackSpace: Space = spaceRef.current,
  ): HistoryPageCacheScope => {
    const listed = stateRef.current.sessions.find(
      (session) => session.session_id === sid)
      ?? Object.values(historySessionListsRef.current)
        .flat()
        .find((session) => session.session_id === sid);
    const scope: HistoryPageCacheScope = {
      machineId,
      engine: listed?.engine === "codex" || listed?.engine === "claude" || listed?.engine === "dsh" || listed?.engine === "antigravity"
        ? listed.engine : fallbackEngine,
      space: listed?.space === "work" || listed?.space === "code"
        ? listed.space : fallbackSpace,
      sid,
      revision,
    };
    historyPageScopesRef.current.set(historyPageCacheScopeKey(scope), scope);
    return scope;
  }, [machineId]);
  const invalidateHistoryPageScopes = useCallback((sid: string) => {
    deviceViewsRef.current.invalidateSession(machineId, sid);
    historyPrefetchRef.current?.clear();
    const scopes = new Map<string, HistoryPageCacheSessionScope>();
    for (const scope of historyPageScopesRef.current.values()) {
      if (scope.machineId !== machineId || scope.sid !== sid) continue;
      const sessionScope: HistoryPageCacheSessionScope = {
        machineId: scope.machineId,
        engine: scope.engine,
        space: scope.space,
        sid: scope.sid,
      };
      scopes.set(JSON.stringify(sessionScope), sessionScope);
    }
    for (const [surfaceKey, sessions] of Object.entries(
      historySessionListsRef.current)) {
      if (!sessions.some((session) => session.session_id === sid)) continue;
      const [listedSpace, listedEngine] = surfaceKey.split(":");
      if ((listedEngine !== "claude" && listedEngine !== "codex")
          || (listedSpace !== "code" && listedSpace !== "work")) continue;
      const sessionScope: HistoryPageCacheSessionScope = {
        machineId,
        engine: listedEngine,
        space: listedSpace,
        sid,
      };
      scopes.set(JSON.stringify(sessionScope), sessionScope);
    }
    if (stateRef.current.focusedSid === sid) {
      const sessionScope: HistoryPageCacheSessionScope = {
        machineId,
        engine: engineRef.current,
        space: spaceRef.current,
        sid,
      };
      scopes.set(JSON.stringify(sessionScope), sessionScope);
    }
    for (const scope of scopes.values()) {
      void historyPageCacheRef.current.invalidateScope(scope);
    }
    for (const [key, scope] of historyPageScopesRef.current) {
      if (scope.machineId === machineId && scope.sid === sid) {
        historyPageScopesRef.current.delete(key);
      }
    }
  }, [machineId]);
  // The first page can arrive before React commits begin_history_browse.
  // Keep its base only across that gap, for both warm and wire responses.
  const openingBrowse = useRef<CreateHistoryBrowseInput | null>(null);
  useLayoutEffect(() => {
    openingBrowse.current = null;
  }, [state.historyBrowse, state.focusedSid, activeScopeKey]);
  const installBrowseHistoryPage = useCallback((
    history: History,
    waiters: readonly HistoryBrowseRequestContext[],
  ) => {
    const turns = summaryHistoryTurns(history);
    if (!history.before || !turns) return;
    for (const waiter of waiters) {
      const opening = openingBrowse.current;
      const browse = stateRef.current.historyBrowse ?? (opening?.viewId === waiter.viewId
        ? createHistoryBrowse(opening).projection : null);
      if (!browse
          || stateRef.current.focusedSid !== history.session_id
          || browse.sid !== history.session_id
          || browse.scopeKey !== waiter.scopeKey
          || browse.revision !== history.revision
          || browse.viewId !== waiter.viewId
          || browse.windowEpoch !== waiter.windowEpoch
          || browse.olderCursor !== waiter.pendingBefore
          || waiter.pendingBefore !== history.before
          || (history.generation != null
            && browse.generation !== history.generation)) continue;
      const scope = historyPageScopesRef.current.get(waiter.scopeKey);
      if (!scope) continue;
      const page: HistoryBrowsePage = {
        pageKey: historyPageKey(history.before),
        turns,
        hasOlder: history.has_more,
        olderCursor: history.oldest_id
          ?? (turns[0] ? canonicalTurnId(turns[0]) : null),
        hasNewer: !!waiter.sourcePageKey,
        newerPageKey: waiter.sourcePageKey,
        isLatest: false,
      };
      const protectedTurnIds = protectedHistoryTurnIds(
        waiter.anchorTurnId,
        textSelectionGuardRef.current,
        {
          sid: history.session_id,
          revision: history.revision,
          viewId: waiter.viewId,
          scopeKey: waiter.scopeKey,
        },
      );
      const mutation = prependOlderPage(browse, page, {
        expectedScopeKey: waiter.scopeKey,
        expectedViewId: waiter.viewId,
        expectedWindowEpoch: waiter.windowEpoch,
        expectedOlderCursor: waiter.pendingBefore,
        protectedTurnIds,
      });
      if (mutation.projection === browse) continue;
      // Paint the received page immediately. Page-cache writes are best-effort
      // acceleration and must never hold the visible history response behind
      // IndexedDB quota/LRU work. A later cache miss keeps this readable window
      // mounted and degrades the downward affordance to "return to latest".
      void historyPageCacheRef.current.putPage(scope, page);
      for (const evicted of mutation.evictedPages) {
        void historyPageCacheRef.current.putPage(scope, evicted);
      }
      dispatch({
        type: "install_history_browse_page",
        sid: history.session_id,
        scopeKey: waiter.scopeKey,
        revision: history.revision,
        generation: history.generation,
        viewId: waiter.viewId,
        windowEpoch: waiter.windowEpoch,
        before: waiter.pendingBefore,
        page,
        protectedTurnIds,
        prepared: {
          from: browse,
          to: mutation.projection,
        },
      });
    }
  }, []);
  useLayoutEffect(() => {
    document.documentElement.setAttribute("data-space", space);
  }, [space]);
  useEffect(() => {
    localStorage.setItem(ENGINE_KEY, engine);
    wsRef.current?.setSurface(engine, space);
    wsRef.current?.sendListSessions(engine, space);
    if (space === "work") wsRef.current?.sendGetWorkDashboard(engine);
  }, [engine, space]);
  useEffect(() => {
    localStorage.setItem(LEGACY_SPACE_KEY, space);
    spacesByEngineRef.current = rememberEngineSpace(
      spacesByEngineRef.current, engine, space);
    localStorage.setItem(ENGINE_SPACES_KEY, JSON.stringify(spacesByEngineRef.current));
  }, [engine, space]);
  useEffect(() => {
    if (newChatCwd === null || state.connState !== "connected"
        || !state.wrapperOnline || newChatProfileMissing || geminiSetup) return;
    const request = newChatCatalogRequest(
      engine, space, newChatCwd,
      newChatCodexProfileId, newChatClaudeProfileId);
    if (!request) return;
    wsRef.current?.sendGetModels(
      request.engine, request.cwd,
      request.codexProfileId, request.claudeProfileId, undefined, newChatAntigravityModel, newChatGeminiProfileId);
  }, [
    engine,
    geminiSetup,
    newChatAntigravityModel,
    newChatGeminiProfileId,
    newChatProfileMissing,
    newChatCwd,
    newChatClaudeProfileId,
    newChatCodexProfileId,
    space,
    state.connState,
    state.wrapperOnline,
  ]);
  useEffect(() => {
    if (!state.newChat) return;
    const reconciled = reconcileNewChatSelection(
      engine,
      state.newChat.model,
      state.newChat.effort,
      newChatCatalog,
      newChatDefaults.model,
      state.newChat.modelSource,
    );
    if (reconciled.model === state.newChat.model
        && reconciled.effort === state.newChat.effort) return;
    dispatch({ type: "set_new_chat_selection", ...reconciled });
  }, [
    engine,
    newChatCatalog,
    newChatDefaults.model,
    state.newChat,
  ]);
  useEffect(() => {
    if (state.newChat || state.connState !== "connected" || !state.wrapperOnline
        || (focusedEngine === "antigravity" && !focusedSid)) return;
    wsRef.current?.sendGetModels(
      focusedEngine,
      focusedEngine === "claude" && space === "code" ? capabilityCwd : undefined,
      focusedCodexProfileId,
      focusedClaudeProfileId,
      focusedEngine === "codex" || focusedEngine === "antigravity" ? focusedSid : undefined);
  }, [
    capabilityCwd,
    focusedSid,
    focusedAccountProfileId,
    focusedClaudeProfileId,
    focusedCodexProfileId,
    focusedEngine,
    space,
    state.connState,
    state.newChat,
    state.wrapperOnline,
  ]);
  useEffect(() => {
    // TurnDetail has no request id. Any view navigation revokes the frozen
    // runtime/browse target so a delayed response cannot cross sessions.
    clearHistoryDetailRequests();
  }, [
    clearHistoryDetailRequests,
    machineId, engine, space, focusedSid, state.newChat,
  ]);
  const rememberSurfaceFocus = useCallback((
    currentEngine: Engine,
    currentSpace: Space,
  ) => {
    if (focusedSid && !state.newChat) {
      deviceViewsRef.current.remember(
        machineId, currentEngine, currentSpace, stateRef.current);
      lastFocusBySurfaceRef.current[
        sessionScopeKey(machineId, currentEngine, currentSpace)
      ] = focusedSid;
    }
  }, [focusedSid, machineId, state.newChat]);

  const prepareSurfaceSwitch = useCallback((
    nextEngine: Engine,
    nextSpace: Space,
    preserveAuthority = false,
  ) => {
    clearForkFocusLease(false);
    rememberSurfaceFocus(engine, space);
    const departingSurface = sessionScopeKey(machineId, engine, space);
    const panelViews = panelViewsBySurfaceRef.current;
    panelViews.delete(departingSurface);
    panelViews.set(departingSurface, { rightView, fileBrowser, sessionArtifacts });
    while (panelViews.size > 8) panelViews.delete(panelViews.keys().next().value!);
    const restoredPanel = panelViews.get(sessionScopeKey(machineId, nextEngine, nextSpace));
    setRightView(restoredPanel?.rightView ?? "diff");
    setFileBrowser(restoredPanel?.fileBrowser ?? null);
    setSessionArtifacts(restoredPanel?.sessionArtifacts ?? null);
    const surfaceKey = `${nextSpace}:${nextEngine}`;
    const focusScopeKey = sessionScopeKey(
      machineId, nextEngine, nextSpace);
    if (!preserveAuthority) {
      authoritativeSurfaceListsRef.current.delete(surfaceKey);
    }
    const cachedSessions = sessionListsBySurfaceRef.current[surfaceKey] ?? [];
    dispatch({
      type: "restore_session_list",
      sessions: cachedSessions,
    });
    const remembered = lastFocusBySurfaceRef.current[focusScopeKey];
    const immediate = preserveAuthority
      ? null : selectSurfaceSession(cachedSessions, remembered);
    preferredSurfaceFocusRef.current = preserveAuthority
      ? null
      : remembered ? { key: focusScopeKey, sid: remembered } : null;
    didInitFocusRef.current = preserveAuthority;
    const ws = wsRef.current;
    ws?.setSurface(nextEngine, nextSpace);
    if (immediate) {
      // The cached list is scoped to this machine+engine+space. Paint its exact
      // remembered row synchronously; the accepted list still validates it and
      // clears/falls back if another client deleted it meanwhile.
      dispatch({ type: "exit_new_chat" });
      dispatch({ type: "focus_session", sid: immediate.session_id });
      ws?.setFocusedSid(immediate.session_id, nextEngine, nextSpace);
      resumeListedSession(immediate, nextEngine, nextSpace, ws);
      if (nextSpace === "work") {
        ws?.sendGetWorkArtifacts(nextEngine, immediate.session_id);
      }
      setRestoringSurfaceScope(null);
    } else {
      // Do not expose a sendable home-directory draft while the target
      // catalog is still unknown. The accepted list either restores a session
      // or, only after confirming it is empty, creates the scoped default
      // draft in the initial-focus effect below.
      ws?.setFocusedSid(null);
      dispatch({ type: "exit_new_chat" });
      setRestoringSurfaceScope(focusScopeKey);
    }
    setNewChatAutoFocus(false);
  }, [
    clearForkFocusLease,
    engine,
    machineId,
    rememberSurfaceFocus,
    rightView,
    fileBrowser,
    sessionArtifacts,
    resumeListedSession,
    space,
  ]);

  const focusListedSession = useCallback((selected: SessionInfo) => {
    const selectedEngine: Engine = selected.engine === "codex"
      || selected.engine === "claude" || selected.engine === "dsh" || selected.engine === "antigravity"
      ? selected.engine : engineRef.current;
    const selectedSpace: Space = selected.space === "work"
      || selected.space === "code"
      ? selected.space : spaceRef.current;
    const id = selected.session_id;
    const focusScopeKey = sessionScopeKey(
      machineId, selectedEngine, selectedSpace);
    // The click is newer than any surface-restore intent already in flight.
    // Claim the target synchronously because a SessionList can arrive before
    // React commits the focus_session dispatch below.
    didInitFocusRef.current = true;
    preferredSurfaceFocusRef.current = null;
    lastFocusBySurfaceRef.current[focusScopeKey] = id;
    if (forkFocusLeaseRef.current?.childSessionId !== id) {
      clearForkFocusLease(false);
    }
    pendingCreateRef.current = null;
    setCreateError(null);
    setStatusOpenSid(null);
    setUsageActivityOpen(false);
    setWorkArtifactsOpen(false);
    dispatch({ type: "exit_new_chat" });
    dispatch({ type: "focus_session", sid: id });
    setRestoringSurfaceScope(null);
    wsRef.current?.setFocusedSid(id, selectedEngine, selectedSpace);
    resumeListedSession(selected, selectedEngine, selectedSpace);
    if (selectedSpace === "work") {
      wsRef.current?.sendGetWorkArtifacts(selectedEngine, id);
    }
    if (isMobile()) setSidebarOpen(false);
  }, [clearForkFocusLease, machineId, resumeListedSession, setSidebarOpen]);

  const notifiedBtwSid = pendingNotificationTarget?.btw_sid;
  const revealNotifiedBtw = useEffectEvent((sid: string) => {
    // Only reveal a chat in the current owner's catalog. A stale click must
    // never enter the empty-panel path which creates a new side chat.
    if (btwOpening || archivedBrowse || !activeBtwGroup?.chats.some(
      chat => chat.sid === sid && chat.engine === engine)) return;
    if (openBtw()) selectBtw(sid);
  });
  useEffect(() => {
    const target = sessionNavigationTarget;
    if (!target || !authed) return;
    if (pinNavigationTarget && engine !== pinNavigationTarget.engine) {
      cancelPendingNotificationTarget();
      return;
    }
    const surfaceKey = `${target.space}:${target.engine}`;
    if (notificationOriginRef.current === null) {
      notificationOriginRef.current = {
        machineId,
        engine,
        space,
        sid: state.focusedSid,
      };
      // A cached/preloaded catalog is paint-only here. Resolve every click
      // against a list requested after that click so a deleted or revoked
      // target cannot move focus.
      authoritativeSurfaceListsRef.current.delete(surfaceKey);
      notificationListRequestRef.current = null;
    }
    const navigation = resolveNotificationNavigation({
      target,
      origin: notificationOriginRef.current,
      deviceState: notificationDevices?.target === target
        ? notificationDevices.status : "loading",
      authorizedMachineIds: notificationDevices?.target === target
        ? notificationDevices.ids : [],
      machineId,
      engine,
      space,
      authoritativeSessions: authoritativeSurfaceListsRef.current.has(surfaceKey)
        ? sessionListsBySurfaceRef.current[surfaceKey] ?? []
        : null,
    });
    if (navigation.kind === "wait") return;
    if (navigation.kind === "fail") {
      if (!pinNavigationTarget) notificationClicksRef.current.forget(target);
      const detail = pinNavigationTarget ? (navigation.reason === "devices_unavailable"
        ? "暂时无法确认来源设备，请重试。" : "来源会话或设备不可用，仍可查看已保存的问答。")
        : navigation.reason === "devices_unavailable"
        ? "无法验证通知对应的设备，当前会话没有切换。"
        : navigation.reason === "device_missing"
          ? "通知对应的设备不存在或当前账号无权访问。"
          : "通知对应的会话已删除或不属于当前设备。";
      if (pinNavigationTarget) {
        setPinNotice(detail);
        setPinJump(null);
      }
      if (navigation.restore) {
        const origin = navigation.restore;
        if (!pinNavigationTarget) pendingNotificationErrorRef.current = detail;
        setPendingNotificationTarget(null);
        notificationListRequestRef.current = null;
        notificationOriginRef.current = null;
        try { sessionStorage.removeItem(NOTIFICATION_TARGET_KEY); }
        catch { /* best-effort stale route cleanup */ }
        preferredSurfaceFocusRef.current = origin.sid
          ? {
              key: sessionScopeKey(
                origin.machineId, origin.engine, origin.space),
              sid: origin.sid,
            }
          : null;
        didInitFocusRef.current = false;
        setRestoringSurfaceScope(null);
        setEngine(origin.engine);
        setSpace(origin.space);
        setMachineId(origin.machineId);
      } else {
        if (!pinNavigationTarget) dispatch({ type: "command_error", detail });
        cancelPendingNotificationTarget();
      }
      return;
    }
    if (navigation.kind === "switch_machine") {
      setMachineId(navigation.machineId);
      return;
    }
    if (navigation.kind === "request_list") {
      const ws = wsRef.current;
      if (!ws) return;
      const requestKey = `${machineId}:${surfaceKey}`;
      if (notificationListRequestRef.current !== requestKey) {
        if (ws.sendListSessions(navigation.engine, navigation.space)) {
          notificationListRequestRef.current = requestKey;
        }
      }
      return;
    }
    if (navigation.kind === "switch_surface") {
      pendingCreateRef.current = null;
      setCreateError(null);
      prepareSurfaceSwitch(navigation.engine, navigation.space, true);
      setEngine(navigation.engine);
      setSpace(navigation.space);
      return;
    }
    const alreadyFocused = didInitFocusRef.current
      && state.focusedSid === navigation.session.session_id && !state.newChat;
    didInitFocusRef.current = true;
    if (!alreadyFocused) {
      focusListedSession(navigation.session);
    }
    if (notifiedBtwSid && navigation.session.tag !== "archived") {
      if (visibleParentSid !== target.session_id) return;
      if (!state.btwCatalogReady || (engine === "dsh" && !btwPanelKey && !dshSidechatProblem)) {
        // The parent is already open. Don't keep navigation pending if an
        // older Wrapper omits the catalog or a DSH capability read fails.
        const timer = window.setTimeout(() => cancelPendingNotificationTarget(), 5000);
        return () => window.clearTimeout(timer);
      }
      revealNotifiedBtw(notifiedBtwSid);
    }
    if (pinNavigationTarget) {
      setPinJump(current => current?.pin.source === target ? { ...current, navigating: false } : current);
    }
    cancelPendingNotificationTarget(!!pinNavigationTarget);
  }, [
    authed,
    cancelPendingNotificationTarget,
    engine,
    focusListedSession,
    machineId,
    notificationListRevision,
    notificationDevices,
    notifiedBtwSid,
    state.btwCatalogReady,
    visibleParentSid,
    btwPanelKey,
    dshSidechatProblem,
    pinNavigationTarget,
    prepareSurfaceSwitch,
    sessionNavigationTarget,
    space,
    state.focusedSid,
    state.newChat,
  ]);

  // Engine and Work/Code switches are navigation. Each surface restores the
  // session that was last open there instead of silently starting a new one.
  const toggleEngine = useCallback((nextEngine: Engine) => {
    if (nextEngine === engine || !confirmArtifactDiscard()) return;
    cancelPendingNotificationTarget();
    const nextSpace = spacesByEngineRef.current[nextEngine];
    pendingCreateRef.current = null;
    setCreateError(null);
    setStatusOpenSid(null);
    setUsageActivityOpen(false);
    setWorkArtifactsOpen(false);
    setWorkProjectId(null);
    prepareSurfaceSwitch(nextEngine, nextSpace);
    engineRef.current = nextEngine;
    spaceRef.current = nextSpace;
    setEngine(nextEngine);
    setSpace(nextSpace);
    if (isMobile()) setSidebarOpen(false);
  }, [engine, confirmArtifactDiscard, cancelPendingNotificationTarget,
    prepareSurfaceSwitch, setSidebarOpen]);

  const switchSpace = (next: Space) => {
    if ((isCodeOnlyEngine(engine) && next !== "code") || next === space || !confirmArtifactDiscard()) return;
    cancelPendingNotificationTarget();
    pendingCreateRef.current = null;
    setCreateError(null);
    setStatusOpenSid(null);
    setForkWorktreeSession(null);
    setForkWorktreeError(null);
    setWorkArtifactsOpen(false);
    prepareSurfaceSwitch(engine, next);
    spaceRef.current = next;
    setSpace(next);
  };

  // WebSocket lifecycle
  useEffect(() => {
    if (!authed || !hasSelectedDevice) return;
    const historyRequests = historyRequestsRef.current;
    const turnFileRequests = turnFileRequestsRef.current;
    const contextRequestLaunches = contextRequestLaunchesRef.current;
    const pendingClaudeTurnReads = pendingClaudeTurnReadsRef.current;
    const contextDeferredRetryAttempts =
      contextDeferredRetryAttemptsRef.current;
    const lifecycleEpoch = ++wsLifecycleEpochRef.current;
    setPermissionProfileRequests((current) =>
      Object.keys(current).length ? {} : current);
    didInitFocusRef.current = false;  // re-arm initial-focus for this connection lifecycle
    authoritativeSurfaceListsRef.current.delete(`${spaceRef.current}:${engineRef.current}`);

    let cancelled = false;
    let effectWs: RelayWs | null = null;
    const acceptsLifecycle = () => !cancelled
      && wsLifecycleEpochRef.current === lifecycleEpoch;
    const deferredContextRetryTimers = new Set<string>();
    const scheduleDeferredClaudeContextRefresh = (
      sid: string,
      engineHint?: Engine,
      afterBusy = false,
    ) => {
      if (engineHint && engineHint !== "claude") return;
      let delayMs = 0;
      if (afterBusy) {
        const attempt = contextDeferredRetryAttempts.get(sid) ?? 0;
        const delays = [100, 300, 750] as const;
        if (attempt >= delays.length) return;
        contextDeferredRetryAttempts.set(sid, attempt + 1);
        delayMs = delays[attempt];
      } else {
        // A real idle boundary starts a fresh bounded catch-up window.
        contextDeferredRetryAttempts.delete(sid);
      }
      if (deferredContextRetryTimers.has(sid)) return;
      deferredContextRetryTimers.add(sid);
      window.setTimeout(() => {
        deferredContextRetryTimers.delete(sid);
        if (!acceptsLifecycle()) return;
        const current = stateRef.current;
        const runtime = current.runtimes[sid];
        if (!runtime?.contextRefreshDeferred
            || runtime.contextRequestId
            || runtime.state !== "idle") return;
        const session = current.sessions.find(
          (candidate) => candidate.session_id === sid);
        const eventEngine = engineHint
          ?? session?.engine
          ?? (current.focusedSid === sid ? engineRef.current : undefined);
        if (eventEngine !== "claude") return;
        sendContextRequestTo(sid, true, effectWs);
      }, delayMs);
    };
    goalRecoveryRequestsRef.current.clear();
    goalRequestScopeByIdRef.current.clear();
    const recoverableReads = new RecoverableReadCoordinator(
      (callback, delayMs) => window.setTimeout(callback, delayMs),
      (timer) => window.clearTimeout(timer),
    );
    // RelayWs restores focus itself on both socket and Wrapper reconnects.
    // A previously warm fork may now have to replay on a fresh service.
    function deferRecoveredForkHistory(generation?: string | null) {
      const current = stateRef.current;
      const sid = current.focusedSid;
      const session = current.sessions.find(row => row.session_id === sid);
      const fork = session?.engine === "antigravity" && session.forked_from_id;
      // Keep the generation so an unanswered read on the old Wrapper can't
      // suppress the first read on the new one.
      forkHistoryAfterFocus.current = sid && session?.tag !== "archived"
        && (fork || forkHistoryAfterFocus.current?.sid === sid) ? { sid, generation } : null;
    }
    // A snapshot announces a session (cc_session_id/state/cwd). We do NOT reset
    // the cursor here anymore — cursors are seeded from the IndexedDB cache before
    // connecting, so hello asks the wrapper only for the DELTA instead of a full
    // history replay of every resident session (that flood wedged reconnect).
    function handleSnapshot(e: Snapshot, ownership?: EventOwnership) {
      dispatch({ type: "event", event: e, ownership });
      const sid = e.sid ?? e.cc_session_id;
      if (sid && e.state === "idle") {
        // A replacement Wrapper normally restores a resident session with a
        // Snapshot rather than another direct State(idle). Preserve an explicit
        // refresh intent across that generation boundary instead of leaving the
        // popover waiting forever.
        scheduleDeferredClaudeContextRefresh(sid, ownership?.engine);
      }
    }

    (async () => {
      let seeded = { cursors: {} as Record<string, number>,
        generations: {} as Record<string, string>,
        controls: {} as Record<string, SessionControl> };
      // Install recovery copies before Hello so even the first replayed echo
      // can settle one. They are deliberately never seeded into the outbox.
      const restored = queryRecovery.restore().catch(() => {
        if (!cancelled) dispatch({ type: "command_error", detail: "暂时无法读取本机待确认的消息。" });
      });
      try { seeded = await import("./cache").then((m) => m.loadAllReplayState(machineId)); } catch { /* best-effort */ }
      await restored;
      if (cancelled) return;
      const ws = new RelayWs({
        onReloadRequired: webUpdate.check,
        onMaintenance: () => {
          if (acceptsLifecycle()) appUpdatesRef.current.observeMaintenance();
        },
        onEvent: (msg, ownership) => {
          if (!acceptsLifecycle()) return;
          if (msg.type === "resource_profile") {
            const accepted = resourceListener.current?.(msg);
            if (!msg.request_id || accepted || msg.request_id === searchModeRequest.current?.id) {
              finishSearchMode(msg.mode ?? null);
            }
            return;
          }
          if (msg.type === "error" && msg.code === "search_disabled") {
            finishSearchMode("low_memory");
            return;
          }
          if (msg.type === "error" && msg.request_id?.startsWith("search-mode-")) {
            if (msg.request_id === searchModeRequest.current?.id) finishSearchMode(null);
            return;
          }
          if (msg.type === "error" && msg.request_id && resourceListener.current?.({
            type: "resource_profile", v: msg.v, ts: msg.ts, request_id: msg.request_id, error: msg.message,
          })) return;
          queryRecovery.observe(msg);
          if (msg.type === "turn_navigation") {
            turnNavigationFrames.current.get(msg.request_id)?.(msg);
            return;
          }
          if (msg.type === "error" && msg.request_id && turnNavigationFrames.current.has(msg.request_id)) {
            turnNavigationFrames.current.get(msg.request_id)?.(null);
            return;
          }
          if (acceptGeminiQuota(ws, msg)) return;
          if (msg.type === "antigravity_auth_result") {
            setGeminiLogin(current => current?.device === machineId && current.request === msg.request_id
              ? { ...current, request: null, methods: msg.methods, signedIn: msg.signed_in, error: msg.error }
              : current);
            if (msg.signed_in) {
              resetGeminiQuota();
              if (engineRef.current === "antigravity") {
                requestGeminiQuota(ws);
                const { newChat, focusedSid } = stateRef.current;
                if (newChat) {
                  ws.sendGetModels("antigravity", newChat.cwd, undefined, undefined, undefined, newChat.model, newChat.antigravityProfileId);
                } else if (focusedSid?.startsWith("agy@")) {
                  ws.sendGetModels("antigravity", undefined, undefined, undefined, focusedSid);
                }
              }
            }
            return;
          }
          if (directoryListenerRef.current?.(msg)) return;
          rewind.onEventRef.current(msg);
          if (turnFileRequestsRef.current.accept(msg)) return;
          if (goalApiRef.current?.accept(msg)) return;
          if (dshApi.accept(msg)) return;
          const freshBtwCompletion = msg.type !== "turn_end"
            || !msg.sid?.startsWith("btw-")
            || btwCompletionsRef.current.take(machineId, msg.sid, msg);
          const settlesContextRequest = !!(
            (msg.type === "context_report"
                || (msg.type === "error" && msg.code !== "wrapper_offline"))
              && msg.sid
              && msg.request_id
              && (
                contextRequestLaunchesRef.current.get(msg.sid)
                  === msg.request_id
                || stateRef.current.runtimes[msg.sid]?.contextRequestId
                  === msg.request_id
              )
          );
          if (settlesContextRequest && msg.sid) {
            contextRequestLaunchesRef.current.delete(msg.sid);
            if (msg.type !== "error" || msg.code !== "busy") {
              contextDeferredRetryAttempts.delete(msg.sid);
            }
          }
          if (msg.type === "history_invalidated") {
            const session = stateRef.current.sessions.find(
              (candidate) => candidate.session_id === msg.session_id);
            const scoped = ownership ?? {
              machineId,
              engine: session?.engine ?? engineRef.current,
              space: session?.space ?? spaceRef.current,
            };
            planProgressCacheRef.current.clear({
              machineId: scoped.machineId,
              engine: scoped.engine,
              space: scoped.space,
              sid: msg.session_id,
            });
          } else if (msg.type === "session_rekey") {
            const session = stateRef.current.sessions.find(
              (candidate) => candidate.session_id === msg.old_key
                || candidate.session_id === msg.session_id);
            const scoped = ownership ?? {
              machineId,
              engine: session?.engine ?? engineRef.current,
              space: session?.space ?? spaceRef.current,
            };
            planProgressCacheRef.current.rekey({
              machineId: scoped.machineId,
              engine: scoped.engine,
              space: scoped.space,
            }, msg.old_key, msg.session_id);
          }
          // SessionList is a scoped response, not a broadcast catalog. Without
          // the exact request ownership it may belong to an older surface or
          // WebSocket generation and must not mutate any sidebar/focus cache.
          if (msg.type === "session_list" && !ownership) return;
          if (msg.type === "goal_state" && msg.sid) {
            const completedGoalRequest = msg.request_id
              ? goalRequestScopeByIdRef.current.get(msg.request_id)
              : undefined;
            if (msg.request_id) {
              goalRequestScopeByIdRef.current.delete(msg.request_id);
            }
            if (completedGoalRequest) {
              goalRecoveryRequestsRef.current.delete(
                `${lifecycleEpoch}\0${completedGoalRequest.scopeKey}`);
            }
            const key = goalUiScopeForEvent(msg.sid, ownership);
            if (key) {
              const localGoalIdentity = goalStableIdentity(msg.goal);
              const localPreference = goalUiPreferencesRef.current[key];
              const legacyDismissed = !!localGoalIdentity
                && localPreference?.hiddenGoal === localGoalIdentity;
              const authoritativeDismissed = msg.dismissed === true;
              const goalSessionArchived = stateRef.current.sessions.find(
                (session) => session.session_id === msg.sid,
              )?.tag === "archived";
              const migrationKey = msg.goal_id
                ? `${machineId}\0${msg.sid}\0${msg.goal_id}` : null;
              if (migrationKey && authoritativeDismissed) {
                goalDismissMigrationsRef.current.delete(migrationKey);
                for (const [requestId, pendingKey] of
                  goalDismissMigrationByRequestRef.current) {
                  if (pendingKey === migrationKey) {
                    goalDismissMigrationByRequestRef.current.delete(requestId);
                  }
                }
              } else if (migrationKey && legacyDismissed
                  && !goalSessionArchived
                  && !goalDismissMigrationsRef.current.has(migrationKey)) {
                const requestId = ws.sendDismissGoalTo(
                  msg.sid, msg.goal_id!);
                if (requestId) {
                  goalDismissMigrationsRef.current.add(migrationKey);
                  goalDismissMigrationByRequestRef.current.set(
                    requestId, migrationKey);
                }
              }
              const reconciled = reconcileGoalUiPreference(
                goalUiPreferencesRef.current,
                key,
                msg.goal,
                Date.now(),
                authoritativeDismissed,
              );
              persistGoalUiPreferences(reconciled.preferences);
              setGoalUiByScope((current) => {
                const previous = current[key] ?? {
                  revealed: false,
                  open: false,
                  loading: false,
                };
                return {
                  ...current,
                  [key]: {
                    revealed: reconciled.revealed,
                    open: previous.open,
                    loading: false,
                  },
                };
              });
              for (const [requestId, requestScope] of
                goalRequestScopeByIdRef.current) {
                if (requestScope.scopeKey === key) {
                  goalRequestScopeByIdRef.current.delete(requestId);
                }
              }
              recoverableReads.complete(["goal", key].join("\u0000"));
            }
          } else if (msg.type === "completion_state" && msg.sid
              && msg.unread !== true) {
            // Clear the page-local fallback as soon as the wrapper confirms an
            // acknowledgement for the same completion from any browser. A
            // delayed read receipt for an older completion cannot clear a
            // newer turn_end fallback.
            const authoritative = newestCompletionProjection(
              stateRef.current.runtimes[msg.sid]?.completion,
              {
                id: msg.completion_id ?? null,
                unread: msg.unread ?? false,
                revision: msg.revision ?? 0,
              },
            );
            setCompletionReceipts((receipts) => (
              acknowledgeMatchingCompletion(
                receipts, msg.sid!, authoritative,
                {
                  authoritativeSeq: msg.seq,
                  authoritativeGeneration: ws.generationFor(msg.sid!),
                })));
          } else if (msg.type === "session_list") {
            // A sleeping browser can miss the live acknowledgement and later
            // reconnect after the session was evicted. Its catalog row carries
            // the same durable receipt, so clear any older page-local fallback
            // instead of letting it reappear if the runtime is pruned.
            setCompletionReceipts((receipts) => {
              let next = receipts;
              for (const session of msg.sessions) {
                const catalog = catalogCompletionProjection(session);
                if (!catalog) continue;
                const authoritative = newestCompletionProjection(
                  stateRef.current.runtimes[session.session_id]?.completion,
                  catalog,
                );
                next = acknowledgeMatchingCompletion(
                  next, session.session_id, authoritative);
              }
              return next;
            });
          } else if (msg.type === "error" && msg.request_id) {
            const coordinator = skillCatalogRequestsRef.current;
            const failedSkills = msg.code === "wrapper_offline"
              ? null : coordinator?.fail(msg.request_id);
            if (failedSkills?.skillsOnly) {
              setSkillCatalogErrors(current => ({ ...current, [failedSkills.key]: true }));
            }
            if (failedSkills && failedSkills.key === capabilitiesScopeRef.current?.key
                && !coordinator?.hasPendingRead(failedSkills.key, false)
                && !coordinator?.hasPendingMutation(failedSkills.key)) {
              setCapabilitiesLoading(false);
            }
            // The DSH draft's setup notice owns this automatic catalog failure.
            if (msg.code === "dsh_not_configured" && failedSkills?.skillsOnly
                && failedSkills.engine === "dsh" && !failedSkills.sid) return;
            const failedMigration =
              goalDismissMigrationByRequestRef.current.get(msg.request_id);
            if (failedMigration && msg.code !== "wrapper_offline") {
              goalDismissMigrationByRequestRef.current.delete(msg.request_id);
              goalDismissMigrationsRef.current.delete(failedMigration);
            }
            const request = goalRequestScopeByIdRef.current.get(msg.request_id);
            if (request) {
              goalRequestScopeByIdRef.current.delete(msg.request_id);
              const { scopeKey: key, sid } = request;
              goalRecoveryRequestsRef.current.delete(
                `${lifecycleEpoch}\0${key}`);
              setGoalUiByScope((current) => {
                const previous = current[key];
                if (!previous) return {
                  ...current,
                  [key]: {
                    revealed: !!goalUiPreferencesRef.current[key]?.known,
                    open: false,
                    loading: false,
                  },
                };
                return {
                  ...current,
                  [key]: {
                    ...previous,
                    loading: false,
                  },
                };
              });
              recoverableReads.retry(["goal", key].join("\u0000"), () => {
                const current = stateRef.current;
                if (cancelled || current.focusedSid !== sid
                    || sessionControlHasOtherWriter(current.runtimes[sid]?.control)
                    || current.sessions.find(
                      (session) => session.session_id === sid,
                    )?.tag === "archived") return;
                const requestId = ws.sendGetGoalTo(sid);
                if (!requestId) return;
                goalRequestScopeByIdRef.current.set(
                  requestId, { scopeKey: key, sid });
                setGoalUiByScope((current) => ({
                  ...current,
                  [key]: {
                    ...(current[key] ?? {
                      revealed: true, open: false, loading: false,
                    }),
                    loading: true,
                  },
                }));
              });
              // This is a one-shot read repair, not a failed model/control
              // operation. The Goal chip owns its retry state; feeding the same
              // correlated Error into the reducer would also create a global
              // "操作未完成" banner on every transient refresh failure.
              return;
            }
          }
          if (msg.type === "session_rekey"
              && inlineImageAssetsRef.current.rekeySession(
                msg.old_key,
                msg.session_id,
              )) {
            bumpInlineImageRevision();
          }
          if (msg.type === "preview_authorization_required"
              && inlineImageAssetsRef.current.requireAuthorization(msg)) {
            bumpInlineImageRevision();
          }
          if (msg.type === "preview_authorization_result") {
            const retry =
              inlineImageAssetsRef.current.acceptAuthorizationResult(msg);
            if (retry !== false) {
              bumpInlineImageRevision();
              if (retry && !ws.sendGetPreviewAsset(
                retry.path,
                retry.previewId,
                retry.requestId,
                retry.sid,
              )) {
                inlineImageAssetsRef.current.cancel(retry.requestId);
                bumpInlineImageRevision();
              }
            }
          }
          if (msg.type === "preview_asset"
              && inlineImageAssetsRef.current.accept(msg)) {
            bumpInlineImageRevision();
          }
          if (msg.type === "history_image"
              && historyImageAssetsRef.current.accept(msg)) {
            bumpHistoryImageRevision();
            if (msg.error && msg.session_id === stateRef.current.focusedSid
                && msg.revision !== stateRef.current.runtimes[msg.session_id]?.historyRevision) {
              requestHistory(msg.session_id, undefined, HISTORY_INITIAL_PAGE);
            }
          }
          if (msg.type === "queued_query_detail") {
            setQueuedQueryEditor((current) => (
              current
              && current.sid === msg.sid
              && current.msgId === msg.msg_id
              && current.detailRequestId === msg.request_id
                ? {
                    ...current,
                    prompt: msg.prompt ?? null,
                    kind: msg.kind ?? null,
                    imageCount: msg.image_count,
                    fileCount: msg.file_count,
                    loading: false,
                    error: msg.error ?? null,
                    detailRequestId: null,
                  }
                : current
            ));
            return;
          }
          if (msg.type === "queued_query_updated") {
            setQueuedQueryEditor((current) => {
              if (!current
                  || current.sid !== msg.sid
                  || current.msgId !== msg.msg_id
                  || current.updateRequestId !== msg.request_id) {
                return current;
              }
              if (!msg.updated) {
                return {
                  ...current,
                  saving: false,
                  error: msg.error ?? "排队消息修改失败。",
                  updateRequestId: null,
                  pendingPrompt: null,
                };
              }
              const prompt = current.pendingPrompt ?? current.prompt ?? "";
              return {
                ...current,
                preview: prompt.slice(0, 512),
                prompt,
                saving: false,
                error: null,
                updateRequestId: null,
                pendingPrompt: null,
              };
            });
            return;
          }
          if (msg.type === "query_queue" && msg.sid) {
            setQueuedQueryEditor((current) => {
              if (!current || current.sid !== msg.sid) return current;
              return msg.items.some(
                (item) => item.msg_id === current.msgId) ? current : null;
            });
          }
          if (msg.type === "session_rekey") {
            setQueuedQueryEditor((current) => (
              current?.sid === msg.old_key
                ? { ...current, sid: msg.session_id }
                : current
            ));
          }
          if (msg.type === "turn_end" && msg.sid && !msg.result.is_error
              && freshBtwCompletion) {
            const current = stateRef.current;
            const btwOwner = Object.entries(current.btwByParentSid).find(
              ([, group]) => group.chats.some((chat) => chat.sid === msg.sid),
            );
            const isBtw = !!btwOwner;
            // A closed/stale fork can still drain one final terminal frame.
            // Without an owner it must not appear as a fake top-level session.
            if (!msg.sid.startsWith("btw-") || isBtw) {
              const parentSid = btwOwner?.[0] ?? msg.sid;
              const sameVisibleParent = !document.hidden
                && !current.newChat
                && current.focusedSid === parentSid;
              const isBtwPanelVisible = isBtw
                && sameVisibleParent
                && visibleBtwSidRef.current === msg.sid;
              const alreadySeen = isBtw
                ? isBtwPanelVisible : sameVisibleParent;
              // A Claude parent terminal may precede its child's start on
              // another stream. Only an announced success can create the
              // local fallback. Replays recover the shared receipt separately.
              const announced = isBtw || (ownership?.engine ?? engineRef.current) !== "claude"
                || !!msg.notification_context;
              if (!alreadySeen && announced) {
                setCompletionReceipts((receipts) => markCompletionUnread(
                  receipts,
                  parentSid,
                  msg.sid!,
                  isBtw ? "btw" : "main",
                  isBtw ? null
                    : msg.checkpoint_id ?? msg.turn_id ?? null,
                  isBtw ? null : msg.seq ?? null,
                  isBtw ? null : ws.generationFor(msg.sid!),
                ));
              }
            }
          }
          if ((msg.type === "user_msg" || msg.type === "turn_steered"
                || msg.type === "turn_end") && msg.sid) {
            const activityMs = Math.round(msg.ts * 1000);
            let changed = false;
            for (const [key, listed] of Object.entries(
              sessionListsBySurfaceRef.current)) {
              const updated = bumpSessionActivity(listed, msg.sid, activityMs);
              if (updated !== listed) {
                sessionListsBySurfaceRef.current[key] = updated;
                changed = true;
              }
            }
            if ((msg.type === "user_msg" || msg.type === "turn_steered")
                && changed) {
              sessionActivityPendingRef.current.add(msg.sid);
            }
          }
          if (msg.type === "history_invalidated") {
            const sid = msg.session_id;
            clearHistoryDetailRequests();
            invalidateHistoryPageScopes(sid);
            if (inlineImageAssetsRef.current.dropSession(sid)) {
              bumpInlineImageRevision();
            }
            if (historyImageAssetsRef.current.dropSession(sid)) {
              bumpHistoryImageRevision();
            }
            if (historyInvalidationsRef.current.get(sid) !== msg.revision) {
              historyInvalidationsRef.current.set(sid, msg.revision);
              if (!historyInvalidationGenerationsRef.current.has(sid)) {
                historyInvalidationGenerationsRef.current.set(sid, null);
              }
              historyCacheEpochRef.current.set(
                sid, (historyCacheEpochRef.current.get(sid) ?? 0) + 1);
              void import("./cache").then((module) =>
                module.invalidateSessionCache(sid, machineId));
            }
            // The marker is deliberately tiny/replayable; the full replacement
            // is one-shot and may have been dropped by a disconnect or frame
            // size bound. Fetch immediately when visible; a background session
            // gets the same authoritative request when it is later focused.
            if (stateRef.current.focusedSid === sid) {
              requestHistory(
                sid, undefined, HISTORY_INITIAL_PAGE, undefined, msg.revision);
            }
          } else if (msg.type === "artifact_invalidated") {
            const sid = msg.session_id;
            setWorkArtifactsBySid((current) => {
              if (!(sid in current)) return current;
              const next = { ...current };
              delete next[sid];
              return next;
            });
            const session = stateRef.current.sessions.find(
              (candidate) => candidate.session_id === sid);
            if (session?.space === "work"
                || (spaceRef.current === "work"
                  && stateRef.current.focusedSid === sid)) {
              ws.sendGetWorkArtifacts(
                (session?.engine as Engine | undefined) ?? engineRef.current,
                sid,
              );
            }
          } else if (msg.type === "replay_start" && msg.sid
              && !msg.sid.startsWith("btw-")
              && !Object.values(stateRef.current.btwByParentSid).some((group) =>
                group.chats.some((chat) => chat.sid === msg.sid))
              && (msg.truncated || msg.rebuild)) {
            const sid = msg.sid;
            clearHistoryDetailRequests();
            invalidateHistoryPageScopes(sid);
            historyInvalidationGenerationsRef.current.set(
              sid, msg.generation ?? null);
            // If a marker is still retained inside this replay it will follow
            // ReplayStart and replace null with its exact revision.
            if (!historyInvalidationsRef.current.has(sid)) {
              historyInvalidationsRef.current.set(sid, null);
              historyCacheEpochRef.current.set(
                sid, (historyCacheEpochRef.current.get(sid) ?? 0) + 1);
              void import("./cache").then((module) =>
                module.invalidateSessionCache(sid, machineId));
            }
            setWorkArtifactsBySid((current) => {
              if (!(sid in current)) return current;
              const next = { ...current };
              delete next[sid];
              return next;
            });
            if (stateRef.current.focusedSid === sid) {
              requestHistory(
                sid, undefined, HISTORY_INITIAL_PAGE, msg.generation);
            }
          } else if (msg.type === "history" && msg.authoritative !== false && !msg.before
              && historyInvalidationsRef.current.has(msg.session_id)) {
            const expected = historyInvalidationsRef.current.get(msg.session_id);
            const expectedGeneration =
              historyInvalidationGenerationsRef.current.get(msg.session_id) ?? null;
            const recovery = stateRef.current.historyRecovery;
            const currentRuntime =
              stateRef.current.runtimes[msg.session_id];
            const displayRecoveryMatches = !isHistoryRecoveryPending(
              recovery, msg.session_id)
              || historyConfirmsRecovery(recovery, msg);
            const runtimeRecoveryMatches =
              !isRuntimeHistoryRecoveryPending(currentRuntime)
              || historyConfirmsRuntimeRecovery(currentRuntime, msg);
            const sameBuildGeneration = msg.generation != null
              ? currentRuntime?.historyGeneration === msg.generation
              : currentRuntime?.historyGeneration == null
                && currentRuntime?.historyRevision === msg.revision;
            const buildIsCurrent = msg.build_seq == null
              || !sameBuildGeneration
              || msg.build_seq >= (currentRuntime?.historyBuildSeq ?? 0);
            if ((expected === null || expected === msg.revision)
                && (expectedGeneration === null
                  || expectedGeneration === msg.generation)
                && displayRecoveryMatches
                && runtimeRecoveryMatches
                && buildIsCurrent) {
              // A late first page from an older revision must not re-enable the
              // cache behind a newer destructive marker.
              historyInvalidationsRef.current.delete(msg.session_id);
              historyInvalidationGenerationsRef.current.delete(msg.session_id);
              void import("./cache").then((module) =>
                module.allowSessionCache(msg.session_id, machineId));
            }
          }
          let settledHistoryCausalKey: string | undefined;
          if (msg.type === "history") {
            const completedHistory =
              historyRequestsRef.current.complete(msg);
            settledHistoryCausalKey = completedHistory.settledCausalKey;
            const browseWaiters = completedHistory.matched.filter(waiter => !waiter.cacheOnly);
            for (const waiter of completedHistory.matched) {
              if (waiter.turnNavigationRequest) {
                turnNavigationReads.current.get(waiter.turnNavigationRequest)?.(
                  msg.authoritative === false ? null : msg);
              }
            }
            for (const waiter of completedHistory.stale) {
              if (waiter.turnNavigationRequest) turnNavigationReads.current.get(waiter.turnNavigationRequest)?.(null);
            }
            historyPrefetchRef.current?.complete(msg, completedHistory.matched);
            const staleBrowseWaiters = completedHistory.stale.filter(waiter => !waiter.cacheOnly);
            for (const browse of staleBrowseWaiters) {
              dispatch({
                type: "history_browse_page_failed",
                sid: msg.session_id,
                scopeKey: browse.scopeKey,
                revision: stateRef.current.historyBrowse?.revision
                  ?? msg.revision,
                generation: stateRef.current.historyBrowse?.generation,
                viewId: browse.viewId,
                windowEpoch: browse.windowEpoch,
                before: browse.pendingBefore,
              });
            }
            const retryKey = ["history", msg.session_id, msg.before ?? "",
              msg.revision ?? ""].join("\u0000");
            let retryScheduled = false;
            if (msg.authoritative === false && (!msg.before || browseWaiters.length)) {
              const retryDelay = msg.error == null && !msg.before
                ? HISTORY_PROVISIONAL_WATCHDOG_MS
                : undefined;
              retryScheduled = recoverableReads.retry(retryKey, () => {
                if (cancelled) return;
                if (stateRef.current.focusedSid !== msg.session_id) return;
                if (msg.before) {
                  for (const browse of browseWaiters) {
                    requestHistory(
                      msg.session_id, msg.before, HISTORY_MORE_PAGE,
                      msg.generation, msg.revision, browse);
                  }
                } else {
                  requestHistory(
                    msg.session_id, undefined, HISTORY_INITIAL_PAGE,
                    msg.generation, msg.revision);
                }
              }, retryDelay);
            } else {
              recoverableReads.complete(retryKey);
            }
            if (msg.before) {
              if (staleBrowseWaiters.some((waiter) => {
                const browse = stateRef.current.historyBrowse;
                return browse?.sid === msg.session_id
                  && browse.scopeKey === waiter.scopeKey
                  && browse.viewId === waiter.viewId
                  && browse.windowEpoch === waiter.windowEpoch
                  && browse.olderCursor === waiter.pendingBefore;
              })
                  && stateRef.current.focusedSid === msg.session_id) {
                // A mismatched page can be delayed. Settle its request above
                // and keep the reader's window until an authoritative head
                // confirms whether the history source changed.
                const currentRuntime =
                  stateRef.current.runtimes[msg.session_id];
                const currentGeneration = ws.generationFor(msg.session_id)
                  ?? currentRuntime?.pendingHistoryGeneration
                  ?? currentRuntime?.historyGeneration;
                const currentRevision = currentRuntime?.pendingHistoryRevision
                  ?? (currentRuntime?.historyInvalidated
                    ? undefined : currentRuntime?.historyRevision);
                requestHistory(
                  msg.session_id, undefined, HISTORY_INITIAL_PAGE,
                  currentGeneration, currentRevision);
              }
              if (msg.authoritative !== false) {
                void installBrowseHistoryPage(msg, browseWaiters);
              } else if (!retryScheduled) {
                for (const browse of browseWaiters) {
                  dispatch({
                    type: "history_browse_page_failed",
                    sid: msg.session_id,
                    scopeKey: browse.scopeKey,
                    revision: msg.revision,
                    generation: msg.generation,
                    viewId: browse.viewId,
                    windowEpoch: browse.windowEpoch,
                    before: browse.pendingBefore,
                  });
                }
              }
              // History.before is display-only and requester-correlated. It
              // must never fall through to the generic runtime reducer.
              return;
            }
            const needsRecoveryConfirmation =
              historyNeedsConfirmationRequest(
                stateRef.current.runtimes[msg.session_id], msg);
            if (needsRecoveryConfirmation
                && stateRef.current.focusedSid === msg.session_id
                && msg.generation) {
              requestHistory(
                msg.session_id, undefined, HISTORY_INITIAL_PAGE,
                msg.generation);
            }
          }
          if (msg.type === "turn_detail") {
            const retryKey = [
              "detail", msg.session_id, msg.revision, msg.turn_id,
              msg.before ?? "",
            ].join("\u0000");
            const coordinator = historyDetailRequestsRef.current;
            // A steer can advance the history revision before its summary
            // arrives. Keep the original request pending through bounded
            // retries so we don't flash an error or start a parallel read.
            const retryLive = msg.authoritative === false && !msg.reset_required
              && msg.before == null && engineRef.current === "codex"
              && stateRef.current.focusedSid === msg.session_id
              && stateRef.current.runtimes[msg.session_id]?.historyRevision === msg.revision
              ? coordinator.pendingRuntimeRead(msg) : null;
            if (retryLive && recoverableReads.retry(retryKey, () => {
              if (cancelled || !retryLive()) return;
              const current = stateRef.current;
              const runtime = current.runtimes[msg.session_id];
              const valid = current.focusedSid === msg.session_id
                && runtime?.historyRevision === msg.revision && !runtime.historyInvalidated
                && runtime.turns.some(t => canonicalTurnId(t) === msg.turn_id && t.detailLoading);
              if (valid && ws.sendGetTurnDetail(msg.session_id, msg.turn_id, msg.revision)) return;
              recoverableReads.complete(retryKey);
              for (const context of coordinator.completeAll(msg)) {
                dispatch({ type: "history_detail_cancelled", context });
              }
              if (valid) dispatch({ type: "event", event: msg, ownership });
            })) {
              if (msg.error === "会话历史已更新，请重新展开该轮") {
                requestHistory(msg.session_id, undefined, HISTORY_INITIAL_PAGE);
              }
              return;
            }
            const detailTargets = coordinator.completeAll(msg);
            if (detailTargets.length === 0) return;
            const activeDetailTargets = (
              targets: readonly HistoryDetailRequestContext[],
              retrying = false,
            ) => {
              const current = stateRef.current;
              return targets.filter((detailTarget) => {
                if (detailTarget.target === "browse") {
                  const browse = current[detailViewKey(current, detailTarget.viewId)];
                  return !!browse
                    && current.focusedSid === detailTarget.sid
                    && browse.sid === detailTarget.sid
                    && browse.scopeKey === detailTarget.scopeKey
                    && browse.viewId === detailTarget.viewId
                    && browse.revision === detailTarget.revision
                    && browse.turns.some((turn) =>
                      canonicalTurnId(turn) === detailTarget.turnId
                      || turn.id === detailTarget.turnId);
                }
                const runtime = current.runtimes[detailTarget.sid];
                const turn = runtime?.turns.find(
                  (item) => canonicalTurnId(item) === detailTarget.turnId
                    || item.id === detailTarget.turnId);
                return current.focusedSid === detailTarget.sid
                  && !!turn
                  && (!retrying
                    || !!detailTarget.before || !turn.detailLoaded)
                  && runtime?.historyRevision === detailTarget.revision;
              });
            };
            const releaseDetailFailure = (
              targets: readonly HistoryDetailRequestContext[],
            ) => {
              let runtimeReleased = false;
              for (const detailTarget of targets) {
                if (detailTarget.target === "browse") {
                  dispatch({
                    type: "history_browse_detail",
                    sid: detailTarget.sid,
                    scopeKey: detailTarget.scopeKey,
                    revision: detailTarget.revision,
                    viewId: detailTarget.viewId,
                    windowEpoch: detailTarget.windowEpoch,
                    turnId: detailTarget.turnId,
                    events: [],
                    error: msg.error,
                    resetRequired: msg.reset_required,
                    before: detailTarget.before,
                  });
                } else if (!runtimeReleased) {
                  dispatch({ type: "event", event: msg, ownership });
                  runtimeReleased = true;
                }
              }
            };
            if (msg.authoritative === false) {
              if (engineRef.current === "claude" && !msg.reset_required
                  && msg.error === "会话历史已更新，请重新展开该轮") {
                recoverableReads.complete(retryKey);
                const current = stateRef.current;
                const runtime = current.runtimes[msg.session_id];
                const active = activeDetailTargets(detailTargets);
                if (!active.length || runtime?.historyInvalidated
                    || runtime?.historyRevision !== msg.revision) return;
                const key = [msg.session_id, msg.turn_id].join("\u0000");
                const watchdog = "claude-summary\u0000" + key;
                const refreshes = claudeDetailRefreshes.current;
                const previous = refreshes.get(key);
                if (previous?.retryRevision === msg.revision) {
                  // The replacement raced another change. Let the user retry.
                  recoverableReads.complete(watchdog);
                  refreshes.delete(key);
                  releaseDetailFailure(active);
                  return;
                }
                if (previous?.revision === msg.revision) return;
                const refresh = { revision: msg.revision, generation: runtime.historyGeneration ?? null };
                refreshes.set(key, refresh);
                // The navigation archive can be much deeper than the hot
                // runtime. Include the requested row and allow for new turns
                // without replaying a cursor from the old snapshot.
                const rows = chatTurnsRef.current;
                const index = rows.findLastIndex(turn => canonicalTurnId(turn) === msg.turn_id);
                const distance = index < 0 ? runtime.turns.length : rows.length - index;
                const limit = Math.min(200, Math.max(HISTORY_INITIAL_PAGE, distance) + HISTORY_MORE_PAGE);
                requestHistory(msg.session_id, undefined, limit, runtime.historyGeneration);
                recoverableReads.complete(watchdog);
                recoverableReads.retry(watchdog, () => {
                  recoverableReads.complete(watchdog);
                  if (cancelled || refreshes.get(key) !== refresh) return;
                  refreshes.delete(key);
                  releaseDetailFailure(activeDetailTargets(active));
                }, HISTORY_REQUEST_TIMEOUT_MS);
                return;
              }
              if (msg.reset_required) {
                recoverableReads.complete(retryKey);
                const resetKey = [
                  msg.session_id, msg.revision, msg.turn_id,
                ].join("\u0000");
                if (historyDetailResetAttemptsRef.current.has(resetKey)) {
                  releaseDetailFailure(detailTargets);
                  return;
                }
                const cancelledTargets =
                  historyDetailRequestsRef.current.cancelTurn({
                    sid: msg.session_id,
                    revision: msg.revision,
                    turnId: msg.turn_id,
                  });
                const activeTargets = activeDetailTargets([
                  ...detailTargets,
                  ...cancelledTargets,
                ]);
                if (activeTargets.length === 0) return;
                const resetTargets: HistoryDetailRequestContext[] =
                  activeTargets.map((target) => ({
                    ...target,
                    before: null,
                  }));
                const uniqueTargets = new Map<string,
                  HistoryDetailRequestContext>();
                for (const target of resetTargets) {
                  const key = target.target === "browse"
                    ? [target.target, target.scopeKey, target.viewId,
                        target.windowEpoch].join("\u0000")
                    : [target.target, target.scopeKey,
                        target.autoLoad ? 1 : 0].join("\u0000");
                  uniqueTargets.set(key, target);
                }
                const registrations = [...uniqueTargets.values()].map(
                  (detailTarget) => ({
                    detailTarget,
                    registration:
                      historyDetailRequestsRef.current.register(detailTarget),
                  }),
                ).filter(({ registration }) => registration.accepted);
                if (registrations.length === 0) {
                  releaseDetailFailure(detailTargets);
                  return;
                }
                historyDetailResetAttemptsRef.current.add(resetKey);
                if (historyDetailResetAttemptsRef.current.size > 256) {
                  const oldest = historyDetailResetAttemptsRef.current
                    .values().next().value;
                  if (oldest) {
                    historyDetailResetAttemptsRef.current.delete(oldest);
                  }
                }
                if (registrations.some(
                    ({ registration }) => registration.send)) {
                  const target = registrations[0].detailTarget;
                  const sent = ws.sendGetTurnDetail(
                    msg.session_id, msg.turn_id, target.revision, null);
                  if (!sent) {
                    historyDetailResetAttemptsRef.current.delete(resetKey);
                    for (const { detailTarget } of registrations) {
                      historyDetailRequestsRef.current.cancel(detailTarget);
                      dispatch({
                        type: "history_detail_cancelled",
                        context: detailTarget,
                      });
                    }
                    return;
                  }
                }
                for (const { detailTarget } of registrations) {
                  dispatch({
                    type: "history_detail_reset_requested",
                    context: detailTarget,
                  });
                }
                return;
              }
              releaseDetailFailure(detailTargets);
              if (retryLive) return; // The bounded retry cycle was exhausted.
              recoverableReads.retry(retryKey, () => {
                if (cancelled) return;
                if (stateRef.current.focusedSid !== msg.session_id) return;
                const activeTargets = activeDetailTargets(
                  detailTargets, true);
                if (activeTargets.length === 0) return;
                const registrations = activeTargets.map((detailTarget) => ({
                  detailTarget,
                  registration:
                    historyDetailRequestsRef.current.register(detailTarget),
                })).filter(({ registration }) => registration.accepted);
                if (registrations.length === 0) return;
                if (registrations.some(({ registration }) => registration.send)) {
                  const target = registrations[0].detailTarget;
                  const sent = ws.sendGetTurnDetail(
                    msg.session_id, msg.turn_id, target.revision, target.before);
                  if (!sent) {
                    for (const { detailTarget } of registrations) {
                      historyDetailRequestsRef.current.cancel(detailTarget);
                    }
                    return;
                  }
                }
                for (const { detailTarget } of registrations) {
                  if (detailTarget.target === "browse") {
                    dispatch({
                      type: "history_browse_detail_requested",
                      sid: detailTarget.sid,
                      scopeKey: detailTarget.scopeKey,
                      revision: detailTarget.revision,
                      viewId: detailTarget.viewId,
                      windowEpoch: detailTarget.windowEpoch,
                      turnId: detailTarget.turnId,
                      before: detailTarget.before,
                    });
                  } else {
                    dispatch({
                      type: "turn_detail_requested", sid: detailTarget.sid,
                      revision: detailTarget.revision,
                      turnId: detailTarget.turnId,
                      before: detailTarget.before,
                      autoLoad: detailTarget.autoLoad,
                    });
                  }
                }
              });
              return;
            } else {
              recoverableReads.complete(retryKey);
              const key = [msg.session_id, msg.turn_id].join("\u0000");
              if (claudeDetailRefreshes.current.delete(key)) {
                recoverableReads.complete("claude-summary\u0000" + key);
              }
            }
            let runtimeTarget = false;
            for (const detailTarget of detailTargets) {
              if (detailTarget.target === "runtime") {
                runtimeTarget = true;
                continue;
              }
              dispatch({
                type: "history_browse_detail",
                sid: detailTarget.sid,
                scopeKey: detailTarget.scopeKey,
                revision: detailTarget.revision,
                viewId: detailTarget.viewId,
                windowEpoch: detailTarget.windowEpoch,
                turnId: detailTarget.turnId,
                events: msg.events,
                before: msg.before,
                hasMore: msg.has_more,
                oldestCursor: msg.oldest_cursor,
                hasNewer: msg.has_newer,
                newerCursor: msg.newer_cursor,
              });
            }
            if (!runtimeTarget) return;
          }
          if (msg.type === "rollback_result" && msg.files === "succeeded"
              && stateRef.current.artifact?.sid === msg.session_id) {
            // Diff/file previews are snapshots of bytes that have just changed.
            // Close them instead of leaving a convincing but stale panel open.
            dispatch({ type: "clear_artifact" });
          }
          if (msg.type === "btw_sync"
              && msg.revision >= stateRef.current.btwRevision) {
            const retained = new Set(msg.sessions.map((chat) => chat.btw_sid));
            const removed = Object.entries(stateRef.current.btwByParentSid)
              .flatMap(([parentSid, group]) => group.chats
                .filter((chat) => !retained.has(chat.sid))
                .map((chat) => [parentSid, chat] as const));
            for (const [, chat] of removed) {
              btwCompletionsRef.current.forget(machineId, chat.sid);
              for (const draftSpace of ["code", "work"] as const) {
                btwDraftsRef.current.delete(composerDraftKey(
                  machineId, draftSpace, chat.engine, `btw:${chat.sid}`,
                ));
              }
            }
            if (removed.length > 0) {
              setCompletionReceipts((current) => removed.reduce(
                (next, [parentSid, chat]) => acknowledgeCompletion(
                  next, parentSid, { btwSid: chat.sid }),
                current,
              ));
            }
          }
          if (msg.type === "btw_opened") {
            const knownChat = Object.values(
              stateRef.current.btwByParentSid).some((group) =>
              group.chats.some((chat) => chat.sid === msg.btw_sid));
            const requestedParent = btwRequestParentsRef.current.get(
              msg.request_id) ?? null;
            const pending = requestedParent
              ? pendingBtwByParentRef.current.get(requestedParent) : undefined;
            const pendingRequestId = pending?.requestId ?? null;
            // Only the exact fork requested by this window may receive the
            // selection, even if another tab or session is active by now.
            if (pending && pending.requestId === msg.request_id
                && requestedParent === msg.parent_sid
                && (knownChat || msg.revision >= stateRef.current.btwRevision)) {
              const key = composerDraftKey(machineId, pending.space, msg.engine, `btw:${msg.btw_sid}`);
              const drafts = btwDraftsRef.current;
              if (msg.engine === "codex") {
                drafts.rekey(composerDraftKey(machineId, pending.space, msg.engine,
                  `btw-opening:${requestedParent}`), key);
                if (knownChat) dispatch({ type: "select_btw", parentSid: msg.parent_sid, btwSid: msg.btw_sid });
              }
              if (pending.input && !drafts.get(key).input) {
                drafts.set(key, { ...drafts.get(key), input: pending.input.text });
                pending.input.onTransferred();
              }
              if (pending.quote) drafts.setQuote(key, pending.quote);
            }
            if (msg.revision < stateRef.current.btwRevision) {
              // A newer authoritative sync/close already decided this fork's
              // existence. Settle this exact pending command as well: after a
              // reload the catalog can restore the fork before its cached open
              // response arrives, and leaving the spinner behind would disable
              // creation of every later sibling side chat.
              if (requestedParent && matchesBtwRequest(
                pendingRequestId, msg.request_id)) {
                pendingBtwByParentRef.current.delete(requestedParent);
                setBtwOpeningFor(requestedParent, false);
              }
              btwRequestParentsRef.current.delete(msg.request_id);
              return;
            }
            if (knownChat && !matchesBtwRequest(
              pendingRequestId, msg.request_id)) {
              // Reliable response replay after BtwSync. The catalog already
              // owns it, and re-applying the open would steal tab selection.
              btwRequestParentsRef.current.delete(msg.request_id);
              return;
            }
            const activeRequest = activeBtwByParentRef.current.get(
              msg.parent_sid)
              ?? (requestedParent
                ? activeBtwByParentRef.current.get(requestedParent) : undefined)
              ?? null;
            if (activeRequest?.requestId === msg.request_id
                && activeRequest.sid === msg.btw_sid) {
              btwRequestParentsRef.current.delete(msg.request_id);
              return; // cached replay after a lost ACK; the fork is already open
            }
            if (requestedParent && matchesBtwRequest(
              pendingRequestId, msg.request_id)) {
              pendingBtwByParentRef.current.delete(requestedParent);
              activeBtwByParentRef.current.delete(requestedParent);
              setBtwOpeningFor(requestedParent, false);
            }
            btwRequestParentsRef.current.delete(msg.request_id);
            activeBtwByParentRef.current.set(msg.parent_sid, {
              requestId: msg.request_id,
              sid: msg.btw_sid,
            });
          } else if (msg.type === "btw_closed") {
            btwCompletionsRef.current.forget(machineId, msg.btw_sid);
            const group = stateRef.current.btwByParentSid[msg.parent_sid];
            const chat = group?.chats.find(
              (candidate) => candidate.sid === msg.btw_sid);
            const tracked = activeBtwByParentRef.current.get(msg.parent_sid);
            if (tracked?.sid === msg.btw_sid) {
              activeBtwByParentRef.current.delete(msg.parent_sid);
            }
            if (chat) {
              for (const draftSpace of ["code", "work"] as const) {
                btwDraftsRef.current.delete(composerDraftKey(
                  machineId, draftSpace, chat.engine, `btw:${msg.btw_sid}`,
                ));
              }
            }
            setCompletionReceipts((current) => acknowledgeCompletion(
              current, msg.parent_sid, { btwSid: msg.btw_sid }));
          } else if (msg.type === "error" && msg.request_id
              && btwRequestParentsRef.current.has(msg.request_id)) {
            const parentSid = btwRequestParentsRef.current.get(msg.request_id)!;
            const matches = matchesBtwRequest(
              pendingBtwByParentRef.current.get(parentSid)?.requestId ?? null,
              msg.request_id);
            if (!matches) return; // obsolete /btw failure; keep any newer spinner
            pendingBtwByParentRef.current.delete(parentSid);
            btwRequestParentsRef.current.delete(msg.request_id);
            setBtwOpeningFor(parentSid, presentSidechatOpenProblem(msg));
            return;
          }
          if (msg.type === "session_forked") {
            const pendingMessageFork = pendingSessionForkRef.current;
            const matchesMessageFork = msg.target === "same_cwd"
              && matchesSessionForkRequest(
              pendingMessageFork, msg.request_id,
              msg.parent_session_id, msg.last_turn_id);
            const matchesWorktreeFork = msg.target === "worktree"
              && matchesWorktreeForkRequest(
              pendingWorktreeForkRef.current, msg.request_id,
              msg.parent_session_id);
            if (!matchesMessageFork && !matchesWorktreeFork) return;
            const targetEngine = matchesMessageFork
              ? pendingMessageFork!.engine
              : "codex";
            if (matchesMessageFork) {
              pendingSessionForkRef.current = null;
              setForkingPointId(null);
            }
            if (matchesWorktreeFork) {
              pendingWorktreeForkRef.current = null;
              setForkWorktreeCreating(false);
              setForkWorktreeError(null);
              setForkWorktreeSession(null);
            }
            setEngine(targetEngine);
            setSpace("code");
            dispatch({ type: "exit_new_chat" });
            dispatch({ type: "focus_session", sid: msg.session_id });
            const parentSession = stateRef.current.sessions.find(
              (session) => session.session_id === msg.parent_session_id,
            );
            const parentCodexProfileId = targetEngine === "codex"
              ? parentSession?.codex_profile_id
                ?? codexProfileIdForSession(
                  msg.parent_session_id,
                  stateRef.current.defaultCodexProfileId,
                )
              : undefined;
            const parentClaudeProfileId = targetEngine === "claude"
              ? parentSession?.claude_profile_id
                ?? claudeProfileIdForSession(
                  msg.parent_session_id,
                  stateRef.current.defaultClaudeProfileId,
                )
              : undefined;
            startForkFocusLease({
              requestId: msg.request_id,
              parentSessionId: msg.parent_session_id,
              childSessionId: msg.session_id,
              engine: targetEngine,
              space: "code",
              machineId,
              cwd: msg.cwd,
              gitBranch: msg.git_branch,
              claudeProfileId: parentClaudeProfileId,
              codexProfileId: parentCodexProfileId,
              antigravityProfileId: targetEngine === "antigravity"
                ? geminiProfileIdForSession(msg.session_id)
                : undefined,
              refreshAt: Date.now() + FORK_FOCUS_REFRESH_MS,
            });
            ws.setSessionEngines([{
              session_id: msg.session_id,
              engine: targetEngine,
              space: "code",
              claude_profile_id: parentClaudeProfileId,
              codex_profile_id: parentCodexProfileId,
            }]);
            ws.setFocusedSid(msg.session_id, targetEngine, "code");
            ws.sendListSessions(targetEngine, "code");
            requestHistory(
              msg.session_id, undefined, HISTORY_INITIAL_PAGE);
            ws.sendSwitchSession(msg.session_id, targetEngine, "code");
            if (isMobile()) setSidebarOpen(false);
            return;
          }
          if (msg.type === "session_migrated"
              && matchesSessionMigrationRequest(
                pendingSessionMigrationRef.current,
                msg.request_id,
                msg.session_id,
              )) {
            pendingSessionMigrationRef.current = null;
            setMigrateCreating(false);
            setMigrateError(null);
            setMigrateSession(null);
            const current = stateRef.current;
            if (current.focusedSid === msg.session_id && engineRef.current === "codex"
                && spaceRef.current === "code" && !current.newChat
                && sessionControlNeedsCwd(current.runtimes[msg.session_id]?.control)) {
              ws.sendSwitchSession(msg.session_id, "codex", "code");
            }
          }
          if (msg.type === "error"
              && msg.request_id && msg.code !== "wrapper_offline") {
            pendingSessionDeletes.current.delete(msg.request_id);
          }
          if (msg.type === "error"
              && isTerminalSessionMigrationError(msg.code)
              && matchesSessionMigrationRequest(
                pendingSessionMigrationRef.current,
                msg.request_id,
              )) {
            pendingSessionMigrationRef.current = null;
            setMigrateCreating(false);
            setMigrateError(presentCommandProblem(msg));
            return;
          }
          if (msg.type === "error" && isTerminalWorktreeForkError(msg.code)
              && matchesSessionForkRequest(
                pendingSessionForkRef.current, msg.request_id)) {
            pendingSessionForkRef.current = null;
            setForkingPointId(null);
            dispatch({ type: "command_error", detail: presentCommandProblem(msg) });
            return;
          }
          if (msg.type === "error" && isTerminalWorktreeForkError(msg.code)
              && matchesWorktreeForkRequest(
              pendingWorktreeForkRef.current, msg.request_id)) {
            pendingWorktreeForkRef.current = null;
            setForkWorktreeCreating(false);
            setForkWorktreeError(presentCommandProblem(msg));
            return;
          }
          const createResponseRequestId = (msg.type === "session_focus"
              || msg.type === "error") ? msg.request_id : null;
          const createRequest = createResponseRequestId
            ? createRequestsRef.current.get(createResponseRequestId) : undefined;
          if (createRequest && (msg.type === "session_focus"
              || (msg.type === "error" && msg.code !== "wrapper_offline"))) {
            if (msg.type === "session_focus"
                && JSON.stringify(composerDraftsRef.current.get(createRequest.draftKey)) === createRequest.draft) {
              composerDraftsRef.current.delete(createRequest.draftKey);
            }
            createRequestsRef.current.delete(createResponseRequestId!);
            if (createResponseRequestId !== pendingCreateRef.current) return;
            pendingCreateRef.current = null;
            const currentScopeKey = sessionScopeKey(
              machineId, engineRef.current, spaceRef.current);
            if (createRequest.scopeKey !== currentScopeKey) return;
            if (msg.type === "session_focus") {
              setCreateError(null);
              dispatch({ type: "exit_new_chat" });
            } else {
              if ((msg.code === "invalid_cwd" || msg.code === "dsh_invalid_cwd")
                  && createRequest.cwdSource === "inherited") {
                dispatch({
                  type: "clear_scope_cwd",
                  scopeKey: createRequest.scopeKey,
                });
                dispatch({
                  type: "set_new_chat_cwd",
                  cwd: "~",
                  cwdSource: "default",
                });
              }
              setCreateError(presentCommandProblem(msg));
              return;
            }
          }
          if (msg.type === "snapshot") {
            handleSnapshot(msg, ownership);
            return;
          }
          if (msg.type === "permission_profiles" && !msg.sid && msg.cwd) {
            const current = stateRef.current;
            const expectedProfileId = current.newChat?.codexProfileId
              ?? current.codexProfileByScope[
                sessionScopeKey(machineId, "codex", "code")]
              ?? current.defaultCodexProfileId;
            const responseProfileId = msg.codex_profile_id
              ?? current.defaultCodexProfileId;
            if (!current.newChat || current.newChat.cwd !== msg.cwd
                || responseProfileId !== expectedProfileId) return;
            setNewChatPermissionCatalog({
              machineId,
              cwd: msg.cwd,
              codexProfileId: responseProfileId,
              profiles: msg.profiles,
            });
            return;
          }
          if (msg.type === "session_rekey") {
            setCompletionReceipts((current) => rekeyCompletionReceipts(
              current, msg.old_key, msg.session_id));
            const pendingBtwRequest = pendingBtwByParentRef.current.get(
              msg.old_key);
            if (pendingBtwRequest) {
              pendingBtwByParentRef.current.delete(msg.old_key);
              if (!pendingBtwByParentRef.current.has(msg.session_id)) {
                btwDraftsRef.current.rekey(
                  composerDraftKey(machineId, pendingBtwRequest.space, "codex", `btw-opening:${msg.old_key}`),
                  composerDraftKey(machineId, pendingBtwRequest.space, "codex", `btw-opening:${msg.session_id}`),
                );
                pendingBtwByParentRef.current.set(
                  msg.session_id, pendingBtwRequest);
                btwRequestParentsRef.current.set(
                  pendingBtwRequest.requestId, msg.session_id);
              }
              setBtwOpeningByParentSid((current) => {
                if (!current[msg.old_key]) return current;
                const next = { ...current };
                if (!next[msg.session_id]) next[msg.session_id] = true;
                delete next[msg.old_key];
                return next;
              });
            }
            const activeParentBtw = activeBtwByParentRef.current.get(
              msg.old_key);
            if (activeParentBtw) {
              activeBtwByParentRef.current.delete(msg.old_key);
              const targetParentBtw = activeBtwByParentRef.current.get(
                msg.session_id);
              if (!targetParentBtw) {
                activeBtwByParentRef.current.set(
                  msg.session_id, activeParentBtw);
              }
              // This ref is only a response-replay hint. The reducer's BTW
              // catalog owns every resident child, so a rekey collision must
              // not discard either side chat.
            }
            if (ownership) {
              setCenteredBtwScopes(current => [...new Set(current.map(
                scope => rekeyPanelScope(scope, msg.old_key, msg.session_id)!))]);
              setBtwFocusScope(current => rekeyPanelScope(current, msg.old_key, msg.session_id));
              setExpandedPanelScopes(current => [...new Set(current.map(
                scope => rekeyPanelScope(scope, msg.old_key, msg.session_id)!))]);
              setSessionArtifacts(current => current && current.machineId === machineId ? { ...current,
                parentSid: current.parentSid === msg.old_key ? msg.session_id : current.parentSid,
                sid: current.sid === msg.old_key ? msg.session_id : current.sid } : current);
              setFileBrowser(current => current && current.machineId === machineId && current.sid === msg.old_key
                ? { ...current, sid: msg.session_id } : current);

              setViewerSelections((current) => {
                const old = viewerScopeKey({ ...ownership, sid: msg.old_key });
                if (!Object.hasOwn(current, old)) return current;
                const key = viewerScopeKey({ ...ownership, sid: msg.session_id });
                const next = { ...current, [key]: current[key] ?? current[old] };
                delete next[old];
                return next;
              });
              setBtwPanelScopes((current) => rekeyBtwPanelScope(
                current,
                btwPanelScopeKey(ownership.machineId, ownership.space,
                  ownership.engine, msg.old_key),
                btwPanelScopeKey(ownership.machineId, ownership.space,
                  ownership.engine, msg.session_id),
              ));
              composerDraftsRef.current.rekey(
                composerDraftKey(
                  ownership.machineId, ownership.space, ownership.engine,
                  msg.old_key,
                ),
                composerDraftKey(
                  ownership.machineId, ownership.space, ownership.engine,
                  msg.session_id,
                ),
              );
            }
            setWorkArtifactsBySid((current) => {
              const prior = current[msg.old_key];
              if (!prior) return current;
              const next = { ...current, [msg.session_id]: prior };
              delete next[msg.old_key];
              return next;
            });
            if (stateRef.current.focusedSid === msg.old_key
                && ownership?.engine === engineRef.current
                && ownership.space === spaceRef.current) {
              // The reducer has already got enough correlated metadata to paint
              // a temp sidebar row. Rekey is the durability boundary: refresh
              // the active surface so its title/status comes from the native
              // catalog without making the user toggle or reload the page.
              ws.sendListSessions(engineRef.current, spaceRef.current);
              if (spaceRef.current === "work") {
                ws.sendGetWorkArtifacts(engineRef.current, msg.session_id);
              }
            }
            if (ownership) {
              const oldGoalKey = goalUiScopeKey(
                ownership.machineId, ownership.space, ownership.engine,
                msg.old_key);
              const nextGoalKey = goalUiScopeKey(
                ownership.machineId, ownership.space, ownership.engine,
                msg.session_id);
              setGoalUiByScope((current) => {
                const prior = current[oldGoalKey];
                if (!prior) return current;
                const next = { ...current, [nextGoalKey]: prior };
                delete next[oldGoalKey];
                return next;
              });
              persistGoalUiPreferences(rekeyGoalUiPreference(
                goalUiPreferencesRef.current,
                oldGoalKey,
                nextGoalKey,
              ));
            }
          }
          // RelayWs only assigns ownership to a correlated, current-generation
          // catalog response. Reject an old/unknown list before it can rewrite
          // session/profile maps or warm a sibling surface.
          if (msg.type === "session_list" && !ownership) return;
          let normalizedListedSessions: SessionInfo[] | null = null;
          if (msg.type === "session_list") {
            const listedSpace = msg.space ?? "code";
            const surfaceKey = `${listedSpace}:${msg.engine}`;
            const normalized = normalizeSessionList(
              sessionListsBySurfaceRef.current[surfaceKey] ?? [],
              stateRef.current.codexProfiles,
              stateRef.current.defaultCodexProfileId,
              msg,
            );
            // The correlated refresh follows the native delete result. Sending
            // the command alone is not enough to discard a draft.
            const deletion = msg.request_id
              ? pendingSessionDeletes.current.get(msg.request_id) : undefined;
            if (msg.request_id && deletion && deletion.scope === ownership?.scopeKey
                && !normalized.sessions.some(session => session.session_id === deletion.sid)) {
              pendingSessionDeletes.current.delete(msg.request_id);
              composerDraftsRef.current.delete(composerDraftKey(
                machineId, listedSpace, msg.engine, deletion.sid,
              ));
              invalidateHistoryPageScopes(deletion.sid);
              if (forkFocusLeaseRef.current?.childSessionId === deletion.sid) {
                clearForkFocusLease(false);
              }
              if (stateRef.current.focusedSid === deletion.sid) clearHistoryDetailRequests();
            }
            const lease = forkFocusLeaseSession(
              forkFocusLeaseRef.current,
              normalized.sessions,
              machineId,
              msg.engine,
              listedSpace,
            );
            if (!lease && forkFocusLeaseRef.current
                && forkFocusLeaseRef.current.machineId === machineId
                && forkFocusLeaseRef.current.engine === msg.engine
                && forkFocusLeaseRef.current.space === listedSpace) {
              const materialized = normalized.sessions.some(
                (session) => session.session_id
                  === forkFocusLeaseRef.current?.childSessionId,
              );
              clearForkFocusLease(false, !materialized);
            }
            normalizedListedSessions = lease
              ? [lease, ...normalized.sessions] : normalized.sessions;
            historySessionListsRef.current[
              surfaceKey
            ] = normalizedListedSessions;
            ws.setSessionEngines(normalizedListedSessions);
            sessionListsBySurfaceRef.current[surfaceKey] = normalizedListedSessions;
            deviceViewsRef.current.acceptSessionList(
              machineId, msg.engine, listedSpace, normalizedListedSessions);
            authoritativeSurfaceListsRef.current.add(surfaceKey);
            bumpNotificationListRevision();
            prefetchedSurfacesRef.current.add(surfaceKey);
            // Warm the sibling Work/Code surface once per page lifetime. Codex
            // reuses the just-read native catalog in the wrapper, so this does
            // not start a second app-server and the user's first toggle is fast.
            const siblingSpace: Space = listedSpace === "work" ? "code" : "work";
            const siblingKey = `${siblingSpace}:${msg.engine}`;
            if (!isCodeOnlyEngine(msg.engine) && !prefetchedSurfacesRef.current.has(siblingKey)) {
              prefetchedSurfacesRef.current.add(siblingKey);
              ws.sendListSessions(msg.engine, siblingSpace);
            }
          }
          if (msg.type === "session_activity") {
            for (const [surfaceKey, listed] of Object.entries(
              sessionListsBySurfaceRef.current,
            )) {
              if (!surfaceKey.endsWith(`:${msg.engine}`)) continue;
              sessionListsBySurfaceRef.current[surfaceKey] = listed.map(
                (session) => session.session_id === msg.session_id
                  ? { ...session, state: msg.state }
                  : session,
              );
            }
          }
          if (msg.type === "state" && msg.sid && ownership) {
            sessionListsBySurfaceRef.current = updateScopedSessionLifecycle(
              sessionListsBySurfaceRef.current,
              ownership.engine,
              ownership.space,
              msg.sid,
              msg.state,
            );
          }
          if (msg.type === "work_dashboard") {
            setWorkDashboardMachineId(machineId);
            setWorkDashboards((current) => ({ ...current, [msg.engine]: msg }));
            setWorkProjectId((current) => current && msg.projects.some(
              (project) => project.project_id === current) ? current : null);
          }
          if (msg.type === "work_artifacts") {
            setWorkArtifactsBySid((current) => ({
              ...current, [msg.session_id]: msg.artifacts,
            }));
          }
          if (msg.type === "engine_capabilities") {
            acceptSkillCatalog(msg);
          }
          if ((msg.type === "ask_user" || msg.type === "assistant_msg_end")
              && questionNotificationsRef.current.take(machineId, msg, {
            sid: stateRef.current.focusedSid, engine: engineRef.current,
            space: spaceRef.current, hidden: document.hidden,
          })) {
            const mode = readNotificationMode(localStorage);
            // System notifications have one owner: remote Push when bound,
            // otherwise this live-page fallback. Never add an in-app toast.
            const remoteWillNotify = !msg.to && !msg.owner_id
              && !!pushCoordinatorRef.current?.isRemoteActive(machineId);
            if (mode !== "off" && !remoteWillNotify && typeof Notification !== "undefined"
                && Notification.permission === "granted") {
              const notice = questionNotificationPresentation(msg, mode);
              const route = notice.sessionId && notice.engine && notice.space ? {
                machine_id: machineId, session_id: notice.sessionId,
                engine: notice.engine, space: notice.space,
              } : null;
              void navigator.serviceWorker?.ready.then(registration => registration.showNotification(notice.title, {
                body: notice.body, icon: "/icon-192.png", badge: "/favicon.svg",
                tag: `question-${machineId}-${msg.sid}-${questionNotificationId(msg)}`,
                data: { url: route ? encodeNotificationRoute(route) : "/", route },
              })).catch(() => undefined);
            }
          }
          if (msg.type === "turn_end" && msg.sid && msg.notification_context && !msg.to
              && freshBtwCompletion
              && document.hidden
              && typeof Notification !== "undefined"
              && Notification.permission === "granted") {
            const mode = readNotificationMode(localStorage);
            const remoteWillNotify = !msg.owner_id
              && !!pushCoordinatorRef.current?.isRemoteActive(machineId);
            if (mode === "off" || remoteWillNotify) {
              // Web Push owns broadcast completions while /btw's owner-routed
              // TurnEnd remains a local-only notification.
            } else {
              const presentation = turnNotificationPresentation(msg, mode);
              const route = presentation.sessionId
                && presentation.engine && presentation.space
                ? {
                    machine_id: machineId,
                    session_id: presentation.sessionId,
                    ...(msg.notification_context.parent_session_id && msg.sid.startsWith("btw-")
                      ? { btw_sid: msg.sid } : {}),
                    engine: presentation.engine,
                    space: presentation.space,
                  }
                : null;
              const url = route ? encodeNotificationRoute(route) : "/";
              const tag = !route && msg.notification_context.parent_session_id
                ? "btw-turn-" + msg.ts : turnNotificationTag(msg);
              void navigator.serviceWorker?.ready.then((registration) =>
                registration.showNotification(presentation.title, {
                  body: presentation.body,
                  icon: "/icon-192.png", badge: "/favicon.svg",
                  tag, data: { url, route },
                })).catch(() => undefined);
            }
          }
          if (msg.type === "session_focus" && msg.session_id === forkHistoryAfterFocus.current?.sid) {
            const { generation } = forkHistoryAfterFocus.current;
            forkHistoryAfterFocus.current = null;
            requestHistory(msg.session_id, undefined, HISTORY_INITIAL_PAGE, generation);
          }
          if (msg.type === "session_focus" && spaceRef.current === "work"
              && !msg.session_id.startsWith("tmp-")) {
            ws.sendGetWorkArtifacts(engineRef.current, msg.session_id);
          }
          if (msg.type === "session_list"
              && !shouldAcceptSessionList(engineRef.current, spaceRef.current, msg)) return;
          if (msg.type === "session_list") {
            const currentSid = stateRef.current.focusedSid;
            const listedSpace = msg.space ?? "code";
            const listedScopeKey = sessionScopeKey(
              machineId, msg.engine, listedSpace);
            const scopedCurrentSid = scopedFocusForSessionList(
              currentSid,
              stateRef.current.sessions,
              lastFocusBySurfaceRef.current[listedScopeKey],
              msg.engine,
              listedSpace,
            );
            if (scopedCurrentSid && !scopedCurrentSid.startsWith("tmp-")
                && !normalizedListedSessions?.some(
                  (session) => session.session_id === scopedCurrentSid)) {
              didInitFocusRef.current = false;
              preferredSurfaceFocusRef.current = null;
            }
          }
          const statusRuntimeBeforeEvent = msg.sid
            ? stateRef.current.runtimes[msg.sid] : undefined;
          const completesStatusRequest = !!statusRuntimeBeforeEvent?.statusRequestId
            && (
              (msg.type === "status_report"
                && msg.request_id === statusRuntimeBeforeEvent.statusRequestId)
              || (msg.type === "error"
                && msg.request_id === statusRuntimeBeforeEvent.statusRequestId)
            );
          if (msg.type === "session_artifacts") {
            for (const listener of artifactsListenerRef.current) listener(msg);
            return;
          }
          if (msg.type === "file_preview"
              && [...artifactsListenerRef.current].some(listener => listener(msg))) return;
          if (msg.type === "files_listed") {
            for (const listener of filesListenerRef.current) listener(msg);
            return;
          }
          if (msg.type === "file_preview" && msg.directory && !msg.error) {
            const current = stateRef.current;
            const artifact = current.artifact;
            if (artifact && msg.sid && artifact.sid === msg.sid && artifact.requestId === msg.request_id) {
              dispatch({ type: "clear_artifact" });
              setFileBrowser({ sid: msg.sid, machineId, engine: engineRef.current, space: spaceRef.current,
                path: msg.path, preview: false, id: uuid() });
            }
            return;
          }
          if (msg.type === "agent_settings") {
            agentSettingsListenerRef.current?.(msg);
            return;
          }
          if (msg.type === "agent_detail") {
            for (const listener of agentDetailListenerRef.current) listener(msg);
            // Requester-scoped details never belong in the conversation
            // reducer or another browser's side panel.
            return;
          }
          if (msg.type === "session_list" && normalizedListedSessions) {
            dispatch({ type: "event", event: {
              ...msg, sessions: normalizedListedSessions,
            }, ownership });
          } else if (msg.type === "history" && !msg.before && msg.turns && !msg.reset
              && msg.authoritative !== false && claudeDetailRefreshes.current.size
              && msg.session_id === stateRef.current.focusedSid) {
            const turns = msg.turns.map(turn => {
              const key = [msg.session_id, turn.id].join("\u0000");
              const pending = claudeDetailRefreshes.current.get(key);
              if (!pending || pending.revision === msg.revision || pending.retryRevision
                  || pending.generation !== (msg.generation ?? null)) return turn;
              // Only restore a turn present in the authoritative replacement.
              // ProcessTimeline requests page one once the reducer accepts it.
              pending.retryRevision = msg.revision;
              return { ...turn, detailRestoreOpen: true };
            });
            dispatch({ type: "event", event: { ...msg, turns }, ownership });
          } else {
            dispatch({ type: "event", event: msg, ownership });
          }
          if (msg.type === "history" && !msg.before
              && msg.authoritative !== false
              && settledHistoryCausalKey) {
            settleTerminalHistoryRepair(
              msg.session_id, settledHistoryCausalKey);
          }
          if (settlesContextRequest && msg.type === "error"
              && msg.code === "busy" && msg.sid) {
            // The reducer first converts this exact request into a deferred
            // intent. If the UI already saw idle before the runner finished its
            // finalizer, there will be no second idle frame to wake it; retry a
            // few times with backoff instead of polling indefinitely.
            scheduleDeferredClaudeContextRefresh(
              msg.sid, ownership?.engine, true);
          }
          if (msg.sid && completesStatusRequest
              && deferredStatusRefreshRef.current.delete(msg.sid)) {
            const requestId = ws.sendGetStatusTo(msg.sid);
            if (requestId) {
              dispatch({
                type: "begin_status_request",
                sid: msg.sid,
                requestId,
              });
            }
          }
          // Account quota belongs to the Codex daemon generation, not the
          // transcript. Refresh after the authoritative idle boundary so an
          // account-switch restart has finished before we read the new limits.
          if (msg.type === "state" && msg.state === "idle" && msg.sid) {
            const session = stateRef.current.sessions.find(
              (candidate) => candidate.session_id === msg.sid);
            const eventEngine = session?.engine
              ?? (stateRef.current.focusedSid === msg.sid
                ? engineRef.current : undefined);
            if (eventEngine === "codex" || eventEngine === "claude") {
              if (stateRef.current.runtimes[msg.sid]?.statusRequestId) {
                deferredStatusRefreshRef.current.add(msg.sid);
              } else {
                const requestId = ws.sendGetStatusTo(msg.sid);
                if (requestId) {
                  dispatch({
                    type: "begin_status_request",
                    sid: msg.sid,
                    requestId,
                  });
                }
              }
            }
            if (eventEngine === "claude") {
              // TurnEnd is emitted before the wrapper releases its query lock.
              // Retry only after the following authoritative idle frame has
              // reached the reducer; otherwise the refresh can race that
              // release, receive busy, and wait forever for another TurnEnd.
              scheduleDeferredClaudeContextRefresh(msg.sid, "claude");
            }
          }
          if (msg.type === "wrapper_reconnected") {
            finishSearchMode(undefined);
            deferRecoveredForkHistory(msg.generation);
            resetGeminiQuota();
            skillCatalogsRef.current = {};
            setSkillCatalogs({});
            setSkillCatalogErrors({});
            skillCatalogRequestsRef.current?.resetReads();
            const extensionScope = capabilitiesScopeRef.current;
            if (extensionScope) requestSkillCatalog(extensionScope, true);
            const focusedSkills = focusedSkillScopeRef.current;
            if (!stateRef.current.newChat && focusedSkills?.cwd) {
              requestSkillCatalog(focusedSkills, true);
            }
            ws.sendListSessions(engineRef.current, spaceRef.current);
            if (spaceRef.current === "work") {
              ws.sendGetWorkDashboard(engineRef.current);
            }
            ws.sendGetModels("codex");
            const currentSid = stateRef.current.focusedSid;
            if (currentSid) requestHistory(
              currentSid, undefined, HISTORY_INITIAL_PAGE, msg.generation);
          }
          // Use the Wrapper's cached totals. It can confirm Claude's window
          // with one local summary after the first successful reply.
          if (msg.type === "turn_end" && msg.sid) {
            if (engineRef.current === "antigravity" && msg.sid.startsWith("agy@")
                && geminiProfileIdForSession(msg.sid) === "default") requestGeminiQuota(ws);
            const runtime = stateRef.current.runtimes[msg.sid];
            if (!runtime?.contextRefreshDeferred) {
              if (!runtime?.contextRequestId && !contextRequestLaunches.has(msg.sid)) {
                sendContextRequestTo(msg.sid, false, ws);
              } else if ((ownership?.engine ?? engineRef.current) === "claude") {
                // A read that began before the result may still have the
                // provisional window. Coalesce replies behind that read.
                pendingClaudeTurnReads.add(msg.sid);
              }
            }
            if (sessionActivityPendingRef.current.delete(msg.sid)) {
              const listed = Object.values(sessionListsBySurfaceRef.current)
                .flat().find((session) => session.session_id === msg.sid);
              ws.sendListSessions(
                (listed?.engine as Engine | undefined) ?? engineRef.current,
                listed?.space ?? spaceRef.current,
              );
            }
            const session = stateRef.current.sessions.find(
              (candidate) => candidate.session_id === msg.sid);
            if (session?.space === "work"
                || (spaceRef.current === "work" && stateRef.current.focusedSid === msg.sid)) {
              ws.sendGetWorkArtifacts(
                (session?.engine as Engine | undefined) ?? engineRef.current, msg.sid);
            }
          }
        },
        onConnState: (s, detail) => {
          if (!acceptsLifecycle()) return;
          dispatch({ type: "conn", connState: s, detail });
          if (s !== "connected") {
            pendingClaudeTurnReads.clear();
            queryRecovery.disconnect();
            resetGeminiQuota();
            turnFileRequestsRef.current.clear();
            goalApiRef.current?.reset();
            dshApi.reset();
            skillCatalogRequestsRef.current?.resetReads();
            // The fork result is authoritative only for this live connection.
            // A reconnect will obtain a fresh native SessionList, so do not
            // preserve a synthetic child indefinitely across disconnects.
            clearForkFocusLease(false);
          }
          if (s === "connected") {
            deferRecoveredForkHistory();
            setSkillCatalogErrors({});
            goalRecoveryRequestsRef.current.clear();
            goalRequestScopeByIdRef.current.clear();
            // Recovery preamble replay happens before this callback. Forget
            // both halves of the old-socket correlation together, then let
            // the focused Goal's fresh GetGoal response deliberately enqueue
            // a new idempotent migration. Keeping only the in-flight key would
            // suppress that retry forever when the replay returns an Error.
            resetGoalDismissMigrationTracking(
              goalDismissMigrationsRef.current,
              goalDismissMigrationByRequestRef.current,
            );
            recoverableReads.clear();
            historyPrefetchRef.current?.clear();
            settleCancelledHistoryBrowse(
              historyRequestsRef.current.beginConnection());
            clearHistoryDetailRequests();
            notificationListRequestRef.current = null;
            bumpNotificationListRevision();
            ws.sendListSessions(engineRef.current, spaceRef.current);
            if (spaceRef.current === "work") {
              ws.sendGetWorkDashboard(engineRef.current);
              const currentSid = stateRef.current.focusedSid;
              if (currentSid) ws.sendGetWorkArtifacts(engineRef.current, currentSid);
            }
            // Always fetch codex's catalog, not just when codex is the active engine:
            // the engine pill switches instantly and must render real models/efforts.
            // The wrapper caches it, so a refresh doesn't respawn an app-server.
            ws.sendGetModels("codex");
          }
        },
        onAuthFail: () => {
          if (!acceptsLifecycle()) return;
          turnFileRequestsRef.current.clear();
          setAuthReady(false);
          clearLegacyAuthMarkers(localStorage);
          pendingCreateRef.current = null;
          createRequestsRef.current.clear();
          pendingSessionDeletes.current.clear();
          pendingBtwByParentRef.current.clear();
          pendingSessionForkRef.current = null;
          forkHistoryAfterFocus.current = null;
          pendingWorktreeForkRef.current = null;
          pendingSessionMigrationRef.current = null;
          clearForkFocusLease(false);
          setMigrateSession(null);
          setMigrateCreating(false);
          setMigrateError(null);
          activeBtwByParentRef.current.clear();
          btwRequestParentsRef.current.clear();
          historyInvalidationsRef.current.clear();
          historyInvalidationGenerationsRef.current.clear();
          historyCacheEpochRef.current.clear();
          historySessionListsRef.current = {};
          skillCatalogsRef.current = {};
          skillCatalogRequestsRef.current?.reset();
          setSkillCatalogs({});
          setSkillCatalogErrors({});
          setCapabilitiesByScope({});
          inlineImageAssetsRef.current.clear();
          historyImageAssetsRef.current.clear();
          bumpInlineImageRevision();
          bumpHistoryImageRevision();
          historyRequestsRef.current.clear();
          clearTurnNavigationReads();
          clearTurnNavigation();
          clearHistoryDetailRequests();
          historyPageScopesRef.current.clear();
          void historyPageCacheRef.current.clear();
          setBtwOpeningByParentSid({});
          btwDraftsRef.current.clear();
          questionDraftsRef.current.clear();
          asyncQuestions.clear();
          setCenteredBtwScopes([]);
          setForkingPointId(null);
          setForkWorktreeSession(null);
          setForkWorktreeCreating(false);
          setForkWorktreeError(null);
          setGoalUiByScope({});
          setStatusOpenSid(null);
          setUsageActivityOpen(false);
          setWorkArtifactsOpen(false);
          setWorkArtifactsBySid({});
          setCompletionReceipts({});
          btwCompletionsRef.current.clear();
          dispatch({ type: "reset" });
          setPinnedPanel(null);
          setPinJump(null);
          setPinNotice("");
          setPinAccount(undefined);
          setAuthed(false);
          void (async () => {
            try { await import("./cache").then((module) => module.clearCache()); }
            catch { /* best-effort local cleanup */ }
            setAuthReady(true);
          })();
        },
        onCommandError: (detail) => {
          if (!acceptsLifecycle()) return;
          dispatch({ type: "command_error", detail });
        },
        onSessionOpen: (sid, requestId) => {
          if (!acceptsLifecycle()) return;
          dispatch({ type: "begin_session_open", sid, requestId });
        },
        onOutboxChanged: (protectedSids) => {
          if (!acceptsLifecycle()) return;
          dispatch({ type: "prune_runtimes", protectedSids, budget: WEB_RESOURCE_PROFILES[browserResourceMode()] });
        },
        onCommandCompleted: (commandId) => {
          if (!acceptsLifecycle()) return;
          rewind.onCompletedRef.current(commandId);
          setPermissionProfileRequests((current) =>
            Object.values(current).includes(commandId)
              ? Object.fromEntries(Object.entries(current)
                .filter(([, id]) => id !== commandId))
              : current);
        },
        onWrapperGenerationChanged: () => {
          if (!acceptsLifecycle()) return;
          resetGeminiQuota();
          turnFileRequestsRef.current.clear();
          setAgentPanel(null);
          agentDetailListenerRef.current.clear();
          clearHistoryDetailRequests();
          inlineImageAssetsRef.current.clear();
          historyImageAssetsRef.current.clear();
          bumpInlineImageRevision();
          bumpHistoryImageRevision();
          setCompletionReceipts(discardBtwCompletionReceipts);
          btwCompletionsRef.current.clear(machineId);
          btwDraftsRef.current.clear();
          questionDraftsRef.current.clear();
          setCenteredBtwScopes([]);
          if (Object.keys(stateRef.current.btwByParentSid).length > 0
              || stateRef.current.btwRevision > 0
              || pendingBtwByParentRef.current.size > 0
              || activeBtwByParentRef.current.size > 0
              || btwRequestParentsRef.current.size > 0) {
            pendingBtwByParentRef.current.clear();
            activeBtwByParentRef.current.clear();
            btwRequestParentsRef.current.clear();
            setBtwOpeningByParentSid({});
            dispatch({ type: "clear_all_btw" });
            dispatch({ type: "command_error",
              detail: "服务已重新连接，临时 /btw 会话已关闭，请重新打开。" });
          }
        },
      }, machineId);
      effectWs = ws;
      ws.setSurface(engineRef.current, spaceRef.current);
      ws.setFocusedSid(stateRef.current.focusedSid, engineRef.current, spaceRef.current);
      // Seed both transport and reducer watermarks before Hello. This prevents
      // an older replay/snapshot from reviving a lock already superseded in the
      // last authoritative control snapshot.
      ws.seedReplayState(seeded.cursors, seeded.generations, seeded.controls);
      for (const [sid, control] of Object.entries(seeded.controls)) {
        dispatch({
          type: "hydrate_cache", sid, turns: [], revision: null,
          generation: seeded.generations[sid] ?? control.generation, control,
        });
      }
      wsRef.current = ws;
      ws.setMaintenance(appUpdatesRef.current.maintenance);
      ws.start();
    })();

    return () => {
      cancelled = true;
      if (wsLifecycleEpochRef.current === lifecycleEpoch) {
        wsLifecycleEpochRef.current += 1;
      }
      effectWs?.stop();
      finishSearchMode(undefined);
      if (wsRef.current === effectWs) wsRef.current = null;
      historyRequests.clear();
      clearHistoryDetailRequests();
      clearTurnNavigationReads();
      historyPrefetchRef.current?.clear();
      turnFileRequests.clear();
      recoverableReads.clear();
      contextRequestLaunches.clear();
      pendingClaudeTurnReads.clear();
      contextDeferredRetryAttempts.clear();
    };
  }, [
    acceptSkillCatalog,
    acceptGeminiQuota,
    asyncQuestions,
    dshApi,
    authed,
    hasSelectedDevice,
    webUpdate.check,
    clearForkFocusLease,
    clearHistoryDetailRequests,
    clearTurnNavigation,
    clearTurnNavigationReads,
    finishSearchMode,
    installBrowseHistoryPage,
    invalidateHistoryPageScopes,
    machineId,
    queryRecovery,
    persistGoalUiPreferences,
    requestHistory,
    requestGeminiQuota,
    requestSkillCatalog,
    resetGeminiQuota,
    sendContextRequestTo,
    setBtwOpeningFor,
    setSidebarOpen,
    settleCancelledHistoryBrowse,
    settleTerminalHistoryRepair,
    startForkFocusLease,
    rewind.onEventRef,
    rewind.onCompletedRef,
  ]);

  // Land on the preferred/recent session only after an accepted list for the
  // active engine+space arrives. Background snapshots never pick focus.
  useEffect(() => {
    if (sessionNavigationTarget) return;
    if (didInitFocusRef.current || !wsRef.current) return;
    const surfaceKey = `${spaceRef.current}:${engineRef.current}`;
    const focusScopeKey = sessionScopeKey(
      machineId, engineRef.current, spaceRef.current);
    if (!authoritativeSurfaceListsRef.current.has(surfaceKey)) return;
    // A directory chosen in New Chat is an explicit user destination. A
    // reconnect/list refresh may validate the catalog, but it must not navigate
    // away from that draft. Cold surface restoration clears the old surface's
    // draft first, so it is deliberately excluded from this guard.
    if (state.newChat?.cwdSource === "explicit"
        && restoringSurfaceScope !== focusScopeKey) {
      preferredSurfaceFocusRef.current = null;
      didInitFocusRef.current = true;
      return;
    }
    if (state.sessions.length === 0) {
      preferredSurfaceFocusRef.current = null;
      didInitFocusRef.current = true;
      const current = stateRef.current;
      if (!current.newChat) {
        const inheritedCwd = current.cwdByScope[focusScopeKey];
        dispatch({
          type: "enter_new_chat",
          cwd: inheritedCwd || "~",
          cwdSource: inheritedCwd ? "inherited" : "default",
          claudeProfileId: engineRef.current === "claude"
            ? current.claudeProfileByScope[focusScopeKey]
              ?? current.defaultClaudeProfileId
            : null,
          codexProfileId: engineRef.current === "codex"
            ? current.codexProfileByScope[focusScopeKey]
              ?? current.defaultCodexProfileId
            : null,
        });
      }
      setRestoringSurfaceScope((scope) => (
        scope === focusScopeKey ? null : scope
      ));
      return;
    }
    const preferred = preferredSurfaceFocusRef.current?.key === focusScopeKey
      ? state.sessions.find((session) => (
          session.session_id === preferredSurfaceFocusRef.current?.sid
          && (session.space ?? "code") === spaceRef.current
          && (session.engine ?? "claude") === engineRef.current
        ))
      : undefined;
    const resumeRequired = preferredSurfaceFocusRef.current?.key === focusScopeKey
      && preferredSurfaceFocusRef.current.resumeRequired === true;
    preferredSurfaceFocusRef.current = null;
    const latest = preferred ?? selectSurfaceSession(state.sessions);
    didInitFocusRef.current = true;
    // A device view has painted before its new transport could resume it.
    // Warm surface switches already resumed their session synchronously.
    if (latest && (latest.session_id !== state.focusedSid || resumeRequired)) {
      dispatch({ type: "exit_new_chat" });
      dispatch({ type: "focus_session", sid: latest.session_id });
      const latestEngine = (latest.engine as Engine) || engineRef.current;
      wsRef.current.setFocusedSid(latest.session_id, latestEngine, spaceRef.current);
      resumeListedSession(
        latest, latestEngine, spaceRef.current, wsRef.current);
    }
    setRestoringSurfaceScope((scope) => (
      scope === focusScopeKey ? null : scope
    ));
  }, [
    machineId,
    sessionNavigationTarget,
    restoringSurfaceScope,
    state.newChat,
    state.sessions,
    state.focusedSid,
    resumeListedSession,
  ]);

  // Direct sidebar selection and newly-created sessions both update the
  // per-surface bookmark. A later Work/Code or engine toggle can therefore
  // restore the exact view without relying on whichever list row happens to be
  // newest at that moment.
  useEffect(() => {
    if (!ownsDeviceState || !focusedSid || state.newChat) return;
    const selected = state.sessions.find((session) => session.session_id === focusedSid);
    if (!selected) return;
    const selectedEngine = (selected.engine as Engine | undefined) ?? engine;
    const selectedSpace: Space = selected.space === "work" ? "work" : "code";
    lastFocusBySurfaceRef.current[
      sessionScopeKey(machineId, selectedEngine, selectedSpace)
    ] = focusedSid;
  }, [focusedSid, ownsDeviceState, state.newChat, state.sessions, engine, machineId]);

  // Warm the cwd/account-scoped Skill catalog when a session becomes usable.
  // Composer completion then reads memory synchronously; an expired entry stays
  // visible while this refresh runs in the background.
  useEffect(() => {
    if (!authed || !focusedSid || state.newChat
        || !capabilityCwd || state.connState !== "connected"
        || !state.wrapperOnline) return;
    requestSkillCatalog({
      key: focusedSkillCatalogKey,
      engine: focusedEngine,
      space,
      cwd: capabilityCwd,
      skillsOnly: true,
      claudeProfileId: focusedClaudeProfileId,
      codexProfileId: focusedCodexProfileId,
      sid: focusedSid,
    });
  }, [
    authed,
    capabilityCwd,
    focusedClaudeProfileId,
    focusedEngine,
    focusedCodexProfileId,
    focusedSid,
    focusedSkillCatalogKey,
    requestSkillCatalog,
    space,
    state.connState,
    state.newChat,
    state.wrapperOnline,
  ]);

  const refreshCapabilities = useCallback(() => {
    if (!capabilitiesScope || state.connState !== "connected" || !state.wrapperOnline) return;
    setCapabilitiesLoading(true);
    const requested = requestSkillCatalog(capabilitiesScope, true);
    if (!requested && !skillCatalogRequestsRef.current?.hasPendingRead(capabilitiesScope.key, false)
        && !skillCatalogRequestsRef.current?.hasPendingMutation(capabilitiesScope.key)) {
      setCapabilitiesLoading(false);
    }
  }, [capabilitiesScope, requestSkillCatalog, state.connState, state.wrapperOnline]);
  const openExtensions = (kind: EngineCapabilityKind | "all") => {
    setCapabilitiesKind(kind);
    setCapabilitiesOpen(true);
  };

  // An open Extensions sheet follows the visible authorization scope. Switching
  // device, engine, space, or cwd must fetch that scope instead of retaining a
  // report from the previously visible session.
  useEffect(() => {
    if (capabilitiesOpen && authed) refreshCapabilities();
  }, [authed, capabilitiesOpen, refreshCapabilities]);

  // Keep a long-lived tab bounded without evicting anything that can still be
  // acted on. ACK callbacks run the same prune when an outbox target becomes
  // reclaimable; otherwise an idle runtime protected during retry would linger.
  const lastPreviewLimit = useRef(budget.previews);
  useEffect(() => {
    // Navigation and completions already applied this limit in the reducer.
    const shrinking = lastPreviewLimit.current > budget.previews;
    lastPreviewLimit.current = budget.previews;
    if (!shrinking && Object.keys(state.runtimes).length <= budget.runtimes) return;
    dispatch({
      type: "prune_runtimes", budget,
      protectedSids: wsRef.current?.pendingSessionIds() ?? [],
    });
  }, [budget, state.runtimes, focusedSid, state.btwByParentSid, state.artifact?.sid]);

  // Persist the focused session's turns to IndexedDB (Phase-2 will write through
  // background sessions too). Coalesced in cache.ts.
  useEffect(() => {
    const sid = rt.ccSessionId;
    const revision = rt.historyRevision;
    if (!authed || !ownsDeviceState || !sid || !revision
        || historyInvalidationsRef.current.has(sid)
        || isHistoryRecoveryPending(state.historyRecovery, sid)) return;
    let cancelled = false;
    const ws = wsRef.current;
    import("./cache").then(({ saveSession, cacheableTurns }) => {
      if (cancelled) return;
      const live = ws?.lastSeqFor(sid) || 0;
      saveSession(
        sid, cacheableTurns(rt.turns, rt.acceptanceQuery), live, revision,
        ws?.generationFor(sid),
        rt.control,
        rt.historyHeadKnown && !rt.hasMore && !rt.historyInvalidated,
        machineId,
        rt.historyContinuityRevision ?? undefined,
      );
    });
    return () => { cancelled = true; };
  }, [
    authed, machineId, ownsDeviceState,
    focusedSid, rt.turns, rt.acceptanceQuery, rt.ccSessionId, rt.historyRevision, rt.historyContinuityRevision, rt.control,
    rt.historyHeadKnown, rt.hasMore, rt.historyInvalidated,
    state.historyRecovery,
  ]);

  // Race the small authoritative newest page with IndexedDB. A healthy local
  // projection still paints immediately, but a slow/blocked IDB open must never
  // delay the wrapper's four-turn response. hydrate_cache only fills an empty
  // runtime, so whichever source wins cannot clobber the other. A 6s fallback
  // clears the spinner only when both cache and wrapper stay silent.
  useEffect(() => {
    const sid = focusedSid;
    if (!ownsDeviceState || !sid) return;
    let cancelled = false;
    let requestFrame: number | null = null;
    const cacheEpoch = historyCacheEpochRef.current.get(sid) ?? 0;
    if (state.connState === "connected") {
      requestFrame = window.requestAnimationFrame(() => {
        requestFrame = null;
        if (!cancelled) {
          requestHistory(sid, undefined, HISTORY_INITIAL_PAGE);
        }
      });
    }
    void import("./cache").then(({ loadSession }) => loadSession(sid, machineId)).then((cached) => {
      const valid = !cancelled
          && cacheEpoch === (historyCacheEpochRef.current.get(sid) ?? 0)
          && !historyInvalidationsRef.current.has(sid)
          && cached && Array.isArray(cached.turns)
          && (cached.turns.length || cached.control
            || cached.historyAtStart === true);
      if (valid && cached) {
        dispatch({
          type: "hydrate_cache", sid,
          turns: (cached.turns as Turn[]).map((turn) => ({
            ...turn, detailLoading: false,
          })),
          revision: cached.revision,
          continuityRevision: cached.continuityRevision,
          generation: cached.generation ?? cached.control?.generation,
          control: cached.control,
          historyAtStart: cached.historyAtStart === true,
        });
      }
    });
    const t = window.setTimeout(() => dispatch({
      type: "hydrate_cache", sid, turns: [], revision: null,
    }), 6000);
    return () => {
      cancelled = true;
      window.clearTimeout(t);
      if (requestFrame != null) window.cancelAnimationFrame(requestFrame);
    };
  }, [machineId, ownsDeviceState, focusedSid, requestHistory, state.connState]);

  // An unfocused "/" focuses the composer; a second press types normally.
  // Cmd/Ctrl+B => toggle sidebar; Cmd/Ctrl+Shift+B => open latest turn's diff.
  useEffect(() => {
    if (!authed) return;
    const hasOtherOverlay = (owner: Element | null) => [...document.querySelectorAll<HTMLElement>(
      '[role="dialog"], [aria-modal="true"], dialog[open], [role="menu"]',
    )].some(node => node !== owner && !node.closest("[inert]") && node.getClientRects().length);
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || e.keyCode === 229 || e.repeat) return;
      if (pinnedTurnsShortcut(e, navigator.platform)) {
        if (!hasOtherOverlay(document.querySelector(".pinned-turns-panel"))
            && shortcutRef.current.togglePinnedTurns()) e.preventDefault();
        return;
      }
      if (e.key === "/" && !e.metaKey && !e.ctrlKey && !e.altKey) {
        // Only centered BTW owns this shortcut; a docked chat leaves it to main.
        const panel = document.querySelector('.btw-panel[aria-modal="true"]');
        if (e.composedPath().some((target) => target instanceof HTMLElement
              && (target.matches("input, textarea, select, [role=textbox]")
                || target.isContentEditable))
            || hasOtherOverlay(panel)) return;
        const input = (panel ?? document).querySelector<HTMLTextAreaElement>(
          `textarea[${panel ? "data-btw-composer" : "data-chat-composer"}]:not(:disabled):not([readonly])`);
        if (input) {
          e.preventDefault();
          input.focus({ preventScroll: true });
        }
        return;
      }
      if (e.altKey && (e.metaKey || e.ctrlKey) && !e.shiftKey && e.code === "KeyS"
          && shortcutRef.current.newDshSidechat && !e.getModifierState("AltGraph")
          && !hasOtherOverlay(document.querySelector('.btw-panel[aria-modal="true"]'))) {
        e.preventDefault();
        if (!e.repeat) shortcutRef.current.newDshSidechat();
        return;
      }
      if (!(e.metaKey || e.ctrlKey) || e.altKey) return;
      const k = e.key.toLowerCase();
      if (k === "b" && document.querySelector(".settings-center")) return;
      // Let a nested picker/confirmation finish before moving its owner panel.
      if ((k === "e" || k === "k") && e.shiftKey
          && hasOtherOverlay(document.querySelector('.btw-panel[aria-modal="true"]')
            ?? document.querySelector('.right-panel-frame[aria-modal="true"]'))) return;
      if (k === "b" && e.shiftKey) {           // diff (shared right slot)
        e.preventDefault();
        const latest = shortcutRef.current;
        if (latest.artifact?.kind === "gitdiff" && latest.rightView === "diff") dispatch({ type: "clear_artifact" });
        else latest.getDiff("");
      } else if (k === "b") {                    // toggle sidebar
        e.preventDefault();
        setSidebarOpen((v) => !v);
      } else if (k === "k" && e.shiftKey) {      // /btw side panel (shared right slot)
        if (!shortcutRef.current.btwAvailable) return;
        e.preventDefault();
        const latest = shortcutRef.current;
        if (document.querySelector('.btw-panel[aria-modal="true"]')
            || (btwPanelVisibleRef.current && latest.rightView === "btw")) {
          latest.collapseBtw();
        }
        else latest.openBtw();
      } else if (k === "e" && e.shiftKey) {
        if (!shortcutRef.current.btwAvailable) return;
        e.preventDefault();
        shortcutRef.current.toggleCenteredBtw();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [authed, setSidebarOpen]);

  const setPerm = useCallback((perm: string) => {
    if (focusedEngine === "antigravity" && focusedSid) wsRef.current?.sendAntigravityOption(focusedSid, "mode", perm);
    else if (focusedEngine === "dsh" && focusedSid) wsRef.current?.sendDshControl(focusedSid, "permission", perm);
    else wsRef.current?.sendSetPerm(perm);
  }, [focusedEngine, focusedSid]);

  // Shift+Tab follows each engine's real mode control: Claude cycles permission
  // modes; Codex toggles collaboration mode without touching approvalPolicy.
  useEffect(() => {
    if (!authed) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || stateRef.current.newChat) return;
      if (e.key === "Tab" && e.shiftKey) {
        e.preventDefault();
        if ((rt.control && sessionControlLocksInput(rt.control))
            || (!rt.control && rt.external)) return;
        if (focusedEngine === "codex") {
          setCollaborationMode(
            rt.collaborationMode === "plan" ? "default" : "plan");
          return;
        }
        const modes = focusedEngine === "dsh"
          ? (rt.dsh?.permissions ?? []).filter(p => p.value !== "custom").map(p => p.value)
          : focusedEngine === "antigravity"
          ? (rt.antigravity?.options.find(option => option.category === "mode")?.choices ?? []).map(choice => choice.value)
          : permsFor(focusedEngine).map((p) => p.id);
        if (!modes.length) return;
        const current = modes.indexOf(rt.perm);
        setPerm(modes[current < 0 ? 0 : (current + 1) % modes.length]);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [authed, focusedSid, rt.perm, rt.collaborationMode, rt.control,
    rt.external, rt.dsh?.permissions, rt.antigravity?.options, focusedEngine, setPerm]);

  const compactHistory = compactProcess(focusedEngine, appearance.processAppearance);
  const requestHistoryTurnDetail = useCallback((
    displayTurnId: string, before?: string | null,
    autoLoad = false,
    includeBrowseProjection = true,
  ): boolean => {
    const current = stateRef.current;
    const ws = wsRef.current;
    const sid = current.focusedSid;
    const runtime = sid ? current.runtimes[sid] : null;
    if (!ws || current.connState !== "connected" || !current.wrapperOnline
        || !sid || !runtime?.historyRevision || runtime.historyInvalidated) return false;
    const browse = includeBrowseProjection && current.historyBrowse?.sid === sid
      ? current.historyBrowse : null;
    const matches = (turn: Turn) => turn.id === displayTurnId
      || canonicalTurnId(turn) === displayTurnId;
    const pageTurn = (browse?.turns ?? runtime.turns).find(matches);
    const { source, rows } = archiveRef.current;
    const archiveTurn = !pageTurn && includeBrowseProjection && source?.cacheScope.sid === sid
      && source.cacheScope.revision === runtime.historyRevision && source.generation === runtime.historyGeneration
      ? rows?.find(matches) : undefined;
    const displayed = pageTurn ?? archiveTurn;
    if (!displayed) return false;
    const turnId = canonicalTurnId(displayed);
    const scope = historyPageScopeFor(
      sid, runtime.historyRevision, focusedEngine, space);
    const projection = archiveTurn && source ? {
      scopeKey: source.scopeKey, viewId: source.key, revision: runtime.historyRevision,
      windowEpoch: current.archiveDetails?.windowEpoch ?? 0,
    } : browse;
    const context: HistoryDetailRequestContext = projection
      ? {
          target: "browse",
          scopeKey: projection.scopeKey,
          sid,
          revision: projection.revision,
          turnId,
          before,
          viewId: projection.viewId,
          windowEpoch: projection.windowEpoch,
        }
      : {
          target: "runtime",
          scopeKey: historyPageCacheScopeKey(scope),
          sid,
          revision: runtime.historyRevision,
          turnId,
          before,
          autoLoad,
        };
    const registration = historyDetailRequestsRef.current.register(context);
    if (!registration.accepted) return false;
    const sent = !registration.send || ws.sendGetTurnDetail(sid, turnId, context.revision, before);
    if (!sent) {
      historyDetailRequestsRef.current.cancel(context);
      return false;
    }
    if (context.target === "browse") {
      dispatch({
        type: "history_browse_detail_requested",
        sid,
        scopeKey: context.scopeKey,
        revision: context.revision,
        viewId: context.viewId,
        windowEpoch: context.windowEpoch,
        turnId,
        before,
        archiveTurn,
        // Only the expanded response knows whether it needs more of the
        // native turn. Do not start a second, view-wide read loop.
        autoLoad: compactHistory ? autoLoad : undefined,
      });
    } else {
      dispatch({
        type: "turn_detail_requested", sid, revision: context.revision,
        turnId, before, autoLoad,
      });
    }
    return true;
  }, [compactHistory, focusedEngine, historyPageScopeFor, space]);
  const loadHistoryTurnDetail = useCallback((
    displayTurnId: string, before?: string | null,
    autoLoad = false,
  ) => requestHistoryTurnDetail(
    displayTurnId, before, autoLoad, true), [requestHistoryTurnDetail]);
  const loadRuntimeTurnDetail = useCallback((
    displayTurnId: string, before?: string | null,
    autoLoad = false,
  ) => requestHistoryTurnDetail(
    displayTurnId, before, autoLoad, false), [requestHistoryTurnDetail]);
  useEffect(() => {
    const current = stateRef.current;
    const sid = current.focusedSid;
    const runtime = sid ? current.runtimes[sid] : null;
    if (!sid || !runtime || current.newChat
        || current.historyBrowse?.sid === sid
        || current.connState !== "connected" || !current.wrapperOnline
        || !runtime.syncReady || !runtime.historyHeadKnown
        || runtime.historyInvalidated || !runtime.historyRevision) return;
    const request = nextActiveDetailRequest(
      runtime.turns,
      runtime.historyNewestId,
      runtime.state !== "idle" || runtime.mirroredRunning,
      engineRef.current === "claude" ? runtime.liveOwner?.turnId : undefined,
    );
    if (!request) return;
    // One newest page establishes the immutable source snapshot. Older pages
    // stay behind the existing explicit pagination controls while live tail
    // frames continue merging independently into the same turn.
    loadRuntimeTurnDetail(request.turnId, request.before, false);
  }, [
    loadRuntimeTurnDetail,
    state.connState,
    state.focusedSid,
    state.historyBrowse,
    state.newChat,
    state.runtimes,
    state.wrapperOnline,
  ]);
  useEffect(() => {
    if (!activeDeviceOnline) return;
    const current = stateRef.current;
    const sid = current.focusedSid;
    const runtime = sid ? current.runtimes[sid] : null;
    if (!sid || !runtime || current.historyBrowse?.sid === sid) return;
    // Restore only the newest affected row and only its newest detail page.
    // Older rows retain their instant cached projection until the user opens
    // them, avoiding a refresh-triggered multi-megabyte pagination cascade.
    const target = [...runtime.turns].reverse().find((turn) =>
      turn.detailRestorePending === true && turn.detailLoading !== true);
    if (!target) return;
    loadHistoryTurnDetail(target.id, undefined, false);
  }, [activeDeviceOnline, loadHistoryTurnDetail, state.historyBrowse, state.runtimes,
    state.focusedSid]);
  useEffect(() => {
    if (!activeDeviceOnline) return;
    const current = stateRef.current;
    const sid = current.focusedSid;
    const runtime = sid ? current.runtimes[sid] : null;
    if (!sid || !runtime) return;
    const turns = current.historyBrowse?.sid === sid
      ? current.historyBrowse.turns : runtime.turns;
    const next = nextAutoLoadDetailTurn(turns)
      ?? (archiveDetails && nextAutoLoadDetailTurn(archiveDetails.turns));
    if (!next) return;
    loadHistoryTurnDetail(next.turnId, next.before);
  }, [activeDeviceOnline, archiveDetails, loadHistoryTurnDetail, state.historyBrowse, state.runtimes,
    state.focusedSid]);

  // Wait for the matching response to settle in the reducer, including when
  // TurnEnd and ContextReport arrive in the same WebSocket batch.
  useEffect(() => {
    const pending = pendingClaudeTurnReadsRef.current;
    for (const sid of pending) {
      const runtime = state.runtimes[sid];
      if (runtime?.contextRequestId || contextRequestLaunchesRef.current.has(sid)) continue;
      pending.delete(sid);
      if (runtime && !runtime.contextRefreshDeferred) sendContextRequestTo(sid, false);
    }
  }, [state.runtimes, sendContextRequestTo]);

  // Prime the ring as soon as the focused session is usable. Previously the
  // first read only happened when the user opened the popover or a turn ended,
  // so a freshly loaded/restored session misleadingly painted an empty ring.
  // wrapperOnline deliberately gates reconnects until snapshot/replay proves
  // that the replacement wrapper has finished restoring resident sessions.
  useEffect(() => {
    if (!authed || !focusedSid || state.newChat || otherCodexWriter
        || focusedSession?.tag === "archived"
        || state.connState !== "connected" || !state.wrapperOnline) return;
    const contextRuntime = stateRef.current.runtimes[focusedSid];
    const deferred = contextRuntime?.contextRefreshDeferred === true;
    if (!contextRuntime?.contextRequestId
        && (!deferred || focusedEngine === "claude" && contextRuntime?.state === "idle")) {
      // A resumed Claude child has no capacity cache until its first native
      // summary. The Wrapper selects its safe local read, including while busy.
      sendContextRequestTo(focusedSid, deferred || focusedEngine === "claude"
        && (contextRuntime?.contextReport?.max_tokens ?? 0) <= 0);
    }
    // Poll cached totals during long turns. Request an explicit Claude read
    // only if this generation's capacity is still missing.
    if (focusedEngine !== "codex" && focusedEngine !== "claude") return;
    const timer = window.setInterval(() => {
      const runtime = stateRef.current.runtimes[focusedSid];
      if (document.visibilityState === "visible"
          && runtime?.state === "running") {
        sendContextRequestTo(focusedSid, focusedEngine === "claude"
          && !runtime.contextRefreshDeferred
          && (runtime.contextReport?.max_tokens ?? 0) <= 0);
      }
    }, 5000);
    return () => window.clearInterval(timer);
  }, [
    authed,
    focusedEngine,
    focusedSession?.tag,
    focusedSid,
    otherCodexWriter,
    sendContextRequestTo,
    state.connState,
    state.newChat,
    state.wrapperOnline,
  ]);

  const refreshStatus = useCallback(() => {
    if (!focusedSid || isCodeOnlyEngine(focusedEngine)) return;
    const current = stateRef.current;
    if (current.sessions.find(
      (session) => session.session_id === focusedSid)?.tag === "archived") return;
    if (current.runtimes[focusedSid]?.statusRequestId) return;
    const requestId = wsRef.current?.sendGetStatus();
    if (requestId) {
      dispatch({ type: "begin_status_request", sid: focusedSid, requestId });
    }
  }, [focusedSid, focusedEngine]);
  const consumeResetCredit = useCallback((creditId?: string | null) => {
    if (!focusedSid || focusedEngine !== "codex") return false;
    const current = stateRef.current;
    const runtime = current.runtimes[focusedSid];
    const session = current.sessions.find(
      (candidate) => candidate.session_id === focusedSid);
    if (
      current.newChat
      || session?.tag === "archived"
      || !runtime
      || runtime.state !== "idle"
      || runtime.statusRequestId
      || runtime.statusError
      || current.connState !== "connected"
      || !current.wrapperOnline
    ) return false;
    const requestId = wsRef.current?.sendConsumeRateLimitResetCredit(
      focusedSid, creditId) ?? null;
    if (requestId) {
      dispatch({
        type: "begin_status_request",
        sid: focusedSid,
        requestId,
      });
    }
    return requestId !== null;
  }, [focusedEngine, focusedSid]);
  useEffect(() => {
    if (!authed || !focusedSid || state.newChat
        || archivedBrowse
        || (focusedEngine === "codex" && rt.state !== "idle")
        || state.connState !== "connected" || !state.wrapperOnline) return;
    refreshStatus();
    if (focusedEngine !== "claude") return;
    // Account reads do not use the chat reader. The Wrapper coalesces requests
    // across sessions/tabs; background pages need no periodic refresh.
    const refreshVisible = () => {
      if (document.visibilityState === "visible") refreshStatus();
    };
    const timer = window.setInterval(refreshVisible, 60_000);
    return () => {
      window.clearInterval(timer);
    };
  }, [authed, focusedSid, focusedEngine, state.newChat, archivedBrowse,
    state.connState, state.wrapperOnline, refreshStatus, rt.state]);

  const loadPreviewAsset = useCallback((file: string, previewId: string): boolean => {
    const artifact = stateRef.current.artifact;
    const targetSid = artifact?.sid;
    if (!targetSid || artifact.requestId !== previewId) return false;
    const requestId = uuid();
    const sourceDevice = artifact.fileSource?.device;
    if (sourceDevice) {
      const read = deviceFileRead.current;
      if (!read || read.id !== previewId || read.controller.signal.aborted) return false;
      const complete = (asset: Pick<PreviewAsset, "data" | "media_type" | "error">) => {
        if (read.controller.signal.aborted) return;
        dispatch({ type: "event", event: {
          ...asset, v: PROTOCOL_VERSION, type: "preview_asset", ts: Date.now() / 1000,
          sid: targetSid, path: file, preview_id: previewId, request_id: requestId,
        } });
      };
      dispatch({ type: "begin_preview_asset", sid: targetSid, path: file, previewId, requestId });
      if (!artifact.mediaId || !isAbsolutePreviewPath(file)) {
        complete({ error: "图片不可用，请在所选设备上重新打开文档" });
        return true;
      }
      void viewerRequest<PreviewAsset>(`/api/device-previews/${encodeURIComponent(sourceDevice.id)}`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: file, document_media_id: artifact.mediaId }),
        signal: read.controller.signal,
      }).then(result => {
        if (result.type !== "preview_asset") throw new Error("所选设备返回了无效的图片预览");
        complete(result);
      }).catch(reason => complete({ error: reason instanceof Error ? reason.message : "读取图片失败" }));
      return true;
    }
    if (!wsRef.current?.sendGetPreviewAsset(file, previewId, requestId, targetSid)) return false;
    dispatch({ type: "begin_preview_asset", sid: targetSid, path: file, previewId, requestId });
    return true;
  }, []);
  const evictPreviewAssets = useCallback((paths: string[], previewId: string) => {
    const sid = stateRef.current.artifact?.sid;
    if (sid) dispatch({ type: "evict_preview_assets", sid, paths, previewId });
  }, []);

  useEffect(() => {
    const artifact = state.artifact;
    const targetSid = artifact?.sid;
    if (!artifact || !targetSid) return;
    const assets = Object.values(artifact.assets ?? {});
    const authorization = artifact.authorization?.status === "granted"
      ? artifact.authorization
      : artifact.kind === "md" && assets.some(asset => asset.loading)
        ? undefined
        : assets.find(asset => asset.authorization?.status === "granted")?.authorization;
    if (!authorization) return;
    const ws = wsRef.current;
    const sent = authorization.operation === "file_preview"
      ? !!ws?.sendGetFilePreview(
        authorization.path,
        authorization.requestId,
        targetSid,
      )
      : !!authorization.previewId && !!ws?.sendGetPreviewAsset(
        authorization.path,
        authorization.previewId,
        authorization.requestId,
        targetSid,
      );
    dispatch({
      type: sent
        ? "preview_authorization_retry_started"
        : "preview_authorization_retry_failed",
      sid: targetSid,
      authorizationId: authorization.authorizationId,
      requestId: authorization.requestId,
    });
  }, [state.artifact]);

  useEffect(() => {
    const artifact = state.artifact;
    if (artifact?.kind !== "md" || !artifact.sid || !artifact.requestId) return;
    const [path, asset] = Object.entries(artifact.assets ?? {}).find(([, asset]) => asset.loading) ?? [];
    if (!path || !asset?.requestId) return;
    const action = { type: "expire_preview_asset" as const, sid: artifact.sid,
      path, previewId: artifact.requestId, requestId: asset.requestId };
    const timer = window.setTimeout(() => dispatch(action), 30_000);
    return () => window.clearTimeout(timer);
  }, [state.artifact]);

  const revealIndexedTurn = async (mark: TurnNavigationMark, hit?: SearchTarget["hit"]) => {
    if (!turnNavigationSource) return;
    const { key, cacheScope, scopeKey, generation } = turnNavigationSource;
    const { sid, revision } = cacheScope;
    const jump = {};
    turnNavigationJump.current = jump;
    navigationReveal.current = null;
    const visible = historyView.turns.find(turn => matchesNavigationTurn(mark, turn));
    if (visible && pinnedChatRef.current?.revealTurn(visible.id)) return visible.id;

    const latest = rt.turns.find(turn => matchesNavigationTurn(mark, turn));
    if (latest && historyView.browsing) {
      navigationReveal.current = { key, viewId: null, id: latest.id };
      dispatch({ type: "return_to_latest", sid });
      return latest.id;
    }

    const target = await turnNavigation.resolve(mark);
    if (turnNavigationJump.current !== jump || turnNavigationKeyRef.current !== key
        || (hit && pendingHitRef.current !== hit)) return;
    if (!target) {
      dispatch({ type: "command_error", detail: "暂时无法定位这轮问答，请重试。" });
      return;
    }
    const viewId = uuid();
    historyPageScopesRef.current.set(scopeKey, cacheScope);
    if (!hit) navigationReveal.current = { key, viewId, id: target.turn.id };
    dispatch({ type: "restore_history_browse",
      projection: openHistoryBrowsePage({ sid, revision, generation, scopeKey, viewId }, target.page) });
    return target.turn.id;
  };
  useLayoutEffect(() => {
    const target = navigationReveal.current;
    if (!target) return;
    if (target.key !== turnNavigationKey) {
      navigationReveal.current = null;
    } else if (target.viewId === historyView.viewId && pinnedChatRef.current?.revealTurn(target.id)) {
      navigationReveal.current = null;
    }
  }, [turnNavigationKey, historyView.viewId, historyView.turns]);
  const toggleNavigationPin = async (mark: TurnNavigationMark) => {
    if (turnNavigationKeyRef.current !== turnNavigationKey) return;
    const turn = navigationTurns?.find(candidate => candidate.id === mark.id);
    if (!turn || !await turnPins.toggle(turn)) {
      dispatch({ type: "command_error", detail: "无法保存置顶问答，请重试。" });
    }
  };
  const closePinsForReveal = useEffectEvent(() => hidePinnedTurns(true));
  const revealIndexedPin = useEffectEvent((pin: PinnedTurn) => {
    const mark = turnNavigation.find(turn => matchesPinnedTurn(pin, turn));
    if (!mark) return false;
    hidePinnedTurns(true);
    setPinJump(null);
    void revealIndexedTurn(mark);
    return true;
  });
  const loadPageForPin = useEffectEvent(() => loadOlderHistoryPage());
  const revealSearchHit = useEffectEvent((hit: NonNullable<SearchTarget["hit"]>) => {
    const identity = { id: hit.turn_id, clientMsgId: hit.client_msg_id ?? undefined };
    const mark = turnNavigation.find(turn => matchesNavigationTurn(identity, turn));
    if (!mark) return false;
    const finish = (located?: string) => {
      setSearchJump(current => current?.hit === hit && !current.failed
        ? { ...current, resolving: false, indexedId: located, failed: !located } : current);
    };
    void revealIndexedTurn(mark, hit).then(finish, () => finish());
    return true;
  });
  useEffect(() => {
    if (!searchTarget || !authed) {
      setSearchJump(null);
      return;
    }
    if (!pendingHit || searchTarget.resolving) return;
    const identity = { id: pendingHit.turn_id, clientMsgId: pendingHit.client_msg_id ?? undefined };
    const target = historyView.turns.find(turn =>
      turn.id === searchTarget.indexedId || matchesNavigationTurn(identity, turn));
    if (target) {
      // Restoring a page can commit before the lazy chat and its virtual rows.
      // Only confirm the jump after the current view accepts the scroll.
      let frame: number;
      const reveal = () => {
        if (pendingHitRef.current !== pendingHit) return;
        if (pinnedChatRef.current?.revealTurn(target.id)) {
          setSearchJump(current => current === searchTarget ? { ...current, located: target.id } : current);
        } else frame = requestAnimationFrame(reveal);
      };
      frame = requestAnimationFrame(reveal);
      return () => cancelAnimationFrame(frame);
    }
    // The resolved page can land a render later. Do not issue a second seek.
    if (searchTarget.indexedId || !historyView.pagingReady || rt.loading || !rt.historyHeadKnown || historyView.recovering) return;
    if (historyView.hasNewer && rt.turns.some(turn => matchesNavigationTurn(identity, turn))) {
      returnToLatestHistory();
      return;
    }
    if (revealSearchHit(pendingHit)) {
      setSearchJump({ ...searchTarget, resolving: true });
      return;
    }
    if (turnNavigation.loading) return;
    // A retained window may predate the hit. Start the fallback at the
    // head once, never restart when paging itself evicts newer rows.
    if (!searchTarget.before && historyView.hasNewer) {
      returnToLatestHistory();
      return;
    }
    const before = historyView.oldestId;
    if (historyView.hasMore && before) {
      if (before === searchTarget.before) return;
      if (loadPageForPin()) {
        setSearchJump({ ...searchTarget, before });
        return;
      }
    }
    setSearchJump({ ...searchTarget, failed: true });
  }, [authed, searchTarget, pendingHit, historyView.turns, historyView.pagingReady, historyView.recovering,
    historyView.oldestId, historyView.hasMore, historyView.hasNewer, rt.turns, rt.loading, rt.historyHeadKnown,
    turnNavigation.loading]);
  useEffect(() => {
    if (!pendingHit) return;
    const timer = window.setTimeout(() => {
      setSearchJump(current => current?.hit === pendingHit && !current.located ? { ...current, failed: true } : current);
    }, turnNavigation.loading ? 66_000 : HISTORY_REQUEST_TIMEOUT_MS + 1000);
    return () => clearTimeout(timer);
  }, [pendingHit, turnNavigation.loading, searchTarget?.before, searchTarget?.resolving]);
  const pinJumpBlockReason = (pin: PinnedTurn): string | null => {
    const source = pin.source;
    if (source.engine !== engine) return `切到 ${ENGINE_LABELS[source.engine]} 后可跳转`;
    const device = remoteDevices.find(candidate => candidate.machine_id === source.machine_id);
    if (devicesLoadState === "ready" && !device) return "来源设备不可用";
    if (samePinSource(pinSource, source)) return null;
    if (device && !device.online && !(source.machine_id === machineId && state.wrapperOnline)) {
      return "来源设备离线";
    }
    const surface = `${source.space}:${source.engine}`;
    if (source.machine_id === machineId && authoritativeSurfaceListsRef.current.has(surface)
        && !sessionListsBySurfaceRef.current[surface]?.some(session => session.session_id === source.session_id)) {
      return "来源会话不可用";
    }
    return null;
  };
  const startPinJump = (pin: PinnedTurn) => {
    if (!pinsShowing || pinJump || pinJumpBlockReason(pin) || !confirmArtifactDiscard()) return;
    cancelPendingNotificationTarget();
    setPinNotice("");
    setPinJump({ pin, navigating: !samePinSource(pinSource, pin.source) });
  };
  useEffect(() => {
    if (!authReady || !authed || !pinJump || pinJump.navigating) return;
    if (!samePinSource(pinSource, pinJump.pin.source) || (!pinsShowing && !pinJump.revealing)) {
      setPinJump(null);
      return;
    }
    const target = historyView.turns.find(turn => matchesPinnedTurn(pinJump.pin, turn));
    if (target) {
      if (pinsShowing) {
        setPinJump({ ...pinJump, revealing: true });
        closePinsForReveal();
        return;
      }
      const frame = window.requestAnimationFrame(() => {
        if (!pinnedChatRef.current?.revealTurn(target.id)) {
          dispatch({ type: "command_error", detail: "暂时无法定位这轮问答" });
        }
        setPinJump(null);
      });
      return () => window.cancelAnimationFrame(frame);
    }
    if (!pinsShowing || !historyView.pagingReady || rt.loading || !rt.historyHeadKnown) return;
    if (revealIndexedPin(pinJump.pin)) return;
    if (turnNavigation.loading) return;
    if (!pinJump.fromLatest && historyView.hasNewer) {
      returnToLatestHistory();
      setPinJump({ ...pinJump, fromLatest: true });
      return;
    }
    const before = historyView.oldestId;
    if (historyView.hasMore && before && pinJump.before === before) return;
    if (historyView.hasMore && before && loadPageForPin()) {
      setPinJump({ ...pinJump, before, fromLatest: true });
      return;
    }
    setPinJump(null);
    setPinNotice(historyView.hasMore ? "暂时无法加载历史，请重试" : "当前会话已找不到这轮问答");
  }, [authReady, authed, pinJump, pinSource, pinsShowing, historyView.turns, historyView.pagingReady,
    historyView.hasNewer, historyView.hasMore, historyView.oldestId, rt.loading, rt.historyHeadKnown,
    turnNavigation.loading]);
  useEffect(() => {
    if (!pinJump) return;
    const timer = window.setTimeout(() => {
      if (pinJump.navigating) cancelPendingNotificationTarget();
      else setPinJump(null);
      setPinNotice("定位原文超时，请重试");
    }, turnNavigation.loading ? 66_000 : HISTORY_REQUEST_TIMEOUT_MS + 1000);
    return () => window.clearTimeout(timer);
  }, [pinJump, cancelPendingNotificationTarget, turnNavigation.loading]);

  // Background activity changes presentation only. The foreground state
  // still owns input, interrupt, archive and migration permissions.
  const claudeBackgroundCounts: Record<string, number> = Object.create(null);
  const liveSessionStates = Object.fromEntries(state.sessions.map((session) => {
    const runtime = state.runtimes[session.session_id];
    if ((session.engine ?? engine) === "claude" && runtime?.backgroundProcesses.length) {
      claudeBackgroundCounts[session.session_id] = runtime.backgroundProcesses.length;
    }
    return [session.session_id, mergeSessionActivityState(
      session.state,
      runtime?.state,
      runtime?.mirroredRunning,
    ) ?? "idle"];
  }));
  const runningSideChats = useBtwActivity(state, machineId, engine, space, activeDeviceOnline,
    authed, notificationMode, liveSessionStates, claudeBackgroundCounts);

  if (!authReady) {
    return <div className="login" aria-busy="true">正在连接中继…</div>;
  }

  if (!authed) {
    return <Suspense fallback={<div className="login" aria-busy="true">正在加载登录页面…</div>}><LoginForm
      onLogin={() => {
        dispatch({ type: "reset" });
        setAuthReady(false);
        recheckAuth();
      }} theme={theme} onToggleTheme={toggleTheme} /></Suspense>;
  }

  const runtimeIsReadOnly = (sid: string): boolean => {
    const runtime = stateRef.current.runtimes[sid];
    return runtime?.control
      ? sessionControlLocksInput(runtime.control) : !!runtime?.external;
  };
  const currentCodexComposerState = (sid: string) => {
    const current = stateRef.current;
    if (current.focusedSid !== sid || current.newChat
        || previousMachineRef.current !== machineId
        || current.connState !== "connected" || !current.wrapperOnline
        || runtimeIsReadOnly(sid)) return null;
    return codexComposerState(current.runtimes[sid]);
  };
  const sendDeferredQuery = (
    sid: string,
    query: PendingQuery,
    delivery: "queue" | "replace",
  ): boolean => {
    const ws = wsRef.current;
    if (!ws || runtimeIsReadOnly(sid)) return false;
    const currentState = stateRef.current;
    const unconfirmed = collectUnconfirmedQueries(
      currentState.runtimes,
      delivery === "replace" ? sid : undefined,
    );
    if (!canEnqueueQuery(
      unconfirmed,
      query,
      deferredQueueCapacity(
        currentState, delivery === "replace" ? sid : undefined),
    )) {
      dispatch({
        type: "command_error",
        detail: "排队已满（最多 32 条 / 64 MiB），请先等待发送。",
      });
      return false;
    }
    const msg_id = uuid();
    if (!ws.sendDeferredQueryTo(
      sid, query.prompt, msg_id, delivery, query.images, query.files,
    )) return false;
    const currentReplacement = currentState.runtimes[sid]?.pendingSend;
    const optimistic: PendingQuery = {
      ...query,
      msg_id,
      imageCount: query.images?.length,
      fileCount: query.files?.length,
      queueKind: delivery,
      queueState: "submitting",
      retainedBytes: undefined,
      queueError: undefined,
      failedAt: undefined,
      replacesRetainedBytes: delivery === "replace"
        ? currentReplacement?.queueState === "queued"
          ? currentReplacement.retainedBytes
          : currentReplacement?.replacesRetainedBytes
        : undefined,
    };
    dispatch(delivery === "queue"
      ? { type: "enqueue", sid, query: optimistic }
      : { type: "set_pending", sid, query: optimistic });
    return true;
  };

  const cancelQueuedQuery = (sid: string, query: PendingQuery): void => {
    if (!query.msg_id) return;
    if (query.deliveryUnknown) {
      const id = query.msg_id;
      if (window.confirm("删除这条消息在本机保存的文字和附件？这不会撤回已送达的消息。")) {
        void forgetQuery(id).then(() => queryRecovery.remove(id), () => {
          dispatch({ type: "command_error", detail: "删除失败，消息仍保存在本机。" });
        });
      }
      return;
    }
    if (query.queueState !== "failed"
        && !wsRef.current?.sendCancelQueuedQueryTo(sid, query.msg_id)) {
      return;
    }
    dispatch({ type: "remove_deferred", sid, msgId: query.msg_id });
  };

  const inspectQueuedQuery = (sid: string, query: PendingQuery): void => {
    if (!query.msg_id) return;
    const serverOwned = query.queueState === "queued";
    const requestId = serverOwned
      ? wsRef.current?.sendGetQueuedQueryTo(sid, query.msg_id) ?? null
      : null;
    setQueuedQueryEditor({
      sid,
      msgId: query.msg_id,
      deliveryUnknown: query.deliveryUnknown,
      preview: query.prompt,
      prompt: serverOwned ? null : query.prompt,
      kind: query.queueKind ?? null,
      state: query.queueState ?? "submitting",
      imageCount: query.imageCount ?? query.images?.length ?? 0,
      fileCount: query.fileCount ?? query.files?.length ?? 0,
      loading: serverOwned && requestId !== null,
      saving: false,
      error: serverOwned && requestId === null
        ? "完整消息读取请求未发送，请等待连接恢复后重试。"
        : query.queueError ?? null,
      detailRequestId: requestId,
      updateRequestId: null,
      pendingPrompt: null,
    });
  };

  const updateQueuedQuery = (prompt: string): boolean => {
    const current = queuedQueryEditor;
    if (!current || current.saving || runtimeIsReadOnly(current.sid)) return false;
    if (current.state === "failed") {
      dispatch({
        type: "update_failed_deferred",
        sid: current.sid,
        msgId: current.msgId,
        prompt,
      });
      setQueuedQueryEditor((editor) => (
        editor
        && editor.sid === current.sid
        && editor.msgId === current.msgId
          ? {
              ...editor,
              preview: prompt.slice(0, 512),
              prompt,
            }
          : editor
      ));
      return true;
    }
    if (current.state !== "queued") return false;
    const requestId = wsRef.current?.sendUpdateQueuedQueryTo(
      current.sid, current.msgId, prompt) ?? null;
    if (requestId === null) {
      setQueuedQueryEditor((editor) => editor ? {
        ...editor,
        error: "修改请求未发送，请等待连接恢复后重试。",
      } : null);
      return false;
    }
    setQueuedQueryEditor((editor) => (
      editor
      && editor.sid === current.sid
      && editor.msgId === current.msgId
        ? {
            ...editor,
            saving: true,
            error: null,
            updateRequestId: requestId,
            pendingPrompt: prompt,
          }
        : editor
    ));
    return true;
  };

  const retryQueuedQuery = (): boolean => {
    const current = queuedQueryEditor;
    if (!current || current.saving || current.prompt === null) return false;
    if (current.deliveryUnknown) {
      const query = recoveredQueries.find(q => q.msg_id === current.msgId);
      if (!query?.checked || !canRetrySavedQuery) return false;
      setQueuedQueryEditor({ ...current, saving: true });
      void sendComposerQuery(query.prompt, query.images, query.files, query).then(sent => {
        setQueuedQueryEditor(editor => editor?.msgId !== query.msg_id ? editor
          : sent ? null : { ...editor, saving: false });
      });
      return true;
    }
    if (current.state === "queued") {
      return updateQueuedQuery(current.prompt);
    }
    if (current.state !== "failed") return false;
    const runtime = stateRef.current.runtimes[current.sid];
    const query = runtime?.failedDeferred.find(
      (candidate) => candidate.msg_id === current.msgId);
    if (!query) return false;
    const sent = sendDeferredQuery(
      current.sid,
      { ...query, prompt: current.prompt },
      query.queueKind === "replace" ? "replace" : "queue",
    );
    if (!sent) return false;
    dispatch({
      type: "remove_deferred",
      sid: current.sid,
      msgId: current.msgId,
    });
    setQueuedQueryEditor(null);
    return true;
  };

  const sendQuery = (prompt: string, images?: QueryImg[], files?: QueryFile[], savedId?: string): boolean => {
    const ws = wsRef.current;
    if (!ws || !focusedSid) return false;
    if (focusedEngine === "codex" && currentCodexComposerState(focusedSid) !== "idle") return false;
    const query = { prompt, images, files };
    const currentState = stateRef.current;
    const currentRuntime = currentState.runtimes[focusedSid];
    const awaitingAcceptance = !!(
      ws.pendingQueryFor(focusedSid) || currentRuntime?.acceptancePending
    );
    const hasDeferred = !!(
      currentRuntime?.queue.length || currentRuntime?.pendingSend
    );
    if (awaitingAcceptance || hasDeferred) {
      if (savedId) return false;
      const delivery = awaitingAcceptance
        ? "replace" : "queue";
      const unconfirmed = collectUnconfirmedQueries(
        currentState.runtimes,
        delivery === "replace" ? focusedSid : undefined,
      );
      if (!canEnqueueQuery(
        unconfirmed,
        query,
        deferredQueueCapacity(
          currentState,
          delivery === "replace" ? focusedSid : undefined,
        ),
      )) {
        dispatch({
          type: "command_error",
          detail: "排队已满（最多 32 条 / 64 MiB），请先等待发送。",
        });
        return false;
      }
      return sendDeferredQuery(focusedSid, query, delivery);
    }
    const msg_id = savedId ?? uuid();
    if (!ws.sendQueryTo(focusedSid, prompt, msg_id, images, files)) return false;
    const activityMs = Date.now();
    const surfaceKey = `${space}:${engine}`;
    const cached = sessionListsBySurfaceRef.current[surfaceKey];
    if (cached) {
      sessionListsBySurfaceRef.current[surfaceKey] = bumpSessionActivity(
        cached, focusedSid, activityMs);
    }
    sessionActivityPendingRef.current.add(focusedSid);
    dispatch({ type: "query_sent", sid: focusedSid, prompt, msg_id, images, files,
      ts: activityMs });
    return true;
  };
  const canRetrySavedQuery = activeDeviceOnline && rt.state === "idle" && !rt.acceptancePending
    && !rt.queue.length && !rt.pendingSend && !rt.historyInvalidated && !archivedBrowse
    && !appUpdates.maintenance && !!focusedSid && !runtimeIsReadOnly(focusedSid)
    && (focusedEngine !== "codex" || codexComposerState(rt) === "idle");

  // Persist before handing the command to the socket or clearing the composer.
  // A pending queue/replace belongs to the wrapper and must not be replayed here.
  const sendComposerQuery = async (
    prompt: string, images?: QueryImg[], files?: QueryFile[], previous?: SavedQuery,
  ): Promise<boolean> => {
    const ws = wsRef.current;
    if (!ws || !focusedSid) return false;
    const current = stateRef.current.runtimes[focusedSid];
    if (ws.pendingQueryFor(focusedSid) || current?.acceptancePending
        || current?.queue.length || current?.pendingSend) {
      return !previous && sendQuery(prompt, images, files);
    }
    const msg_id = previous?.msg_id ?? uuid();
    const query: SavedQuery = { owner: queryRecovery.owner, sid: focusedSid,
      engine: focusedEngine, space, prompt, images, files, msg_id,
      savedAt: Math.max(Date.now(), (previous?.savedAt ?? 0) + 1), baseline: ws.queryBaseline(focusedSid) };
    try {
      if (!await saveQuery(query, previous)) {
        queryRecovery.remove(msg_id);
        dispatch({ type: "command_error", detail: "这条消息已在其他页面处理，未重复发送。" });
        return false;
      }
    } catch {
      if (previous) {
        dispatch({ type: "command_error", detail: "本机存储不可用，无法核对这条消息的重试状态，暂未重发。" });
        return false;
      }
      if (wsRef.current !== ws || stateRef.current.focusedSid !== focusedSid
          || !window.confirm("浏览器无法暂存这条消息。确认送达前刷新页面可能会丢失内容，仍要发送吗？")) return false;
    }
    // The user can leave the session, or the original can be acknowledged,
    // while IndexedDB commits. Never transfer a send to another session.
    const stateNow = stateRef.current;
    const stillPending = previous && queryRecovery.snapshot().find(q => q.msg_id === msg_id);
    if (wsRef.current !== ws || stateNow.focusedSid !== focusedSid || stateNow.newChat
        || previousMachineRef.current !== machineId || spaceRef.current !== space
        || engineRef.current !== engine || runtimeIsReadOnly(focusedSid)
        || (previous && (!stillPending?.checked || stateNow.runtimes[focusedSid]?.state !== "idle"))
        || !sendQuery(prompt, images, files, msg_id)) {
      if (stillPending) queryRecovery.replace(query);
      else void forgetQuery(msg_id).catch(() => {});
      return false;
    }
    if (previous) queryRecovery.remove(msg_id);
    // Unlike command_ack this receipt requires a correlated echo, binding,
    // history match or definitive rejection (handled by failedDeferred).
    void ws.queryReceiptFor(focusedSid, msg_id)?.then(() => forgetQuery(msg_id)).catch(() => {});
    return true;
  };
  const sendSteer = (
    prompt: string, images?: QueryImg[], files?: QueryFile[],
  ): boolean => {
    const ws = wsRef.current;
    if (!ws || !focusedSid || runtimeIsReadOnly(focusedSid)) return false;
    if (focusedEngine === "codex" && currentCodexComposerState(focusedSid) !== "running") return false;
    const runtime = stateRef.current.runtimes[focusedSid];
    if (!runtime || !canSubmitSteer(runtime, focusedEngine)) {
      dispatch({ type: "command_error", detail: "引导仍在等待确认或已达到上限，请稍后再试。" });
      return false;
    }
    const msg_id = uuid();
    if (!ws.sendSteerTo(focusedSid, prompt, msg_id, images, files)) return false;
    dispatch({
      type: "steer_sent",
      concurrent: focusedEngine === "claude",
      sid: focusedSid,
      prompt,
      msg_id,
      images,
      files,
      ts: Date.now(),
    });
    return true;
  };
  const replyAsyncQuestion = (
    sid: string, prompt: string,
    whenIdle: (text: string) => boolean, whenRunning: (text: string) => boolean,
  ): Promise<QueryAcceptanceResult> | null => {
    const current = stateRef.current;
    const ws = wsRef.current;
    const runtime = current.runtimes[sid];
    // The outbox latch updates synchronously, before React can disable sibling
    // cards. A second answer must not enter the composer's replace-query path.
    if (!ws || current.connState !== "connected" || !current.wrapperOnline
        || !runtime || ws.pendingQueryFor(sid) || runtime.acceptancePending
        || (runtime.state === "idle" && (runtime.queue.length || runtime.pendingSend))
        || (runtime.control
          ? sessionControlLocksInput(runtime.control) : runtime.external)) return null;
    const sent = runtime.state === "running" ? whenRunning(prompt)
      : runtime.state === "idle" ? whenIdle(prompt) : false;
    if (!sent) return null;
    const messageId = ws.pendingQueryFor(sid);
    return messageId ? ws.queryReceiptFor(sid, messageId) : null;
  };
  const olderHistoryRequest = (): (HistoryRequestKey & {
    revision: string;
    browse: HistoryBrowseRequestContext;
  }) | null => {
    const current = stateRef.current;
    const sid = current.focusedSid;
    const runtime = sid ? current.runtimes[sid] : null;
    if (!sid || !runtime?.historyRevision || !wsRef.current
        || runtime.historyInvalidated
        || current.connState !== "connected"
        || isHistoryRecoveryPending(current.historyRecovery, sid)) return null;
    const existing = current.historyBrowse?.sid === sid
      ? current.historyBrowse : null;
    const before = existing ? existing.olderCursor : runtime.oldestId;
    if (!(existing ? existing.hasOlder : runtime.hasMore) || !before) return null;
    const scopeKey = existing?.scopeKey ?? historyPageCacheScopeKey(
      historyPageScopeFor(sid, runtime.historyRevision, focusedEngine, space));
    if (!historyPageScopesRef.current.has(scopeKey)) return null;
    return {
      sid, before, limit: HISTORY_MORE_PAGE,
      revision: existing?.revision ?? runtime.historyRevision,
      generation: existing ? existing.generation : runtime.historyGeneration
        ?? wsRef.current.generationFor(sid) ?? null,
      browse: {
        scopeKey, viewId: existing?.viewId ?? "",
        windowEpoch: existing?.windowEpoch ?? 0,
        pendingBefore: before, sourcePageKey: existing?.oldestPageKey ?? null,
        cacheOnly: true,
      },
    };
  };
  const prefetchOlderHistoryPage = async () => {
    // Keep the existing foreground scroll/anchor policy in every profile.
    if (!WEB_RESOURCE_PROFILES[browserResourceMode()].prefetch) return;
    const started = olderHistoryRequest();
    if (!started) return;
    try {
      const cache = historyPrefetchRef.current ?? await (
        historyPrefetchLoaderRef.current ??= import("./history-prefetch")
          .then(({ HistoryPagePrefetch }) =>
            historyPrefetchRef.current = new HistoryPagePrefetch())
      );
      if (!WEB_RESOURCE_PROFILES[browserResourceMode()].prefetch) return;
      const request = olderHistoryRequest();
      if (!request || request.before !== started.before || request.sid !== started.sid
          || request.revision !== started.revision || request.generation !== started.generation
          || request.browse.scopeKey !== started.browse.scopeKey
          || request.browse.windowEpoch !== started.browse.windowEpoch
          || request.browse.viewId !== started.browse.viewId || !cache.begin(request)) return;
      requestHistory(request.sid, request.before, request.limit,
        request.generation, request.revision, request.browse);
    } catch {
      historyPrefetchLoaderRef.current = null;
      // Foreground pagination remains available if the optional chunk fails.
    }
  };
  const loadOlderHistoryPage = (
    anchorTurnId?: string,
  ): boolean | {
    accepted: true;
    viewId: string;
    scopeKey: string;
    generation: string | null;
  } => {
    const request = olderHistoryRequest();
    if (!request) return false;
    const { sid, revision, browse: prefetchContext } = request;
    const { scopeKey } = prefetchContext;
    const warmed = historyPrefetchRef.current?.take(request);
    const context = { ...prefetchContext, cacheOnly: false, anchorTurnId };
    const send = () => requestHistory(sid, request.before, request.limit,
      request.generation, revision, context);
    if (stateRef.current.historyBrowse?.sid === sid) {
      if (!warmed) return send();
      installBrowseHistoryPage(warmed, [context]);
      return true;
    }
    const runtime = stateRef.current.runtimes[sid];
    const scope = historyPageScopesRef.current.get(scopeKey)!;
    const viewId = uuid();
    const basePageKey = `${HISTORY_LATEST_PAGE_KEY}:${viewId}`;
    const browseGeneration = request.generation ?? null;
    context.viewId = viewId;
    context.sourcePageKey = basePageKey;
    const basePage: HistoryBrowsePage = {
      pageKey: basePageKey,
      turns: runtime.turns,
      hasOlder: true,
      olderCursor: runtime.oldestId,
      hasNewer: false,
      newerPageKey: null,
      isLatest: true,
    };
    void historyPageCacheRef.current.putPage(scope, basePage);
    const identity = {
      sid, scopeKey, revision, generation: browseGeneration, viewId, basePageKey,
    };
    openingBrowse.current = {
      ...identity, baseTurns: runtime.turns,
      hasOlder: true, olderCursor: runtime.oldestId ?? null,
    };
    dispatch({ type: "begin_history_browse", ...identity });
    if (warmed) installBrowseHistoryPage(warmed, [context]);
    const accepted = warmed ? true : send();
    return accepted ? {
      accepted: true,
      viewId,
      scopeKey,
      generation: browseGeneration,
    } : false;
  };
  const loadNewerHistoryPage = (anchorTurnId?: string): boolean => {
    const browse = stateRef.current.historyBrowse;
    if (!browse || !browse.hasNewer || !browse.newerPageKey) return false;
    const scope = historyPageScopesRef.current.get(browse.scopeKey);
    if (!scope) return false;
    const frozen = {
      sid: browse.sid,
      scopeKey: browse.scopeKey,
      revision: browse.revision,
      generation: browse.generation,
      viewId: browse.viewId,
      windowEpoch: browse.windowEpoch,
      pageKey: browse.newerPageKey,
      anchorTurnId: anchorTurnId ?? null,
    };
    const latestPageKey = `${HISTORY_LATEST_PAGE_KEY}:${frozen.viewId}`;
    // The synthetic latest page is written to IndexedDB asynchronously. A
    // quick down-swipe can reach it before that write completes; its stable
    // page key is already sufficient to return to the authoritative live tail.
    if (frozen.pageKey === TURN_NAVIGATION_LATEST
        || cachedLatestRequiresLiveRuntime(browse, null, latestPageKey)) {
      dispatch({ type: "return_to_latest", sid: frozen.sid });
      return true;
    }
    void (async () => {
      const page = await turnNavigation.readIndexedPage(frozen.pageKey)
        ?? await historyPageCacheRef.current.getPage(scope, frozen.pageKey);
      const currentState = stateRef.current;
      const current = currentState.historyBrowse;
      if (currentState.focusedSid !== frozen.sid
          || !current
          || !acceptsCachedNewerPage(current, frozen)) return;
      if (cachedLatestRequiresLiveRuntime(current, page, latestPageKey)) {
        // loadNewerHistoryPage is accepted only from a real downward gesture.
        // The cached latest page became stale while Claude was still writing,
        // so honor that gesture by returning to the authoritative live tail—the
        // same destination as the explicit bottom button.
        dispatch({ type: "return_to_latest", sid: frozen.sid });
        return;
      }
      if (!page) {
        dispatch({
          type: "history_browse_newer_unavailable",
          sid: frozen.sid,
          scopeKey: frozen.scopeKey,
          revision: frozen.revision,
          generation: frozen.generation,
          viewId: frozen.viewId,
          windowEpoch: frozen.windowEpoch,
        });
        return;
      }
      const protectedTurnIds = protectedHistoryTurnIds(
        frozen.anchorTurnId,
        textSelectionGuardRef.current,
        {
          sid: frozen.sid,
          revision: frozen.revision,
          viewId: frozen.viewId,
          scopeKey: frozen.scopeKey,
        },
      );
      const mutation = appendNewerPage(current, page, {
        expectedScopeKey: frozen.scopeKey,
        expectedViewId: frozen.viewId,
        expectedWindowEpoch: frozen.windowEpoch,
        expectedNewerPageKey: frozen.pageKey,
        protectedTurnIds,
      });
      if (mutation.projection === current) return;
      for (const evicted of mutation.evictedPages) {
        void historyPageCacheRef.current.putPage(scope, evicted);
      }
      dispatch({
        type: "install_history_browse_newer",
        sid: frozen.sid,
        scopeKey: frozen.scopeKey,
        revision: frozen.revision,
        generation: frozen.generation,
        viewId: frozen.viewId,
        windowEpoch: frozen.windowEpoch,
        page,
        protectedTurnIds,
        prepared: {
          from: current,
          to: mutation.projection,
        },
      });
    })();
    return true;
  };
  const returnToLatestHistory = () => {
    const { focusedSid, historyBrowse, retainedHistoryBrowse } = stateRef.current;
    if (focusedSid && (historyBrowse?.sid === focusedSid || retainedHistoryBrowse?.sid === focusedSid)) {
      dispatch({ type: "return_to_latest", sid: focusedSid });
    }
  };
  // One command creates the session and starts its first query atomically. The
  // wrapper targets the new temp-keyed ctx directly; no later focus event is used
  // to route or trigger this message.
  const sendFirstMessage = (prompt: string, images?: QueryImg[], files?: QueryFile[],
                            collaborationMode?: CollaborationModeName,
                            permissionMode?: PermissionMode,
                            permissionProfile?: string,
                            webSearch?: CodexWebSearchMode,
                            serviceTier?: CodexServiceTier, nativeMode?: string, dshWorkspace?: string): boolean => {
    if (geminiSetup || engineSetupError || !wsRef.current || !state.newChat || newChatProfileMissing
        || restoringSurfaceScope === activeScopeKey) {
      return false;
    }
    const {
      cwd, cwdSource, model, effort,
      autoCompactMode, autoCompactThresholdTokens,
    } = state.newChat;
    // Null is meaningful: let the local CLI/app-server use its configured defaults.
    // Only explicit user choices cross the wire; otherwise a stale fallback catalog
    // could silently override the machine's real model or reasoning configuration.
    const msg_id = uuid();
    const queued = wsRef.current.sendNewSession(
      space === "work" ? null : cwd, engine, model, effort,
      { prompt, msg_id, images, files },
      engine === "codex" ? collaborationMode : undefined,
      permissionMode,
      engine === "codex" ? permissionProfile : undefined,
      engine === "codex" ? webSearch : undefined,
      engine === "codex" ? serviceTier : undefined,
      space, space === "work" ? activeWorkProjectId : undefined,
      engine === "codex" ? newChatCodexProfileId : undefined,
      engine === "claude" ? {
        mode: autoCompactMode,
        thresholdTokens: autoCompactThresholdTokens,
      } : undefined,
      engine === "claude" ? newChatClaudeProfileId : undefined,
      engine === "dsh" ? newChatDshPreset ?? undefined : undefined,
      isCodeOnlyEngine(engine) ? nativeMode : undefined, dshWorkspace, newChatGeminiProfileId);
    if (queued) {
      pendingCreateRef.current = msg_id;
      createRequestsRef.current.set(msg_id, {
        scopeKey: sessionScopeKey(machineId, engine, space),
        cwdSource,
        draftKey: newDraftKey,
        draft: JSON.stringify(composerDraftsRef.current.get(
          newDraftKey)),
      });
      while (createRequestsRef.current.size > 64) {
        const oldest = createRequestsRef.current.keys().next().value;
        if (!oldest) break;
        createRequestsRef.current.delete(oldest);
      }
      setCreateError(null);
    }
    return queued;
  };
  const pickNewChatModel = (model: string | null, modelSource?: "command") => {
    const current = state.newChat;
    if (!current) return;
    const compatibleEffort = compatibleNewChatEffort(
      engine,
      model,
      current.effort,
      newChatCatalog,
      newChatDefaults.model,
    );
    dispatch({ type: "set_new_chat_model", model, modelSource });
    if (compatibleEffort !== current.effort) {
      dispatch({
        type: "set_new_chat_effort",
        effort: compatibleEffort,
      });
    }
  };
  const pickNewChatEffort = (effort: string | null) => {
    if (!state.newChat) return;
    dispatch({ type: "set_new_chat_effort", effort });
  };
  const pickNewChatAutoCompact = (selection: AutoCompactSelection) => {
    if (!state.newChat || engine !== "claude") return;
    dispatch({
      type: "set_new_chat_auto_compact",
      mode: selection.mode,
      thresholdTokens: selection.thresholdTokens,
    });
  };
  const pickNewChatCodexProfile = (profileId: string) => {
    if (engine !== "codex") return;
    setNewChatPermissionCatalog(null);
    dispatch({
      type: "set_new_chat_codex_profile",
      scopeKey: activeScopeKey,
      profileId,
    });
  };
  const pickNewChatClaudeProfile = (profileId: string) => {
    if (engine !== "claude") return;
    dispatch({
      type: "set_new_chat_claude_profile",
      scopeKey: activeScopeKey,
      profileId,
    });
  };
  const interrupt = () => {
    if (focusedEngine === "codex"
        && (!focusedSid || currentCodexComposerState(focusedSid) !== "running")) return;
    wsRef.current?.sendInterrupt();
  };
  const setModel = (model: string) => {
    if (focusedEngine === "antigravity" && focusedSid) wsRef.current?.sendAntigravityOption(focusedSid, "model", model);
    else wsRef.current?.sendSetModel(model);
  };
  const setEffort = (effort: string) => {
    if (focusedEngine === "antigravity" && focusedSid) wsRef.current?.sendAntigravityOption(focusedSid, "thought_level", effort);
    else if (focusedEngine === "dsh" && focusedSid) wsRef.current?.sendDshControl(focusedSid, "effort", effort);
    else wsRef.current?.sendSetEffort(effort);
  };
  const setAutoCompact = (selection: AutoCompactSelection): boolean => (
    wsRef.current?.sendSetAutoCompact(
      selection.mode, selection.thresholdTokens) ?? false
  );
  // Codex Fast mode is persisted by app-server per thread. The runtime's Fast
  // event owns the chip state; here we only forward the requested transition.
  const setServiceTier = (tier: string) => {
    wsRef.current?.sendSetServiceTier(tier);
  };
  const getPermissionProfiles = () => {
    wsRef.current?.sendGetPermissionProfiles();
  };
  const setPermissionProfile = (profile: string) => {
    const commandId = wsRef.current?.sendSetPermissionProfile(profile);
    if (commandId && focusedSid) {
      setPermissionProfileRequests((current) => ({
        ...current, [JSON.stringify([machineId, space, focusedEngine, focusedSid])]: commandId,
      }));
    }
  };
  const setWebSearch = (mode: CodexWebSearchMode) => {
    wsRef.current?.sendSetWebSearch(mode);
  };
  const setCollaborationMode = (mode: CollaborationModeName) => {
    wsRef.current?.sendSetCollaborationMode(mode);
  };
  const setGoalUi = (patch: Partial<{
    revealed: boolean;
    open: boolean;
    loading: boolean;
  }>) => {
    if (!focusedGoalScopeKey) return;
    setGoalUiByScope((current) => {
      const previous = current[focusedGoalScopeKey] ?? {
        revealed: false,
        open: false,
        loading: false,
      };
      return {
        ...current,
        [focusedGoalScopeKey]: { ...previous, ...patch },
      };
    });
  };
  const rememberFocusedGoalUi = () => {
    if (!focusedGoalScopeKey) return;
    persistGoalUiPreferences(rememberGoalUi(
      goalUiPreferencesRef.current,
      focusedGoalScopeKey,
    ));
  };
  const requestFocusedGoal = () => {
    if (!focusedSid || !focusedGoalScopeKey || archivedBrowse) return null;
    const requestId = wsRef.current?.sendGetGoalTo(focusedSid) ?? null;
    if (requestId) {
      goalRequestScopeByIdRef.current.set(requestId, {
        scopeKey: focusedGoalScopeKey,
        sid: focusedSid,
      });
    }
    return requestId;
  };
  const runGoal = (args: string) => {
    if (!focusedSid || !focusedGoalScopeKey || archivedBrowse) return;
    if (focusedEngine === "dsh") {
      setGoalUi({ revealed: true, open: true, loading: false });
      return;
    }
    const command = parseGoalCommand(args, focusedEngine);
    rememberFocusedGoalUi();
    if (command.kind === "clear") {
      wsRef.current?.sendClearGoal();
      setGoalUi({ revealed: false, open: false, loading: false });
      return;
    }
    setGoalUi({ revealed: true, open: true, loading: command.kind === "show" });
    if (command.kind === "show") {
      requestFocusedGoal();
    } else if (command.kind === "resume") {
      // Codex resumes the existing condition by changing only its status.
      if (focusedEngine === "codex") {
        wsRef.current?.sendSetGoal(null, "active", null);
      }
    } else {
      wsRef.current?.sendSetGoal(command.objective, "active", null);
    }
  };
  const openStatus = () => {
    if (!focusedSid || archivedBrowse) return;
    setStatusOpenSid(focusedSid);
    refreshStatus();
  };
  const openUsageActivity = () => {
    if (engine !== "codex" || archivedBrowse) return;
    setUsageActivityOpen(true);
    refreshStatus();
  };
  const requestContext = () => {
    if (!focusedSid || archivedBrowseRef.current === focusedSid) return;
    const runtime = stateRef.current.runtimes[focusedSid];
    if (runtime?.contextRequestId
        || contextRequestLaunchesRef.current.has(focusedSid)) return;
    // The Wrapper knows whether this Claude handle supports a live local
    // summary. Let it choose, rather than suppress every running read here.
    // Closing and reopening is an explicit retry even if a previous busy
    // response exhausted its automatic finalizer catch-up attempts.
    contextDeferredRetryAttemptsRef.current.delete(focusedSid);
    sendContextRequestTo(focusedSid, true);
  };
  const forkSession = (parentSessionId: string, engine: Engine, forkPointId?: string) => {
    if (pendingSessionForkRef.current || pendingWorktreeForkRef.current) return;
    const requestId = wsRef.current?.sendForkSession(
      parentSessionId, forkPointId) ?? null;
    if (!requestId) {
      dispatch({ type: "command_error",
        detail: "派生请求未发送，请等待连接恢复后重试。" });
      return;
    }
    pendingSessionForkRef.current = { requestId, parentSessionId, forkPointId, engine };
    setForkingPointId(forkPointId ?? parentSessionId);
  };
  const canForkFromTurn = focusedEngine !== "antigravity" || (
    focusedSession?.antigravity_can_fork_turn === true && activeDeviceOnline
    && rt.state === "idle" && !rt.queue.length && !rt.pendingSend && !rt.acceptancePending);
  const forkFromTurn = (forkPointId: string) => {
    if (!focusedSid || archivedBrowseRef.current === focusedSid || !canForkFromTurn) return;
    forkSession(focusedSid, focusedEngine, forkPointId);
  };
  const openForkWorktree = (session: SessionInfo) => {
    if (pendingSessionForkRef.current || pendingWorktreeForkRef.current) return;
    setForkWorktreeError(null);
    setForkWorktreeSession(session);
  };
  const submitForkWorktree = (name: string) => {
    const source = forkWorktreeSession;
    if (!source || pendingWorktreeForkRef.current) return;
    setForkWorktreeError(null);
    const requestId = wsRef.current?.sendForkSessionWorktree(source.session_id, name) ?? null;
    if (!requestId) {
      setForkWorktreeError("请求未发送，请等待连接恢复后重试。");
      return;
    }
    pendingWorktreeForkRef.current = {
      requestId,
      parentSessionId: source.session_id,
    };
    setForkWorktreeCreating(true);
  };
  const closeForkWorktree = () => {
    if (pendingWorktreeForkRef.current) return;
    setForkWorktreeSession(null);
    setForkWorktreeError(null);
  };
  const openSessionMigration = (session: SessionInfo) => {
    if (pendingSessionMigrationRef.current || !confirmArtifactDiscard()) return;
    setMigrateError(null);
    setMigrateSession(session);
  };
  const submitSessionMigration = (cwd: string) => {
    const source = migrateSession;
    if (!source || pendingSessionMigrationRef.current) return;
    setMigrateError(null);
    const requestId = wsRef.current?.sendMigrateSession(
      source.session_id, cwd) ?? null;
    if (!requestId) {
      setMigrateError("请求未发送，请等待连接恢复后重试。");
      return;
    }
    pendingSessionMigrationRef.current = {
      requestId,
      sessionId: source.session_id,
    };
    setMigrateCreating(true);
  };
  const closeSessionMigration = () => {
    if (pendingSessionMigrationRef.current) return;
    setMigrateSession(null);
    setMigrateError(null);
  };
  const getDiff = (file: string) => {
    if (!confirmArtifactDiscard()) return;
    setSessionArtifacts(null);
    closeViewer();
    const requestId = wsRef.current?.sendGetDiff(file, theme) ?? null;
    if (!requestId) return;
    setRightView("diff");
    dispatch({ type: "open_artifact_loading", file, sid: focusedSid, requestId });
  };
  const openTurnDiff = (files: string[], diff: string) => {
    if (!diff || !confirmArtifactDiscard()) return;
    closeViewer();
    setRightView("diff");
    dispatch({ type: "set_artifact", artifact: {
      file: files.length === 1 ? files[0] : `本轮改动 · ${files.length} 个文件`,
      sid: focusedSid,
      kind: "gitdiff",
      sections: parseGitDiff(diff).filter((section) => files.includes(section.file)),
    } });
  };
  const openArchivedDiff = (turnId: string, revision: string, file: string) => {
    if (!confirmArtifactDiscard()) return;
    const requestId = wsRef.current?.sendGetDiff(file, theme, turnId, revision, focusedEngine) ?? null;
    if (!requestId) return;
    setSessionArtifacts(null);
    closeViewer();
    setRightView("diff");
    dispatch({ type: "open_artifact_loading", file, sid: focusedSid, requestId });
  };
  const loadTurnFilePage: LoadTurnFilePage = (turnId, revision, offset, signal) => {
    if (!focusedSid) return Promise.reject(new Error("请先选择会话。"));
    return turnFileRequestsRef.current.request({
      sid: focusedSid, engine: focusedEngine, turnId, revision, offset,
    }, () => wsRef.current?.sendGetTurnFileChanges(
      focusedSid, focusedEngine, turnId, revision, offset) ?? null, signal);
  };
  const previewFileForSid = (
    targetSid: string | null,
    file: string,
    line?: number,
    fromBrowser = false,
  ): boolean => {
    if (!targetSid) return false;
    if (!confirmArtifactDiscard()) return false;
    if (targetSid === activeBtwSid) setCenteredBtw(false);
    if (!fromBrowser) { setFileBrowser(null); setSessionArtifacts(null); }
    closeViewer();
    const requestId = uuid();
    if (!wsRef.current?.sendGetFilePreview(
      file, requestId, targetSid)) return false;
    setRightView("diff");
    dispatch({
      type: "open_file_loading",
      file,
      sid: targetSid,
      requestId,
      kind: isMarkdownPath(file) ? "md" : "file",
      line,
      fileSource: { sessionPath: file },
    });
    return true;
  };
  const previewFile = (file: string, line?: number) =>
    previewFileForSid(focusedSid, file, line);
  const previewBtwFile = (file: string, line?: number) =>
    previewFileForSid(activeBtwSid, file, line);

  const requestBackgroundTaskParameters = (sid: string, itemId: string,
    receive: (event: ProcessEvent | null) => void,
  ) => {
    const ws = wsRef.current;
    if (!ws) {
      receive(null);
      return () => {};
    }
    const requestId = uuid();
    const dispose = () => {
      window.clearTimeout(timeout);
      unsubscribe();
    };
    const finish = (detail: ProcessEvent | null) => {
      dispose();
      receive(detail);
    };
    const unsubscribe = setAgentDetailListener(message => {
      if (message.request_id !== requestId || message.session_id !== sid
          || message.run_id !== itemId || wsRef.current !== ws) return;
      const detail = message.authoritative !== false && !message.error
        ? message.events.find((event): event is ProcessEvent =>
          event.type === "process" && event.kind === "task" && event.item_id === itemId)
        : null;
      finish(detail ?? null);
    });
    const timeout = window.setTimeout(() => finish(null), 8000);
    if (!ws.sendGetAgentDetail(sid, itemId, undefined, undefined, undefined, 1, requestId)) {
      finish(null);
    }
    return dispose;
  };

  const openAgentDetail = (runId: string, title?: string) => {
    if (focusedEngine === "dsh" && focusedSid && !runId.startsWith("dsh@")) {
      if (pinsShowing) hidePinnedTurns();
      setDshPanel({sid: focusedSid, scope: activeScopeKey, selection: {kind: runId.startsWith("dsh-job-") ? "jobs" : "subagents"}}); return;
    }
    if (!focusedSid || space !== "code"
        || !rt.historyRevision) return;
    if (pinsShowing) hidePinnedTurns();
    setSessionArtifacts(null);
    closeViewer();
    const agent = rt.backgroundProcesses.find((block) => block.item_id === runId)
      ?? rt.turns.flatMap((turn) => turn.blocks).find((block) =>
        block.kind === "process" && block.item_id === runId);
    setAgentPanel({ sid: focusedSid, revision: rt.historyRevision,
      runId, title: title || "协作代理", engine: focusedEngine,
      status: agent?.kind === "process" ? agent.status : undefined });
  };
  const previewAgentFile = (file: string, line?: number) => {
    if (previewFileForSid(focusedSid, file, line)) setAgentPanel(null);
  };

  const previewDeviceFile = (sid: string | null | undefined, source: FilePreviewSource, line?: number): boolean => {
    const device = source.device;
    if (spaceRef.current !== "code" || !sid || !device
        || !isAbsolutePreviewPath(device.path) || !confirmArtifactDiscard()) return false;
    const requestId = uuid();
    deviceFileRead.current?.controller.abort();
    const controller = new AbortController();
    deviceFileRead.current = { id: requestId, controller };
    dispatch({ type: "open_file_loading", file: device.path, sid, requestId, line,
      kind: isMarkdownPath(device.path) ? "md" : "file", fileSource: source });
    const complete = (result: FilePreview) => {
      if (controller.signal.aborted) return;
      dispatch({ type: "event", event: { ...result, sid, request_id: requestId, writable: false } });
    };
    void viewerRequest<FilePreview>(`/api/device-previews/${encodeURIComponent(device.id)}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: device.path }), signal: controller.signal,
    }).then(result => {
      if (result.type !== "file_preview" || result.directory) throw new Error("所选设备返回了无效的文件预览");
      complete(result);
    }).catch(reason => complete({
      v: PROTOCOL_VERSION, type: "file_preview", ts: Date.now() / 1000, request_id: requestId,
      path: device.path, format: isMarkdownPath(device.path) ? "markdown" : "text",
      content: "", size: 0, mtime_ns: "0", truncated: false,
      error: reason instanceof Error ? reason.message : "读取所选设备上的文件失败",
    }));
    return true;
  };
  const canPreviewOnDevice = (id: string) => remoteDevices.some(
    device => device.machine_id === id && device.online && device.file_preview === true,
  );
  const switchPreviewDevice = (id: string, suppliedPath?: string): boolean => {
    const artifact = stateRef.current.artifact;
    const source = artifact?.fileSource;
    if (!artifact?.sid || !source || spaceRef.current !== "code") return false;
    if (id === machineId) return previewFileForSid(artifact.sid, source.sessionPath, artifact.line, !!fileBrowser?.preview);
    if (!canPreviewOnDevice(id)) return false;
    const path = suppliedPath ?? source.device?.path ?? source.sessionPath;
    return previewDeviceFile(artifact.sid, { ...source, device: { id, path } }, artifact.line);
  };
  const makePreviewDeviceSelection = (id: string, onSelect: PreviewDeviceSelection["onSelect"],
    { path, pathToEdit, labelSessionDevice = false }: {
      path?: string; pathToEdit?: string; labelSessionDevice?: boolean;
    } = {}): PreviewDeviceSelection => {
    const choices: PreviewDeviceSelection["choices"] = remoteDevices.map(device => ({
      id: device.machine_id, label: device.label, online: device.online,
      available: device.online && (device.machine_id === machineId || device.file_preview === true),
    }));
    if (!choices.some(device => device.id === machineId)) {
      choices.unshift({ id: machineId, label: machineId, online: state.wrapperOnline, available: state.wrapperOnline });
    }
    if (labelSessionDevice) {
      const [sessionDevice] = choices.splice(choices.findIndex(device => device.id === machineId), 1);
      choices.unshift({ ...sessionDevice, label: "会话设备", detail: sessionDevice.label });
    }
    return {
      choices, sessionDevice: machineId,
      current: choices.find(device => device.id === id) ?? { id, label: id, online: false, available: false },
      needsFilePath: path !== undefined && !isAbsolutePreviewPath(path),
      pathToEdit,
      onOpen: () => { void refreshDevicesRef.current?.(); },
      onSelect,
    };
  };
  const artifactSource = state.artifact?.fileSource;
  const previewDevice = space === "code" && !artifactsShowing && artifactSource
    && (artifactSource.device || remoteDevices.some(device => device.machine_id !== machineId))
    ? makePreviewDeviceSelection(artifactSource.device?.id ?? machineId, switchPreviewDevice, {
        path: artifactSource.device?.path ?? artifactSource.sessionPath,
      }) : undefined;
  const refreshArtifactFile = (file: string, line?: number) => {
    const artifact = stateRef.current.artifact;
    const source = artifact?.fileSource;
    return source?.device
      ? previewDeviceFile(artifact?.sid, source, line)
      : previewFileForSid(artifact?.sid ?? focusedSid, source?.sessionPath ?? file, line, !!fileBrowser?.preview);
  };
  const previewArtifactFile = (file: string, line?: number) => {
    const artifact = stateRef.current.artifact;
    const device = artifact?.fileSource?.device;
    return device
      ? previewDeviceFile(artifact?.sid, { sessionPath: file, device: { id: device.id, path: file } }, line)
      : previewFileForSid(artifact?.sid ?? focusedSid, file, line, !!fileBrowser?.preview);
  };
  const previewMarkdown = (file: string) => previewFile(file);
  const openFiles = (path = ".") => {
    if (!focusedSid || !confirmArtifactDiscard()) return;
    if (pinsShowing) hidePinnedTurns();
    setSessionArtifacts(null);
    closeViewer();
    setAgentPanel(null);
    dispatch({ type: "clear_artifact" });
    setFileBrowser({ sid: focusedSid, machineId, engine, space,
      path, preview: false, id: uuid() });
  };
  const openSessionArtifacts = (sid = visibleParentSid) => {
    if (!sid || !visibleParentSid || !confirmArtifactDiscard()) return;
    if (pinsShowing) hidePinnedTurns();
    closeViewer();
    setCenteredBtw(false);
    setAgentPanel(null);
    setFileBrowser(null);
    dispatch({ type: "clear_artifact" });
    setSessionArtifacts({ parentSid: visibleParentSid, sid, machineId,
      engine: focusedEngine, space, selected: null, previewDeviceId: machineId, devicePaths: {}, id: uuid() });
  };
  const selectSessionArtifact = (entry: SessionArtifactInfo, requestedDevice?: string,
    { file = entry.path, devicePath, line }: {
      file?: string; devicePath?: string; line?: number;
    } = {}): boolean => {
    const owner = sessionArtifacts;
    if (!owner || !artifactsShowing) return false;
    const switchable = owner.space === "code" && isDevicePreviewArtifact(entry);
    if (!entry.available && !switchable) return false;
    const id = requestedDevice ?? owner.previewDeviceId;
    const remote = switchable && id !== owner.machineId;
    const pathKey = JSON.stringify([id, file]);
    if (remote) {
      const path = devicePath ?? owner.devicePaths[pathKey] ?? file;
      if (!previewDeviceFile(owner.sid, { sessionPath: file, device: { id, path } }, line)) return false;
    } else if (file !== entry.path) {
      if (!previewFileForSid(owner.sid, file, line, true)) return false;
    } else {
      if (!confirmArtifactDiscard()) return false;
      const requestId = uuid();
      if (!wsRef.current?.sendGetSessionArtifactPreview(owner.sid,
        owner.engine, owner.space, entry.id, requestId)) return false;
      dispatch({ type: "open_file_loading", file, sid: owner.sid,
        requestId, kind: isMarkdownPath(file) ? "md" : "file", line,
        fileSource: switchable ? { sessionPath: file } : undefined });
    }
    setSessionArtifacts(current => {
      if (current?.id !== owner.id) return current;
      const devicePaths = remote && devicePath !== undefined && devicePath !== (current.devicePaths[pathKey] ?? file)
        ? { ...current.devicePaths, [pathKey]: devicePath } : current.devicePaths;
      return { ...current, selected: entry, previewDeviceId: switchable ? id : current.previewDeviceId, devicePaths };
    });
    return true;
  };
  const authorizePreview = (
    authorization: PreviewAuthorizationState,
    decision: "allow" | "deny",
  ): boolean => {
    const artifact = stateRef.current.artifact;
    const targetSid = artifact?.sid;
    if (!artifact || !targetSid) return false;
    const activeAuthorization = artifact.authorization
      ?? Object.values(artifact.assets ?? {}).find(
        (asset) => (
          asset.authorization?.authorizationId
            === authorization.authorizationId
          && asset.authorization.requestId === authorization.requestId
        ),
      )?.authorization;
    if (!activeAuthorization
        || activeAuthorization.authorizationId
          !== authorization.authorizationId
        || activeAuthorization.requestId !== authorization.requestId
        || activeAuthorization.status !== "required") return false;
    if (!wsRef.current?.sendAuthorizePreview(
      authorization.authorizationId,
      authorization.requestId,
      decision,
      targetSid,
    )) return false;
    dispatch({
      type: "submit_preview_authorization",
      sid: targetSid,
      authorizationId: authorization.authorizationId,
      requestId: authorization.requestId,
    });
    return true;
  };
  const saveMarkdown = (file: string, content: string, expectedSize: number,
                        expectedMtimeNs: string, expectedRevision: string): string | null => {
    const artifact = stateRef.current.artifact;
    if (artifact?.fileSource?.device) return null;
    const targetSid = artifact?.sid ?? focusedSid;
    if (!targetSid) return null;
    const requestId = uuid();
    if (!wsRef.current?.sendSaveMarkdown(
      file, content, expectedSize, expectedMtimeNs, expectedRevision,
      requestId, targetSid)) return null;
    dispatch({ type: "start_file_save", requestId, content });
    return requestId;
  };
  // Each side chat stays pinned to its parent. Panel visibility is a pure view
  // concern. Only closeBtw asks the Wrapper to release a tab.
  const createBtw = (restoreSid?: string, input?: SidechatDraft) => {
    const parentSid = visibleParentSid;
    if (!btwPanelKey || !parentSid || pendingBtwByParentRef.current.has(parentSid)) return false;
    const requestId = wsRef.current?.sendOpenBtw(restoreSid ?? parentSid) ?? null;
    if (!requestId) {
      setBtwOpeningFor(parentSid, "侧聊请求未发送，请检查连接后重试。");
      return false;
    }
    pendingBtwByParentRef.current.set(parentSid, { requestId, space, input });
    const requestParents = btwRequestParentsRef.current;
    requestParents.set(requestId, parentSid);
    while (requestParents.size > 64) {
      const oldest = requestParents.keys().next().value as string | undefined;
      if (!oldest) break;
      requestParents.delete(oldest);
    }
    setBtwOpeningFor(parentSid, true);
    setBtwFocusScope(panelScope("btw"));
    return true;
  };
  const showCenteredBtw = () => {
    if (!btwPanelKey) return;
    btwChatViewRef.current?.prepareLayoutChange();
    setCenteredBtw(true);
    setBtwFocusScope(btwScope);
    if (!activeBtwGroup && !btwOpening && !dshSides?.saved.length) createBtw();
  };
  const dismissCenteredBtw = () => {
    btwChatViewRef.current?.prepareLayoutChange();
    setCenteredBtw(false);
  };
  const toggleCenteredBtw = () => {
    if (btwExpanded) dismissCenteredBtw();
    else showCenteredBtw();
  };
  const openBtw = (expanded = false, fresh = false, input?: SidechatDraft) => {
    if (expanded) { showCenteredBtw(); return; }
    if (!btwPanelKey || !confirmArtifactDiscard()) return false;
    setCenteredBtw(false);
    setSessionArtifacts(null);
    setDshPanel(null);
    closeViewer();
    setAgentPanel(null);
    setFileBrowser(null);
    setRightView("btw");
    setBtwFocusScope(btwScope);
    setBtwPanelScopes(current => setBtwPanelScope(current, btwPanelKey, true));
    if (fresh) return createBtw(undefined, input);
    if (!activeBtwGroup && !btwOpening && !dshSides?.saved.length) return createBtw();
    return true;
  };
  const quoteBtw = (quote: string) => {
    if (!visibleParentSid || !openBtw(false, engine === "dsh")) return;
    if (activeBtwSid && engine !== "dsh") {
      btwDraftsRef.current.setQuote(activeBtwDraftKey, quote);
      return;
    }
    const pending = pendingBtwByParentRef.current.get(visibleParentSid);
    if (pending) pending.quote = quote;
  };
  const collapseBtw = () => {
    if (btwExpanded) { dismissCenteredBtw(); return; }
    if (btwPanelKey) setBtwPanelScopes(
      current => setBtwPanelScope(current, btwPanelKey, false));
  };
  const dockBtw = () => {
    if (!confirmArtifactDiscard()) return;
    openBtw();
    dismissCenteredBtw();
  };
  const dockPanel = () => setExpandedPanelScopes(current => current.filter(scope => scope !== rightPanelKey));
  const togglePanelExpanded = () => {
    if (panelExpanded) dockPanel();
    else if (rightPanelKey) setExpandedPanelScopes(current => [...current, rightPanelKey].slice(-16));
  };
  const selectBtw = (sid: string) => {
    const parentSid = visibleParentSid;
    if (!parentSid) return;
    dispatch({ type: "select_btw", parentSid, btwSid: sid });
    setBtwFocusScope(panelScope("btw"));
  };
  const sendBtw = (
    prompt: string, images?: QueryImg[], files?: QueryFile[], steer = false,
  ): boolean => {
    const sid = activeBtwSid;
    const ws = wsRef.current;
    if (!sid || !ws || runtimeIsReadOnly(sid)) return false;
    const runtime = stateRef.current.runtimes[sid];
    const awaitingAcceptance = !!(
      ws.pendingQueryFor(sid) || runtime?.acceptancePending
    );
    const concurrent = activeBtwGroup?.chats.find(chat => chat.sid === sid)?.engine === "claude";
    if (steer && (!runtime || !canSubmitSteer(runtime, concurrent ? "claude" : undefined))) {
      dispatch({ type: "command_error", detail: "引导仍在等待确认或已达到上限，请稍后再试。" });
      return false;
    }
    const query = { prompt, images, files };
    if (!steer && (awaitingAcceptance || runtime?.queue.length || runtime?.pendingSend)) {
      const delivery = awaitingAcceptance
        ? "replace" : "queue";
      const currentState = stateRef.current;
      const unconfirmed = collectUnconfirmedQueries(
        currentState.runtimes,
        delivery === "replace" ? sid : undefined,
      );
      if (!canEnqueueQuery(
        unconfirmed,
        query,
        deferredQueueCapacity(
          currentState, delivery === "replace" ? sid : undefined),
      )) return false;
      return sendDeferredQuery(sid, query, delivery);
    }
    const msg_id = uuid();
    const accepted = steer
      ? ws.sendSteerTo(sid, prompt, msg_id, images, files)
      : ws.sendQueryTo(sid, prompt, msg_id, images, files);
    if (!accepted) return false;
    dispatch({
      type: steer ? "steer_sent" : "query_sent", concurrent, sid, ...query, msg_id, ts: Date.now(),
    });
    return true;
  };
  const steerBtw = (prompt: string, images?: QueryImg[], files?: QueryFile[]): boolean =>
    sendBtw(prompt, images, files, true);
  const interruptBtw = (sid: string) => {
    if (runtimeIsReadOnly(sid)) return;
    wsRef.current?.sendInterruptTo(sid);
  };
  const setBtwModel = (sid: string, model: string) => {
    if (runtimeIsReadOnly(sid)) return;
    wsRef.current?.sendSetModelTo(sid, model);
  };
  const setBtwEffort = (sid: string, effort: string) => {
    if (runtimeIsReadOnly(sid)) return;
    wsRef.current?.sendSetEffortTo(sid, effort);
  };
  const setBtwAutoCompact = (
    sid: string, selection: AutoCompactSelection,
  ): boolean => {
    if (runtimeIsReadOnly(sid)) return false;
    return wsRef.current?.sendSetAutoCompactTo(
      sid, selection.mode, selection.thresholdTokens) ?? false;
  };
  const closeBtw = (btwSid = activeBtwSid) => {
    if (!btwSid) return;
    const groups = stateRef.current.btwByParentSid;
    const parentSid = Object.keys(groups).find(key => groups[key].chats.some(c => c.sid === btwSid));
    if (!parentSid) return;
    const hidden = parentSid !== visibleParentSid;
    if (hidden && !stateRef.current.btwCatalogReady) return;
    const chat = groups[parentSid].chats.find(c => c.sid === btwSid)!;
    const target = stateRef.current.runtimes[btwSid];
    const hasActiveWork = !!target && (
      target.state !== "idle" || target.mirroredRunning
      || !!target.acceptancePending || !!target.pendingSend
      || target.queue.length > 0
    );
    if (!hidden && chat.engine !== "dsh" && hasActiveWork && !window.confirm(
      "这个侧边对话仍在工作或有排队消息，确定关闭并丢弃吗？")) return;
    if (!wsRef.current?.sendCloseBtw(btwSid)) return;
    // The visible space cannot identify a hidden draft, and native DSH may
    // reject archiveUnused. Wait for the close receipt or catalog sync.
    if (hidden || chat.engine === "dsh") return;
    const tracked = activeBtwByParentRef.current.get(parentSid);
    if (tracked?.sid === btwSid) activeBtwByParentRef.current.delete(parentSid);
    btwDraftsRef.current.delete(composerDraftKey(
      machineId, space,
      chat.engine,
      `btw:${btwSid}`,
    ));
    setCompletionReceipts((receipts) => acknowledgeCompletion(
      receipts, parentSid, { btwSid }));
    dispatch({ type: "clear_btw", parentSid, btwSid });
  };
  // Header tab switch between the two right-slot views (opening the target lazily).
  const switchRight = (v: RightPanelView) => {
    if (fileBrowser && !confirmArtifactDiscard()) return;
    if (pinsShowing) hidePinnedTurns();
    setFileBrowser(null);
    if (v === "diff") {
      setRightView("diff");
      if (!state.artifact) getDiff("");
    } else {
      openBtw();
    }
  };
  shortcutRef.current = {
    artifact: state.artifact, btwSid: activeBtwSid, btwAvailable: !!btwPanelKey, rightView,
    getDiff, openBtw, collapseBtw, toggleCenteredBtw,
    newDshSidechat: dshSides ? () => openBtw(false, true) : undefined,
    togglePinnedTurns: () => {
      if (!pinsShowing) return openPinnedTurns();
      hidePinnedTurns();
      return true;
    },
  };
  const logout = async () => {
    try {
      const response = await fetch("/api/logout", {
        method: "POST", credentials: "same-origin", cache: "no-store",
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      // Relay revocation is authoritative; a provider outage must not block
      // logout. The native shell retains a failed invalidation for next login.
      if (hasHarmonyPush()) void disableRemotePush();
      try { localStorage.removeItem(MANUAL_UNREAD_STORAGE); } catch { /* Private browsing. */ }
      await import("./cache").then((module) => module.clearCache());
      await historyPageCacheRef.current.clear();
      wsRef.current?.stop();
      pendingCreateRef.current = null;
      createRequestsRef.current.clear();
      pendingSessionDeletes.current.clear();
      pendingBtwByParentRef.current.clear();
      pendingSessionForkRef.current = null;
      pendingWorktreeForkRef.current = null;
      pendingSessionMigrationRef.current = null;
      clearForkFocusLease(false);
      setMigrateSession(null);
      setMigrateCreating(false);
      setMigrateError(null);
      sessionActivityPendingRef.current.clear();
      activeBtwByParentRef.current.clear();
      btwRequestParentsRef.current.clear();
      historyInvalidationsRef.current.clear();
      historyInvalidationGenerationsRef.current.clear();
      historyCacheEpochRef.current.clear();
      historyRequestsRef.current.clear();
      clearTurnNavigationReads();
      clearTurnNavigation();
      clearHistoryDetailRequests();
      historyPageScopesRef.current.clear();
      composerDraftsRef.current.clear();
      clearChatMediaResumes();
      btwDraftsRef.current.clear();
      questionDraftsRef.current.clear();
      asyncQuestions.clear();
      setCenteredBtwScopes([]);
      setCreateError(null);
      setForkingPointId(null);
      setForkWorktreeSession(null);
      setForkWorktreeCreating(false);
      setForkWorktreeError(null);
      setBtwOpeningByParentSid({});
      setCompletionReceipts({});
      btwCompletionsRef.current.clear();
      dispatch({ type: "reset" });
      setRestoringSurfaceScope(null);
      setPinnedPanel(null);
      setPinJump(null);
      setPinNotice("");
      setPinAccount(undefined);
      setAuthed(false);
    } catch {
      dispatch({ type: "command_error", detail: "退出失败：服务暂不可用，请稍后重试" });
    }
  };
  const updateNotificationMode = async (mode: NotificationMode): Promise<boolean> => {
    changingNotificationModeRef.current = true;
    const scopeChanged = () => notificationScopeRef.current.authed !== authed;
    try {
      if (hasHarmonyPush()) {
        if (mode !== "off" && !await requestHarmonyPermission()) return false;
        if (scopeChanged()) return false;
        const machineIds = JSON.parse(notificationMachineIdsKey) as string[];
        if (mode !== "off" && !machineIds.length) return false;
        const target = mode === "off" ? null : { machineIds, mode };
        const result = await pushCoordinatorRef.current?.setTarget(target, true);
        if (scopeChanged()) return false;
        if (mode === "off" ? !!harmonyPushSnapshot().error
          : result?.bound?.mode !== mode || result?.state !== "remote"
            || !!harmonyPushSnapshot().error) return false;
        if (mode !== "off") confirmHarmonyPermission();
      } else if (mode !== "off") {
        if (typeof Notification === "undefined") {
          dispatch({ type: "command_error", detail: "当前浏览器不支持系统通知。" });
          return false;
        }
        const permission = Notification.permission === "granted"
          ? "granted" : await Notification.requestPermission();
        if (permission !== "granted") {
          dispatch({ type: "command_error", detail: "通知权限未开启，设置没有更改。" });
          return false;
        }
      }
      writeNotificationMode(localStorage, mode);
      setNotificationMode(mode);
      return true;
    } finally {
      changingNotificationModeRef.current = false;
      if (scopeChanged() || notificationScopeRef.current.machineIdsKey !== notificationMachineIdsKey) {
        recheckNotificationBinding();
      }
    }
  };
  const activeDevice = remoteDevices.find(
    (device) => device.machine_id === machineId);
  const versionNotice = deviceVersionNotice(activeDevice?.compatibility);
  const versionBlocked = deviceProtocolBlocked(activeDevice?.compatibility);
  const connectionPhase = ownsDeviceState
    ? headerConnectionPhase(state.connState, state.wrapperOnline,
        rt.replaying || historyView.recovering, state.banner, state.wrapperConnection)
    : "connecting";
  const connectionSyncing = connectionPhase === "connecting" || connectionPhase === "syncing";
  // Before the first session list arrives an empty runtime says nothing
  // about whether the user has history. Leave connection errors visible.
  const awaitingSessionFocus = !focusedSid && (
    devicesLoadState === "idle" || devicesLoadState === "loading"
    || (hasSelectedDevice && !versionBlocked
      && !engineSetupError && (connectionSyncing || activeDeviceOnline))
  );
  const reserveQuestionSlot = awaitingSessionFocus && questionHeaderEnabled;
  const questionPlaceholder = <span className="qa-open" aria-hidden="true" style={{ visibility: "hidden" }} />;
  const canLoadTurnDetail = activeDeviceOnline && !!rt.historyRevision
    && !rt.historyInvalidated && !historyView.recovering;
  // A native client can advance the transcript without a wrapper-owned turn.
  // Present that mirrored activity as running in every status surface while
  // leaving Composer on the authoritative write state (so a read-only App turn
  // never gains a Stop button it cannot actually control).
  const focusedSessionState = state.sessions.find(
    (session) => session.session_id === focusedSid)?.state;
  const effectiveState = mergeSessionActivityState(
    focusedSessionState, rt.state, rt.mirroredRunning,
  ) ?? rt.state;
  const waitingForSubagents = focusedEngine === "antigravity" && rt.geminiWaitingForSubagents;
  const protectBackgroundSubagents = focusedEngine === "antigravity"
    && rt.backgroundProcesses.some(item => item.processKind === "agent" && item.status === "running");
  const dshConnectionError = focusedEngine === "dsh" && !state.newChat
    && rt.dsh?.connected === false ? rt.dsh.error ?? null : null;
  const focusedDshPresetId = space === "code" && focusedEngine === "dsh" && !state.newChat
    ? rt.dsh?.agent_preset : null;
  const focusedDshPresetName = focusedDshPresetId
    ? state.dshPresets?.find(preset => preset.id === focusedDshPresetId)?.name ?? focusedDshPresetId
    : null;
  // Fail closed when a migrated cache contains colliding display aliases. A
  // session-level running bit alone must never animate the wrong historical
  // row, another account, or a read-only browse projection.
  // A desktop-owned thread has no resident turn_binding or live_seq. Use
  // only the active head of the accepted history for display, never to
  // grant input or turn-control rights.
  const mirroringCodex = focusedEngine === "codex" && activeDeviceOnline
    && !archivedBrowse && rt.mirroredRunning;
  const mirrorHead = mirroringCodex && rt.historyHeadTurns.some(
    turn => !turn.done && turn.id === rt.historyNewestId)
    ? rt.historyNewestId : null;
  const runtimeActiveOwnerId = mirroringCodex ? mirrorHead : displayActiveTurnOwnerId(
    rt.liveOwner?.turnId, rt.acceptancePending);
  const displayActiveOwnerId = historyView.recovering
    ? historyView.activeOwnerId : runtimeActiveOwnerId;
  const runtimeHasActiveTurn = rt.state !== "idle" || rt.mirroredRunning
    || !!rt.acceptancePending;
  const activeTurnCandidates = activeTurnCandidateIds(
    historyView.turns,
    displayActiveOwnerId,
    !historyView.browsing && runtimeHasActiveTurn
      && (!historyView.recovering || !!historyView.activeOwnerId),
  );
  const activeTurnId = activeTurnCandidates.length === 1
    ? activeTurnCandidates[0] : null;
  const ambiguousActiveTurnIds = activeTurnCandidates.length > 1
    ? activeTurnCandidates : [];
  const queuedEditorRuntime = queuedQueryEditor
    ? state.runtimes[queuedQueryEditor.sid] : undefined;
  const queuedEditorItem = queuedQueryEditor &&
    (queuedEditorRuntime?.pendingSend?.msg_id === queuedQueryEditor.msgId
      ? queuedEditorRuntime?.pendingSend
      : queuedEditorRuntime?.queue.find(item => item.msg_id === queuedQueryEditor.msgId));

  function openSidebarDraft(profileId?: string, cwd?: string) {
    if (!confirmArtifactDiscard()) return;
    clearForkFocusLease(false);
    cancelPendingNotificationTarget();
    pendingCreateRef.current = null;
    setCreateError(null);
    setStatusOpenSid(null);
    setNewChatAutoFocus(true);
    setRestoringSurfaceScope(null);
    wsRef.current?.setFocusedSid(null);
    dispatch({
      type: "enter_new_chat", cwd: cwd ?? "~", cwdSource: cwd === undefined ? "default" : "explicit",
      claudeProfileId: engine === "claude" ? profileId ?? newChatClaudeProfileId : null,
      codexProfileId: engine === "codex" ? profileId ?? newChatCodexProfileId : null,
      antigravityProfileId: engine === "antigravity" && profileId !== "default" ? profileId : null,
    });
    if (isMobile()) setSidebarOpen(false);
  }

  return (
    <ViewerPagesProvider scope={visibleParentSid && authed
      ? { machineId, sid: visibleParentSid, space, engine } : null} onOpen={openViewerPage}>
    <AgentSettingsProvider listener={agentSettingsListenerRef} claude={focusedEngine === "claude"}
      processes={rt.backgroundProcesses}
      sid={space === "code" && (focusedEngine === "claude" || focusedEngine === "codex" || focusedEngine === "dsh")
        ? visibleParentSid ?? null : null}
      ws={activeDeviceOnline ? wsRef.current : null}>
    <RemoteViewerContext.Provider value={visibleParentSid ? openViewerLink : null}>
    <ProcessAppearance value={appearance.processAppearance}>
    <SidebarShell controller={sidebar} panelOpen={visibleRightPanel !== null && !panelExpanded && !(visibleRightPanel === "btw" && btwExpanded)}>
      <SidebarState controller={sidebar}>{sidebarOpen => <Suspense fallback={null}><SessionsSidebar maintenance={appUpdates.maintenance}
        open={sidebarOpen}
        sessionLayout={appearance.sessionLayout}
        onOpenChange={setSidebarOpen}
        engine={engine}
        space={space}
        profileScopeKey={activeScopeKey}
        antigravityProfiles={state.antigravityProfiles}
        claudeProfiles={state.claudeProfiles}
        defaultClaudeProfileId={state.defaultClaudeProfileId}
        codexProfiles={state.codexProfiles}
        defaultCodexProfileId={state.defaultCodexProfileId}
        onSpaceChange={switchSpace}
        sessions={state.sessions}
        liveStates={liveSessionStates}
        runningSideChats={runningSideChats}
        backgroundCounts={claudeBackgroundCounts}
        completionBadges={completionBadges}
        activeSessionId={focusedSid}
        machineId={machineId}
        readSearch={readSearch}
        searchMode={canReadMode ? searchMode : undefined} requestSearchMode={canReadMode ? requestSearchMode : undefined}
        readDsh={engine === "dsh" ? dshApi.read : undefined}
        dshApi={engine === "dsh" && activeDeviceOnline && !appUpdates.maintenance ? dshApi : undefined}
        dshTurns={engine === "dsh" && visibleParentSid === focusedSid && rt.syncReady && !rt.loading
          && !rt.replaying && !rt.awaitingFocusState && !historyView.browsing && !historyView.recovering
          && !pinsShowing ? rt.turns : undefined}
        selectRef={sidebarSelect}
        onDshSearch={(sid, term, query, match) => {
          if (!confirmArtifactDiscard()) return false;
          cancelPendingNotificationTarget();
          setPinnedPanel(null);
          setPinJump(null);
          setSearchJump(null);
          // Preview is read-only. A new draft has no parent to anchor the panel.
          setDshPanel({ sid: visibleParentSid ?? sid, scope: activeScopeKey,
            search: { parent: visibleParentSid, term },
            selection: { kind: "conversation", target: sid, query, match } });
          if (isMobile()) setSidebarOpen(false);
          return true;
        }}
        onSelect={(id, target) => {
          if (!confirmArtifactDiscard()) return false;
          cancelPendingNotificationTarget();
          const selected = state.sessions.find((s) => s.session_id === id);
          if (!selected) return false;
          setSearchJump(target ? { ...target, scope: activeScopeKey, sid: id } : null);
          focusListedSession(selected);
          return true;
        }}
        onNew={openSidebarDraft}
        onNewInDir={(cwd, profileId) => openSidebarDraft(profileId, cwd)}
        onDirectoryAction={(cwd, action, profileId) => {
          if (engine !== "claude" && engine !== "codex") return;
          setDirectoryScope({ cwd, action, profile_id: profileId, engine, machineId });
        }}
        onClose={() => setSidebarOpen(false)}
        onRename={(id, title) => wsRef.current?.sendRenameSession(id, title, engine, space)}
        onArchive={(id, archived) => { wsRef.current?.sendArchiveSession(id, archived, engine, space); }}
        onPin={(session, pinned) => {
          const target = sessionCommandTarget(session, engine, space);
          const surfaceKey = `${target.space}:${target.engine}`;
          const cached = sessionListsBySurfaceRef.current[surfaceKey];
          if (cached) {
            sessionListsBySurfaceRef.current[surfaceKey] = setSessionPinned(
              cached, session.session_id, pinned);
          }
          dispatch({ type: "set_session_pinned", sid: session.session_id, pinned });
          wsRef.current?.sendPinSession(
            session.session_id, pinned, target.engine, target.space);
        }}
        onDelete={(id) => {
          const deleted = state.sessions.find(
            (session) => session.session_id === id);
          if (!deleted) return;
          const target = sessionCommandTarget(deleted, engine, space);
          setDeleteSession({ id, title: deleted.summary || deleted.first_prompt || id,
            cwd: deleted.cwd ?? "", scope: activeScopeKey, ...target });
        }}
        onForkWorktree={openForkWorktree}
        forkPending={!!forkingPointId || forkWorktreeCreating}
        onForkGemini={session => {
          if (confirmArtifactDiscard()) forkSession(session.session_id, "antigravity");
        }}
        onMigrate={openSessionMigration}
      /></Suspense>}</SidebarState>
      {deleteSession?.scope === activeScopeKey && <Suspense fallback={null}>
        <SessionDeleteSheet key={deleteSession.id} title={deleteSession.title} cwd={deleteSession.cwd}
        disabledReason={appUpdates.maintenance ? "设备正在更新"
          : isSessionDeleteBlockedByState(liveSessionStates[deleteSession.id]) ? "会话空闲后可删除" : undefined}
          work={deleteSession.space === "work"} onClose={() => setDeleteSession(null)} onConfirm={() => {
          const { id, engine: targetEngine, space: targetSpace } = deleteSession;
          const requestId = wsRef.current?.sendDeleteSession(id, targetEngine, targetSpace);
          if (!requestId) return false;
          const pending = pendingSessionDeletes.current;
          pending.set(requestId, {
            sid: id, scope: sessionScopeKey(machineId, targetEngine, targetSpace),
          });
          if (pending.size > 64) pending.delete(pending.keys().next().value!);
          setDeleteSession(null);
          return true;
        }} />
      </Suspense>}
      {directoryScope && directoryScope.machineId === machineId && directoryScope.engine === engine && space === "code" && <Suspense fallback={null}>
        <DirectoryActionSheet key={`${directoryScope.machineId}:${directoryScope.engine}:${directoryScope.cwd}:${directoryScope.profile_id}:${directoryScope.action}`}
          scope={directoryScope} machineLabel={activeDevice?.label ?? machineId} listen={listenDirectory}
          prepare={scope => wsRef.current?.sendPrepareDirectoryAction(scope) ?? null}
          run={(planId, targetEngine) => wsRef.current?.sendRunDirectoryAction(planId, targetEngine) ?? null}
          onClose={() => setDirectoryScope(null)} />
      </Suspense>}
      {rewind.view && focusedEngine === "claude" && space === "code" && <Suspense fallback={null}>
        <RollbackSheet key={`${focusedComposerDraftKey}:${rewind.view.target?.checkpointId ?? "picker"}`}
          {...rewind.view} choices={rewindChoices(historyView.turns)} disabledReason={rewindDisabledReason}
          onClose={rewind.close} onChoose={rewind.open} onConfirm={rewind.confirm}
          onLoadMore={!rewind.view.target && historyView.hasMore && historyView.pagingReady
            ? () => { loadOlderHistoryPage(); } : undefined} />
      </Suspense>}
      {dirPickerOpen && <Suspense fallback={null}><DirPicker
        open={dirPickerOpen}
        path={state.dirPicker?.path ?? null}
        parent={state.dirPicker?.parent ?? null}
        dirs={state.dirPicker?.dirs ?? []}
        responseRequestId={state.dirPicker?.requestId ?? null}
        onBrowse={(p) => wsRef.current?.sendListDir(p) ?? null}
        onConfirm={(cwd) => { if (state.newChat) dispatch({ type: "set_new_chat_cwd", cwd, cwdSource: "explicit" }); setDirPickerOpen(false); }}
        onClose={() => setDirPickerOpen(false)}
      /></Suspense>}
      {migrateSession !== null && <Suspense fallback={null}><DirPicker
        key={`migration-${migrateSession?.session_id ?? "closed"}-${migrateSession?.cwd ?? "unset"}`}
        open={migrateSession !== null}
        path={state.dirPicker?.path ?? null}
        parent={state.dirPicker?.parent ?? null}
        dirs={state.dirPicker?.dirs ?? []}
        responseRequestId={state.dirPicker?.requestId ?? null}
        initialPath={migrateSession?.cwd ?? null}
        title="迁移 Codex 会话"
        confirmLabel="迁移到此目录"
        busy={migrateCreating}
        error={migrateError}
        waitForInitialBrowse
        onBrowse={(p) => wsRef.current?.sendListDir(p) ?? null}
        onConfirm={submitSessionMigration}
        onClose={closeSessionMigration}
      /></Suspense>}
      <section className={`pane ${space}-pane`}>
        <header className={`c-head ${space}-head${focusedDshPresetName ? " has-dsh-mode" : ""}`}>
          <div className={questionScope || reserveQuestionSlot ? "qa-heading" : "header-primary"}>
          <div className="titlewrap">
            <div className="ttl">
              <SidebarState controller={sidebar}>{sidebarOpen => <SidebarToggle className="surface-head-title" open={sidebarOpen} onOpenChange={setSidebarOpen}>
                <span className="surface-head-mark"><Icon name={space === "work" ? "work" : "code"} size={18} /></span>
                <span>{space === "work" ? "Chat" : "Code"}</span>
              </SidebarToggle>}</SidebarState>
              {focusedDshPresetName && <span className="dsh-session-mode"
                title={focusedDshPresetName} aria-label={`当前会话模式：${focusedDshPresetName}`}>
                {focusedDshPresetName}
              </span>}
            </div>
            <div className="sub">{space === "work" ? "私有工作区 · " : ""}{focusedNativeSessionId ? `session ${shortSessionId(focusedEngine, focusedNativeSessionId)}` : "connected"}</div>
          </div>
          <HeaderFeedback versionNotice={versionNotice} versionBlocked={versionBlocked}
            engineConnectionError={focusedEngine === "dsh" ? dshConnectionError : null}
            pageReload={{ onReload: webUpdate.reload, updating: webUpdate.updating, message: webUpdate.message }}
            maintenance={maintenanceFeedback}
            onOpenUpdates={() => setAppUpdateOpen(true)} update={webUpdate.id ? {
            id: webUpdate.id, version: webUpdate.version!, message: webUpdate.message,
            updating: webUpdate.updating, onReload: webUpdate.reload,
          } : undefined} deviceScope={machineId} sessionScope={`${activeScopeKey}:${focusedSid ?? "new"}`}
            phase={connectionPhase}
            banner={state.banner} bannerRevision={state.bannerRevision}
            notices={rt.notices.filter(isHeaderNotice)}
            onDismissBanner={(banner, revision) => dispatch({ type: "dismiss_banner", banner, revision })}
            onDismissNotice={(noticeId) => {
              if (focusedSid) dispatch({ type: "dismiss_notice", sid: focusedSid, noticeId });
            }} />
          </div>
          {/* Apply the same responsive header layout before the session ID is known. */}
          {reserveQuestionSlot && questionPlaceholder}
          {questionScope && <Suspense fallback={questionPlaceholder}>
            <ClaudeQuestionHistory key={questionScope} turns={chatTurns}
              codex={focusedEngine === "codex"} pendingReplyId={rt.acceptancePending}
              blocked={!!rightPanelKey}
              pending={readingQuestions && !completeTurns && !!turnNavigationSource && archiveSupported
                && state.connState === "connected" && state.wrapperOnline && !!archiveAnchor && rt.historyHeadKnown}
              partial={historyView.hasMore || historyView.hasNewer}
              failed={navigationArchive.failed}
              onLayoutChange={() => pinnedChatRef.current?.prepareLayoutChange()}
              onRead={() => {
                if (historyView.hasMore || historyView.hasNewer || !rt.historyHeadKnown) requestQuestionArchive(questionScope);
                if (navigationArchive.failed) navigationArchive.retry();
              }}
              onJump={entry => pinnedChatRef.current?.revealTurn(entry.turnId, entry.key) ?? false}
            />
          </Suspense>}
          <SessionStatus state={sessionOpenError ? "resume-failed"
            : otherCodexWriter && !mirroringCodex ? "read-only"
            : dshConnectionError ? "reconnecting" : effectiveState}
            backgroundCount={focusedEngine === "claude" ? rt.backgroundProcesses.length : 0}
            waitingForSubagents={waitingForSubagents}
            awaitingConfirmation={!!rt.pendingQuestion?.model_fallback} />
          {space === "code" && !isCodeOnlyEngine(focusedEngine) && (
            focusedSid && !state.newChat && !archivedBrowse ? (
              <TerminalControl control={rt.control} engine={focusedEngine}
                availability={!activeDeviceOnline
                  ? (connectionSyncing ? "syncing" : "offline")
                  : sessionOpenError ? "failed"
                    : rt.replaying || !rt.syncReady ? "syncing" : "online"}
                resumeError={sessionOpenError}
                legacyExternal={!rt.control && !!rt.external}
                legacyTakeoverPending={rt.takeoverPending}
                legacyMessage={rt.takeoverMessage}
                onTakeover={() => wsRef.current?.sendTakeover(focusedSid)} />
            ) : <TerminalControlPlaceholder reason={archivedBrowse ? "归档会话不提供终端状态"
              : state.newChat ? "会话创建后可查看终端状态" : "选择会话后查看终端状态"} />
          )}
          <button className={`device-trigger${activeDeviceOnline ? " online" : ""}`}
            onClick={() => setDeviceSheetOpen(true)} aria-label="设备中心"
            title={`${activeDevice?.label ?? machineId} · ${activeDeviceOnline ? "在线" : "离线"}`}>
            <Icon name="devices" size={18} />
            <span>{activeDevice?.label ?? machineId}</span><i />
          </button>
          <EngineSelector engine={engine} onChange={toggleEngine} />
          <Suspense fallback={<span className="iconbtn" aria-hidden="true"><Icon name="settings" /></span>}><HeaderMenu
            engine={engine}
            onOpenDevices={() => setDeviceSheetOpen(true)}
            deviceLabel={activeDevice?.label}
            resourceDevice={{ machineId, online: activeDeviceOnline, maintenance: appUpdates.maintenance,
              ws: wsRef, listener: resourceListener }}
            appearance={appearance}
            boldText={boldText} onBoldText={setBoldText}
            onOpenUpdates={() => setAppUpdateOpen(true)} currentVersion={WEB_BUILD.version}
            updateAvailable={!!webUpdate.id || newerVersion(appUpdates.data?.latest?.version, appUpdates.data?.current)
              || newerVersion(serverUpdates.data?.latest?.version, serverUpdates.data?.current)}
            notificationMode={notificationMode}
            notificationBinding={pushBinding.state}
            notificationAvailable={harmonyPush.available || typeof Notification !== "undefined"}
            notificationNative={harmonyPush.available}
            notificationError={harmonyPush.error}
            onNotificationMode={updateNotificationMode}
            onOpenDshTools={engine === "dsh" && focusedSid ? () => {
              if (pinsShowing) hidePinnedTurns();
              setDshPanel({ sid: focusedSid, scope: activeScopeKey, selection: { kind: "subagents" } });
            } : undefined}
            onOpenGeminiAuth={engine === "antigravity" && geminiReady && !gatewayAccount ? () => {
              const request = wsRef.current?.sendAntigravityAuth() ?? null;
              setGeminiLogin({ device: machineId, request, starting: false, methods: [],
                error: request ? null : "暂时无法连接 Gemini 运行设备。" });
            } : undefined}
            onOpenUsageActivity={openUsageActivity}
            onOpenBtw={btwPanelKey && !archivedBrowse ? () => openBtw() : undefined}
            dshSidechatProblem={dshSidechatProblem}
            onOpenPins={pinPanelScope ? openPinnedTurns : undefined}
            turnNavigationStatus={turnNavigationStatus}
            onRetryTurnNavigation={appearance.turnNavigation && navigationArchive.failed
              ? navigationArchive.retry : undefined}
            pinnedTurnCount={turnPins.pins.length}
            onOpenViewer={visibleParentSid ? () => openViewer() : undefined}
            onOpenArtifacts={visibleParentSid && state.wrapperOnline ? () => openSessionArtifacts() : undefined}
            onOpenFiles={visibleParentSid && !archivedBrowse && state.wrapperOnline ? () => openFiles() : undefined}
            onLogout={() => void logout()}
          /></Suspense>
        </header>
        {engine === "antigravity" && geminiLogin?.device === machineId && <Suspense fallback={null}>
          <CenteredSheet open label="Gemini 登录" minimumHeight={160} onClose={() => setGeminiLogin(null)}>
            <div className="sheet-scroll">
              <p className="capabilities-note" role="status">
                {!activeDeviceOnline ? "Gemini 运行设备已断开。"
                  : geminiLogin.request ? (geminiLogin.starting
                    ? "请在运行 Gemini 的设备上完成浏览器验证。" : "正在查询本机登录方式…")
                  : geminiLogin.error ?? (geminiLogin.signedIn ? "Gemini 登录成功。"
                    : geminiLogin.methods.length ? "选择账号类型，登录页将在运行设备上打开。"
                      : "本机 agy 未提供浏览器登录。可在运行设备上执行 agy acp --login。")}
              </p>
              {geminiLogin.methods.map(method => <button key={method} type="button" className="cmd"
                disabled={!!geminiLogin.request || !geminiReady}
                onClick={() => {
                  const request = wsRef.current?.sendAntigravityAuth(method) ?? null;
                  if (request) resetGeminiQuota();
                  setGeminiLogin({ ...geminiLogin, request, starting: true, signedIn: false,
                    error: request ? null : "暂时无法连接 Gemini 运行设备。" });
                }}>
                <span>{method === "oauth-personal" ? "Google 个人账号" : "Gemini Enterprise 账号"}</span>
              </button>)}
            </div>
          </CenteredSheet>
        </Suspense>}
        {appUpdateOpen && <Suspense fallback={null}><AppUpdateSheet updates={appUpdates} serverUpdates={serverUpdates}
          deviceName={activeDevice?.label ?? machineId} webUpdate={webUpdate}
          sessions={ownsDeviceState ? state.sessions : undefined}
          onClose={() => setAppUpdateOpen(false)} /></Suspense>}

        {restoringSurfaceScope === activeScopeKey ? (
          <div className="empty" role="status" aria-live="polite">
            <span className="spinner" aria-hidden="true" />
            <span className="loading-tx">正在恢复会话</span>
          </div>
        ) : state.newChat ? (
          <Suspense fallback={null}><NewChatView cwd={state.newChat.cwd}
            snowEffect={appearance.snowEffect}
            voiceEnabled={voiceConfig?.transcription && state.wrapperOnline && !appUpdates.maintenance}
            draftKey={newDraftKey}
            draftStore={composerDraftsRef.current}
            editPrompt={editPrompt} onEditConsumed={() => setEditPrompt(null)}
            dshPresets={state.dshPresets} dshWorkspaces={state.dshWorkspaces} dshPermissions={state.dshPermissions}
            onPickDshDirectory={cwd => dispatch({ type: "set_new_chat_cwd", cwd, cwdSource: "explicit" })}
            dshError={state.dshError}
            antigravity={antigravityCatalog}
            geminiSetup={geminiSetup}
            antigravityProfileWarning={state.antigravityProfileWarning}
            engineSetupError={engineSetupError}
            antigravityQuota={accountQuota} onAntigravityQuotaOpen={gatewayAccount ? undefined : requestGeminiQuota}
            dshPreset={newChatDshPreset}
            onPickDshPreset={value => setDshPresetSelection({ scope: activeScopeKey, value })}
            controlScopeKey={`${activeScopeKey}\u0000${newChatProfileId ?? "__default__"}`}
            space={space}
            createError={createError}
            autoFocus={newChatAutoFocus}
            engine={engine}
            catalog={newChatCatalog}
            skills={space === "code" && skillCatalogFresh(skillCatalogs[newChatSkillCatalogKey])
              ? skillCatalogs[newChatSkillCatalogKey]?.items : undefined}
            dshCommands={skillCatalogs[newChatSkillCatalogKey]?.dshCommands}
            skillsOnline={state.connState === "connected" && state.wrapperOnline}
            skillsError={!!skillCatalogErrors[newChatSkillCatalogKey]}
            onOpenExtensions={openExtensions}
            onRequestSkills={() => {
              if (!state.newChat || space !== "code" || state.connState !== "connected"
                  || !state.wrapperOnline) return;
              const requested = requestSkillCatalog({
                key: newChatSkillCatalogKey, dshPreset: newChatDshPreset,
                engine, space, cwd: state.newChat.cwd, skillsOnly: true,
                claudeProfileId: newChatClaudeProfileId,
                codexProfileId: newChatCodexProfileId,
                antigravityProfileId: newChatGeminiProfileId,
              }, true);
              if (requested || skillCatalogRequestsRef.current?.hasPendingRead(newChatSkillCatalogKey, true)) {
                clearSkillCatalogError(newChatSkillCatalogKey);
              } else {
                setSkillCatalogErrors(current => ({ ...current, [newChatSkillCatalogKey]: true }));
              }
            }}
            onRequestModels={geminiSetup ? undefined : () => wsRef.current?.sendGetModels(
              engine, (engine === "claude" || engine === "antigravity") && space === "code" ? state.newChat?.cwd : undefined,
              newChatCodexProfileId, newChatClaudeProfileId, undefined, newChatAntigravityModel, newChatGeminiProfileId)}
            model={state.newChat.model}
            effort={state.newChat.effort}
            autoCompact={{
              mode: state.newChat.autoCompactMode,
              thresholdTokens: state.newChat.autoCompactThresholdTokens,
            }}
            defaultModel={newChatDefaults.model}
            defaultEffort={newChatDefaults.effort}
            antigravityProfiles={state.antigravityProfiles}
            antigravityProfileId={newChatGeminiProfileId}
            onPickAntigravityProfile={profileId => {
              setCreateError(null);
              dispatch({ type: "set_new_chat_antigravity_profile", profileId });
            }}
            claudeProfiles={state.claudeProfiles}
            defaultClaudeProfileId={state.defaultClaudeProfileId}
            claudeProfileId={newChatClaudeProfileId}
            codexProfiles={state.codexProfiles}
            defaultCodexProfileId={state.defaultCodexProfileId}
            codexProfileId={newChatCodexProfileId}
            workDashboard={activeWorkDashboard}
            selectedProjectId={activeWorkProjectId}
            onSelectProject={setWorkProjectId}
            onManageWork={() => setWorkManagerOpen(true)}
            onPickCwd={() => setDirPickerOpen(true)}
            onPickModel={pickNewChatModel}
            onPickEffort={pickNewChatEffort}
            onPickAutoCompact={pickNewChatAutoCompact}
            onPickClaudeProfile={pickNewChatClaudeProfile}
            onPickCodexProfile={pickNewChatCodexProfile}
            permissionProfiles={
              newChatPermissionCatalog?.machineId === machineId
                && newChatPermissionCatalog.cwd === state.newChat.cwd
                && newChatPermissionCatalog.codexProfileId
                  === newChatCodexProfileId
                ? newChatPermissionCatalog.profiles
                : null
            }
            onGetPermissionProfiles={(cwd) => {
              wsRef.current?.sendGetPermissionProfiles(
                cwd, newChatCodexProfileId);
            }}
            onSend={sendFirstMessage} /></Suspense>
        ) : (
          <>
            {searchTarget && <Suspense fallback={null}>
              <SearchLocation term={searchTarget.term} turnId={searchTarget.located}
                failed={searchTarget.failed} loading={!!pendingHit} close={() => setSearchJump(null)} />
            </Suspense>}
            {/* Keep the flex slot mounted while React replaces the keyed chat. */}
            <div className="chat-viewport"><Suspense fallback={null}><ChatView key={`${activeScopeKey}\u0000${focusedSid ?? ""}`}
              ref={pinnedChatRef}
              {...chatReadingMemory}
              sid={focusedSid} machineId={machineId} turns={chatTurns}
              completeArchive={!!completeTurns && !navigationArchive.restoring}
              turnNavigator={appearance.turnNavigation && turnNavigationKey ? {
                scopeKey: turnNavigationSource?.viewKey ?? turnNavigationKey,
                loadingArchive: archiveSupported && !navigationArchive.failed && !navigationTurns,
                retained: retainNavigation,
                marks: navigationReady ? archiveMarks : [],
                onJump: mark => {
                  if (turnNavigationKeyRef.current === turnNavigationKey) {
                    pinnedChatRef.current?.revealTurn(mark.id);
                  }
                },
                onPin: pinSource && turnPins.ready ? toggleNavigationPin : undefined,
                isPinned: turnPins.isPinned,
              } : undefined}
              isTurnPinned={turnPins.isPinned}
              onToggleTurnPin={pinSource && turnPins.ready ? turn => {
                void turnPins.toggle(turn).then(ok => {
                  if (!ok) dispatch({ type: "command_error", detail: "无法保存置顶问答，请重试。" });
                });
              } : undefined}
              voiceSpeech={voiceConfig?.speech}
              dshApi={focusedEngine === "dsh" ? dshApi : undefined}
              onDshPlugin={focusedEngine === "dsh" && focusedSid ? name => {
                if (pinsShowing) hidePinnedTurns();
                setDshPanel({ sid: focusedSid, scope: activeScopeKey, selection: { kind: "bundles", query: name } });
              } : undefined}
              sessionLink={(nativeId) => {
                const session = findMessageSession(nativeId);
                return { title: relatedSessionTitle(session, nativeId), available: !!session,
                  account: session?.antigravity_profile_id ?? session?.claude_profile_id ?? session?.codex_profile_id
                    ?? (session?.engine !== "antigravity" && session?.session_id.includes("@")
                      ? session.session_id.split("@")[0] : undefined) };
              }}
              onOpenSession={space === "code" ? (nativeId) => {
                const session = findMessageSession(nativeId);
                if (!session || !confirmArtifactDiscard()) return;
                cancelPendingNotificationTarget();
                const targetEngine = session.engine === "antigravity" || session.engine === "codex"
                  ? session.engine : "claude";
                if (targetEngine !== engine) {
                  // Select the exact linked session, not the other engine's
                  // remembered/latest chat. Use the normal navigation path.
                  prepareSurfaceSwitch(targetEngine, "code", true);
                  engineRef.current = targetEngine;
                  spaceRef.current = "code";
                  setEngine(targetEngine);
                  setSpace("code");
                }
                focusListedSession(session);
              } : undefined}
              loading={awaitingSessionFocus || !!rt.loading || historyView.recovering}
              surface={space}
              engine={focusedEngine} forkingPointId={forkingPointId}
              hasMore={historyView.hasMore}
              historyPagingReady={historyView.pagingReady}
              historyRevision={rt.historyRevision}
              historyViewRevision={historyView.viewRevision}
              historyGeneration={historyView.generation}
              historyViewId={historyView.viewId}
              historyScopeKey={historyView.scopeKey ?? activeScopeKey}
              historyWindowEpoch={historyView.windowEpoch}
              historyCursor={historyView.oldestId}
              browseMode={historyView.browsing}
              hasNewer={historyView.hasNewer}
              onLoadMore={loadOlderHistoryPage}
              onPrefetchOlder={prefetchOlderHistoryPage}
              onLoadNewer={loadNewerHistoryPage}
              onReturnLatest={returnToLatestHistory}
              onLoadDetail={canLoadTurnDetail ? loadHistoryTurnDetail : undefined}
              onQuote={focusedSid && !archivedBrowse && !historyView.recovering
                && (focusedEngine === "dsh" || !isCodeOnlyEngine(focusedEngine)) && !runtimeIsReadOnly(focusedSid)
                ? text => composerDraftsRef.current.setQuote(focusedComposerDraftKey, text)
                : undefined}
              onQuoteBtw={btwPanelKey && !archivedBrowse && !historyView.recovering
                && (!activeBtwSid || !runtimeIsReadOnly(activeBtwSid))
                ? quoteBtw : undefined}
              onEdit={historyView.recovering
                ? undefined : (prompt) => setEditPrompt(prompt)}
              onRewind={focusedEngine === "claude" && space === "code" ? turn => {
                if (turn.checkpointId) rewind.open({ checkpointId: turn.checkpointId,
                  prompt: turn.prompt || "", ts: turn.ts });
              } : undefined}
              pendingReplyId={rt.acceptancePending}
              onGetDiff={historyView.recovering ? undefined : getDiff}
              onOpenTurnDiff={historyView.recovering
                ? undefined : openTurnDiff}
              onOpenArchivedDiff={historyView.recovering ? undefined : openArchivedDiff}
              onLoadFilePage={historyView.recovering ? undefined : loadTurnFilePage}
              onPreviewMarkdown={historyView.recovering
                ? undefined : previewMarkdown}
              onOpenFile={historyView.recovering ? undefined : previewFile}
              onOpenArtifacts={historyView.recovering ? undefined : () => {
                if (focusedSid) {
                  wsRef.current?.sendGetWorkArtifacts(focusedEngine, focusedSid);
                }
                setWorkArtifactsOpen(true);
              }}
              imageAssets={inlineImageAssets}
              onLoadImage={historyView.recovering
                ? undefined : loadFocusedMessageImage}
              onAuthorizeImage={historyView.recovering
                ? undefined : authorizeMessageImage}
              historyImageAssets={historyImageAssets}
              onLoadHistoryImage={historyView.recovering
                ? undefined : loadHistoryImage}
              onTextSelectionGuardChange={updateTextSelectionGuard}
              externalPlanProgress={planProgress ? {
                turnId: planProgress.turnId,
                itemId: planProgress.block.item_id,
              } : null}
              activeTurnId={activeTurnId}
              waitingForSubagents={waitingForSubagents}
              ambiguousActiveTurnIds={ambiguousActiveTurnIds}
              sessionRunning={focusedEngine === "codex" && activeDeviceOnline
                && !archivedBrowse && (rt.state === "running" || mirroringCodex)}
              onOpenAgent={space === "code"
                ? openAgentDetail : undefined}
              onFork={!historyView.recovering && !archivedBrowse
                  && space === "code" && canForkFromTurn
                ? forkFromTurn : undefined} /></Suspense></div>

            <Suspense fallback={((!archivedBrowse
                && ((goalUi?.revealed && !completedGoalRetired)
                  || goalUi?.open)) || planProgress)
              ? <span className="goal-suspense" role="status"
                  aria-label={planProgress ? "正在加载计划进度" : "正在加载 Goal"} />
              : null}>
              {focusedEngine === "dsh" && !archivedBrowse && <DshGoalPanel key={focusedGoalScopeKey}
                goal={rt.dsh?.goal ?? null} open={!!goalUi?.open}
                disabled={!state.wrapperOnline || !rt.dsh?.connected || !rt.dsh.commands.some(c => c.name === "goal")}
                onOpen={() => setGoalUi({ open: true })} onClose={() => setGoalUi({ open: false })}
                onAction={action => dshApi.goal(focusedSid!, action)} />}
              {(focusedEngine === "claude" || focusedEngine === "codex") && <GoalPanel engine={focusedEngine} goal={rt.goal}
                revealed={!archivedBrowse && !!goalUi?.revealed}
                open={!archivedBrowse && !!goalUi?.open}
                key={focusedGoalScopeKey}
                loading={!!goalUi?.loading}
                completedGoalRetired={completedGoalRetired}
                plan={planProgress}
                onDismissPlan={focusedEngine === "claude" && rt.claudePlan && focusedSid
                  ? () => { wsRef.current?.sendDismissClaudePlanTo(focusedSid,
                    rt.claudePlan!.id, rt.claudePlan!.revision); } : undefined}
                onLoadPlanDetail={planProgress?.needsDetail
                    && !planProgress.detailLoading && !historyView.recovering
                  ? () => {
                      if (planProgressSource === "history") {
                        loadHistoryTurnDetail(planProgress.turnId);
                      } else {
                        loadRuntimeTurnDetail(planProgress.turnId);
                      }
                    }
                  : undefined}
                onOpen={() => {
                  rememberFocusedGoalUi();
                  requestFocusedGoal();
                  setGoalUi({ revealed: true, open: true, loading: !rt.goal });
                }}
                onClose={() => setGoalUi({ open: false })}
                onDismiss={() => {
                  if (focusedSid && rt.goalId) {
                    wsRef.current?.sendDismissGoalTo(
                      focusedSid, rt.goalId);
                  }
                  if (focusedGoalScopeKey) {
                    persistGoalUiPreferences(dismissGoalUi(
                      goalUiPreferencesRef.current,
                      focusedGoalScopeKey,
                      rt.goal,
                    ));
                  }
                  setGoalUi({ revealed: false, open: false, loading: false });
                }}
                disabled={!state.wrapperOnline || state.connState !== "connected"}
                onStatus={async status => (await getGoalApi()).save(focusedSid!, null, status, null)}
                onSave={async (objective, status, budget) => {
                  rememberFocusedGoalUi();
                  await (await getGoalApi()).save(focusedSid!, objective,
                    focusedEngine === "claude" ? "active" : status,
                    focusedEngine === "codex" ? budget : null);
                }}
                onClear={async () => {
                  rememberFocusedGoalUi();
                  await (await getGoalApi()).clear(focusedSid!);
                }} />}
            </Suspense>

            {focusedEngine === "dsh" && focusedSid && !archivedBrowse && !rt.pendingQuestion && (
              <Suspense fallback={null}><DshQuestions key={focusedComposerDraftKey} sid={focusedSid} api={dshApi} /></Suspense>
            )}
            {rt.pendingQuestion && !activeBtwQuestionVisible && (
              <Suspense fallback={<div className="scrim show" role="dialog"
                aria-label="正在加载操作确认" aria-busy="true" />}>
              <QuestionSheet
                key={JSON.stringify([focusedComposerDraftKey, rt.pendingQuestion.ask_id])}
                draft={{ key: JSON.stringify([focusedComposerDraftKey, rt.pendingQuestion.ask_id]),
                  store: questionDraftsRef.current }}
                engine={focusedEngine}
                timerTarget={focusedEngine === "dsh" && focusedSid
                  ? { sid: focusedSid, ask: rt.pendingQuestion.ask_id, api: dshApi } : undefined}
                modelFallback={rt.pendingQuestion.model_fallback}
                sessionLabel={focusedSession?.summary
                  ? `${focusedSession.summary} · ${focusedNativeSessionId?.slice(0, 8) ?? ""}`
                  : focusedNativeSessionId?.slice(0, 8)}
                accountLabel={state.claudeProfiles.find(profile => profile.id === focusedClaudeProfileId)?.label}
                errorRevision={`${state.connState}:${state.wrapperOnline}:${state.bannerRevision}`}
                header={rt.pendingQuestion.header}
                question={rt.pendingQuestion.question}
                approvalDiff={rt.pendingQuestion.approval_diff}
                planDocument={rt.pendingQuestion.plan_document}
                options={rt.pendingQuestion.options}
                allowText={rt.pendingQuestion.allow_text}
                secret={rt.pendingQuestion.secret}
                multiSelect={rt.pendingQuestion.multi_select}
                questions={rt.pendingQuestion.questions}
                dismissActions={rt.pendingQuestion.dismiss_actions}
                onDismiss={(action) => !!focusedSid && !!rt.pendingQuestion
                  && (wsRef.current?.sendAnswerQuestion(
                    focusedSid, rt.pendingQuestion.ask_id, undefined, undefined, action) ?? false)}
                onAnswers={(answers) => {
                  const question = rt.pendingQuestion;
                  if (!focusedSid || !question) return false;
                  return wsRef.current?.sendAnswerQuestion(
                    focusedSid, question.ask_id, undefined, answers) ?? false;
                }}
                onAnswer={(answer) => {
                  const question = rt.pendingQuestion;
                  if (!focusedSid || !question) return false;
                  if (!wsRef.current?.sendAnswerQuestion(
                    focusedSid, question.ask_id, answer)) return false;
                  if (question.model_fallback) {
                    if (answer === "编辑提问" && question.model_fallback.original_prompt != null) {
                      setEditPrompt(question.model_fallback.original_prompt);
                    }
                    return true;
                  }
                  dispatch({
                    type: "answer_question",
                    sid: focusedSid,
                    ask_id: question.ask_id,
                  });
                  return true;
                }}
              />
              </Suspense>
            )}

            {/* The navigation archive must not turn old questions into active prompts. */}
            {focusedEngine === "codex" && focusedSid && <Suspense fallback={null}>
              <AsyncQuestionHost key={focusedComposerDraftKey}
                scope={focusedComposerDraftKey} store={asyncQuestions} turns={rt.turns}
                historyTurns={baseHistoryView.turns}
                pendingReplyId={rt.acceptancePending}
                source={{ account: pinAccount, machineId, space, sessionId: focusedSid }}
                enabled={!archivedBrowse && !rt.loading && !historyView.recovering
                  && !rt.pendingQuestion && !activeBtwQuestionVisible}
                onReply={historyView.recovering || !state.wrapperOnline
                  || state.connState !== "connected"
                  || focusedSession?.tag === "archived"
                  || (rt.control ? sessionControlLocksInput(rt.control) : rt.external)
                  || rt.acceptancePending || (rt.state !== "idle" && rt.state !== "running")
                  ? undefined : (prompt) => {
                    const current = stateRef.current;
                    if (!focusedSid || current.focusedSid !== focusedSid
                        || previousMachineRef.current !== machineId) return null;
                    return replyAsyncQuestion(focusedSid, prompt, sendQuery, sendSteer);
                  }}
              />
            </Suspense>}

            <Composer maintenance={appUpdates.maintenance} voiceEnabled={voiceConfig?.transcription}
          snowEffect={appearance.snowEffect}
          dsh={rt.dsh}
          antigravity={rt.antigravity}
          dshSid={focusedSid ?? undefined}
          readDsh={dshApi.read}
          dshCommandResult={rt.dshCommandResult}
          onDshCommand={(value, images, files) => focusedSid ? wsRef.current?.sendDshControl(focusedSid, "command", value, images, files) ?? null : null}
          draftKey={focusedComposerDraftKey}
          draftStore={composerDraftsRef.current}
          onRewind={focusedEngine === "claude" && space === "code" ? () => rewind.open() : undefined}
          backgroundTasks={rt.backgroundProcesses.length > 0
            ? <Suspense fallback={null}>
                <BackgroundTaskControl key={focusedComposerDraftKey}
                  alertScope={JSON.stringify([pinAccount, focusedComposerDraftKey])}
                  alertSource={focusedEngine === "codex" && focusedSid
                    ? { account: pinAccount, machineId, space, sessionId: focusedSid } : undefined}
                  processes={rt.backgroundProcesses}
                  onStopAgent={focusedEngine === "claude" && focusedSid && space === "code"
                    && !(rt.control ? sessionControlLocksInput(rt.control) : rt.external)
                    ? (runId, stopId) => wsRef.current?.stopBackgroundAgent(focusedSid, runId, stopId) ?? false
                    : undefined}
                  onOpenFile={historyView.recovering ? undefined : previewFile}
                  onOpenAgent={space === "code" ? openAgentDetail : undefined}
                  onRequestParameters={focusedEngine === "codex" && space === "code" && focusedSid
                    ? (itemId, receive) => requestBackgroundTaskParameters(focusedSid, itemId, receive)
                    : undefined} />
              </Suspense> : null}
          surface={space}
          state={focusedEngine === "codex" ? codexComposerState(rt) : rt.state}
          sessionOpenError={sessionOpenError}
          onRetryOpen={(sessionOpenError || otherCodexWriter) && focusedSession
            ? () => focusListedSession(focusedSession) : undefined}
          retainedState={focusedEngine === "codex" && rt.awaitingFocusState
            ? retainedCodexComposerState(rt) : undefined}
          waitingForSubagents={waitingForSubagents}
          protectBackgroundSubagents={protectBackgroundSubagents}
          catalog={focusedCatalog}
          onRequestModels={requestFocusedModels}
          connState={state.connState}
          wrapperOnline={activeDeviceOnline}
          connectionPhase={connectionPhase}
          queue={rt.queue}
          pendingSend={rt.pendingSend}
          failedDeferred={recoveredQueries.length ? [...rt.failedDeferred, ...recoveredQueries.map(q => ({
            ...q, deliveryUnknown: true, queueState: "failed" as const,
            queueError: "没有收到送达确认。请先核对会话记录，确认未送达后再重试，以免重复执行。",
          }))] : rt.failedDeferred}
          unconfirmedQueued={unconfirmedQueued}
          unconfirmedReplaceable={unconfirmedReplaceable}
          queueCapacity={queueCapacity}
          replaceQueueCapacity={replaceQueueCapacity}
          model={rt.model}
          effort={rt.effort}
          cachedReadout={cachedComposerReadout}
          autoCompact={rt.autoCompact}
          perm={rt.perm}
          permissionProfile={rt.permissionProfile}
          permissionProfilePending={!!permissionProfileRequests[
            JSON.stringify([machineId, space, focusedEngine, focusedSid])]}
          permissionProfiles={rt.permissionProfiles}
          webSearch={rt.webSearch}
          collaborationMode={rt.collaborationMode}
          serviceTier={rt.serviceTier}
          control={rt.control}
          external={rt.external}
          takeoverPending={rt.takeoverPending}
          takeoverMessage={rt.takeoverMessage}
          engine={focusedEngine}
          archived={focusedSession?.tag === "archived"}
          editPrompt={editPrompt}
          onEditConsumed={() => setEditPrompt(null)}
          onSendQuery={sendComposerQuery}
          onSteerQuery={sendSteer}
          onInterrupt={interrupt}
          onEnqueue={(query) => (
            focusedSid ? sendDeferredQuery(focusedSid, query, "queue") : false
          )}
          onSetPending={(query) => (
            focusedSid ? sendDeferredQuery(focusedSid, query, "replace") : false
          )}
          onRemoveQueued={(query) => {
            if (focusedSid) cancelQueuedQuery(focusedSid, query);
          }}
          onInspectQueued={(query) => {
            if (focusedSid) inspectQueuedQuery(focusedSid, query);
          }}
          onSetModel={setModel}
          onSetEffort={setEffort}
          onSetAutoCompact={setAutoCompact}
          onSetServiceTier={setServiceTier}
          onSetPerm={setPerm}
          onGetPermissionProfiles={getPermissionProfiles}
          onSetPermissionProfile={setPermissionProfile}
          onSetWebSearch={setWebSearch}
          onSetCollaborationMode={setCollaborationMode}
          onClear={() => dispatch({
            type: "enter_new_chat",
            cwd: space === "work" ? "~" : (currentCwd || "~"),
            cwdSource: space === "work" || !currentCwd ? "default" : "inherited",
            claudeProfileId: focusedClaudeProfileId ?? newChatClaudeProfileId,
            codexProfileId: focusedCodexProfileId ?? newChatCodexProfileId,
            antigravityProfileId: gatewayAccount,
          })}
          onContext={requestContext}
          onOpenBtw={btwPanelKey && !archivedBrowse ? input => openBtw(false, engine === "dsh", input) : undefined}
          dshSidechatProblem={dshSidechatProblem}
          onDiff={() => getDiff("")}
          onPreview={previewMarkdown}
          onOpenFiles={openFiles}
          codexContext={rt.codexContext}
          onSetCodexContext={focusedSid && space === "code" && focusedEngine === "codex"
            ? (maxTokens) => wsRef.current?.sendCodexContext(focusedSid, maxTokens) ?? false : undefined}
          onGoal={runGoal}
          onStatus={openStatus}
          onRefreshUsage={focusedEngine === "antigravity" ? (gatewayAccount ? undefined : requestGeminiQuota) : refreshStatus}
          antigravityQuota={accountQuota}
          onReview={(target, value) => {
            if (focusedSid) wsRef.current?.sendStartReview(focusedSid, target, value);
          }}
          onCompact={() => !!focusedSid
            && !!wsRef.current?.sendCompactSession(focusedSid, focusedEngine)}
          onOpenExtensions={openExtensions}
          skills={skillCatalogs[focusedSkillCatalogKey]?.items}
          onRequestSkills={() => {
            requestSkillCatalog({
              key: focusedSkillCatalogKey,
              engine: focusedEngine,
              space,
              cwd: capabilityCwd,
              skillsOnly: true,
              claudeProfileId: focusedClaudeProfileId,
              codexProfileId: focusedCodexProfileId,
              sid: focusedSid,
            });
          }}
          workArtifactCount={space === "work" ? currentWorkArtifacts.length : 0}
          onOpenArtifacts={() => {
            if (focusedSid) {
              wsRef.current?.sendGetWorkArtifacts(focusedEngine, focusedSid);
            }
            setWorkArtifactsOpen(true);
          }}
          contextReport={rt.contextReport}
          contextExactReport={rt.contextExactReport}
          statusReport={rt.statusReport}
          rateLimits={rt.rateLimits}
          statusError={rt.statusError}
          statusLoading={rt.statusRequestId !== null}
        />
          </>
        )}
        {/* context usage now lives in the composer's ring popover (see Composer) */}
      </section>
      {/* Share the layout's selection: retained hidden chats reserve no space. */}
      <ArtifactReadingMemory.Provider value={artifactReadingMemory.entries}>
      <RetainedPanelData.Provider value={state}>
      <RightPanelPresentation.Provider value={{ expanded: panelExpanded, covered: btwExpanded, layer: 0, chat: false,
        onOpenChat: toggleCenteredBtw, onExpand: togglePanelExpanded, onDock: dockPanel, onDismiss: togglePanelExpanded }}>
      {Object.keys(viewerSelections).length > 0 && <Suspense fallback={null}>
        <RetainedViewerPanels machineId={machineId}
          activeScope={visibleRightPanel === "viewer" && visibleParentSid ? { machineId, sid: visibleParentSid, space, engine } : null}
          selections={viewerSelections} requested={viewerUrl} devices={remoteDevices} onSelect={selectViewer}
          onClose={key => {
            setViewerSelections(current => { const next = { ...current }; delete next[key]; return next; });
            setViewerUrl(current => current?.key === key ? null : current);
          }} />
      </Suspense>}
      {visibleRightPanel === "dsh" && dshPanel && <Suspense fallback={null}>
        <DshPanel key={`${dshPanel.sid}:${dshPanel.selection.target ?? ""}:${dshPanel.selection.query ?? ""}:${dshPanel.selection.match ?? ""}`}
          models={focusedCatalog.dsh}
          onOpenAgent={(run, title) => { setDshPanel(null); openAgentDetail(run, title); }}
          onCompose={(prompt, preset) => {
            if (preset) {
              if (!confirmArtifactDiscard()) return;
              clearForkFocusLease(false); cancelPendingNotificationTarget();
              pendingCreateRef.current = null; setCreateError(null); setStatusOpenSid(null);
              setNewChatAutoFocus(true); setRestoringSurfaceScope(null);
              wsRef.current?.setFocusedSid(null);
              setDshPresetSelection({ scope: activeScopeKey, value: preset });
              dispatch({ type: "enter_new_chat", cwd: currentCwd, cwdSource: "explicit" });
            }
            setEditPrompt(prompt); setDshPanel(null);
          }}
          sid={dshPanel.sid} selection={dshPanel.selection} api={dshApi}
          onBackToSearch={dshPanel.search && (() => {
            setDshPanel(null);
            window.dispatchEvent(new Event("cc-return-search"));
          })}
          state={state.runtimes[dshPanel.sid]?.dsh} onClose={() => setDshPanel(null)}
          onOpenFile={(path, sid, line) => {
            if (previewFileForSid(sid ?? dshPanel.sid, path, line)) setDshPanel(null);
          }} onOpenSession={sid => {
            const selected = state.sessions.find(session => session.session_id === sid);
            if (selected && sidebarSelect.current?.(selected, dshPanel.search && { term: dshPanel.search.term })) {
              setDshPanel(null);
            }
          }} />
      </Suspense>}
      {pinsShowing && <Suspense fallback={null}>
        <PinnedTurnsPanel key={pinPanelScope} pins={turnPins.pins} loading={turnPins.loading}
          currentSource={pinSource} devices={remoteDevices}
          onClose={() => hidePinnedTurns()}
          onRemove={id => void turnPins.remove(id).then(ok => {
            setPinNotice(ok ? "" : "无法取消置顶，请重试。");
            if (ok && pinJump?.pin.id === id) cancelPendingNotificationTarget();
          })}
          onJump={startPinJump} jumpBlockReason={pinJumpBlockReason}
          jumping={pinJump?.pin.id ?? null} message={pinNotice || turnPins.error} />
      </Suspense>}
      <RetainedPanel key={`files:${machineId}`} scope={visibleParentSid
        ? JSON.stringify([space, engine, visibleParentSid]) : null}
        retain={scope => {
          const [savedSpace, savedEngine, sid] = JSON.parse(scope);
          const saved = panelViewsBySurfaceRef.current.get(sessionScopeKey(machineId, savedEngine, savedSpace));
          return !!state.retainedArtifacts?.[sid]
            || fileBrowser?.sid === sid || sessionArtifacts?.parentSid === sid
            || saved?.fileBrowser?.sid === sid || saved?.sessionArtifacts?.parentSid === sid;
        }}>
      {(() => {
        if (visibleRightPanel === "artifacts" && sessionArtifacts) {
          const owner = sessionArtifacts;
          const selected = owner.selected;
          const artifact = state.artifact?.sid === owner.sid ? state.artifact : null;
          const source = artifact?.fileSource;
          const maySelectDevice = (id: string) => id === owner.machineId || canPreviewOnDevice(id);
          const catalogDevice = owner.space === "code"
            ? makePreviewDeviceSelection(owner.previewDeviceId, id => {
                if (!maySelectDevice(id)) return false;
                setSessionArtifacts(current => current?.id === owner.id
                  ? { ...current, previewDeviceId: id } : current);
                return true;
              }, { labelSessionDevice: true }) : undefined;
          const fileDevice = catalogDevice && selected && artifact && source && isDevicePreviewArtifact(selected)
            ? makePreviewDeviceSelection(source.device?.id ?? owner.machineId, (id, suppliedPath) =>
                maySelectDevice(id) && selectSessionArtifact(selected, id, {
                  file: source.sessionPath, line: artifact.line, devicePath: suppliedPath,
                }), {
                  labelSessionDevice: true,
                  path: source.device?.path ?? source.sessionPath, pathToEdit: source.device?.path,
                }) : undefined;
          const close = () => {
            if (!confirmArtifactDiscard()) return;
            setSessionArtifacts(null);
            dispatch({ type: "clear_artifact" });
          };
          return <Suspense fallback={<div className="artifact-panel" role="status">加载 Artifacts…</div>}>
            <SessionArtifactsPanel key={owner.id} sid={owner.sid} engine={owner.engine} space={owner.space}
              ws={wsRef.current} revision={`${state.connState}:${state.runtimes[owner.sid]?.state}:${state.runtimes[owner.sid]?.turns.length}`}
              onListen={listenArtifacts} selected={selected} onSelect={selectSessionArtifact}
              previewDevice={catalogDevice}
              onClose={close} onBack={() => {
                if (!confirmArtifactDiscard()) return;
                setSessionArtifacts({ ...owner, selected: null });
                dispatch({ type: "clear_artifact" });
              }} preview={{ artifact, theme, machineId, previewDevice: fileDevice,
                onRefresh: (path, line) => {
                  if (selected) selectSessionArtifact(selected, source?.device?.id ?? owner.machineId, {
                    file: source?.sessionPath ?? path, devicePath: source?.device?.path, line,
                  });
                },
                onOpenFile: (path, line) => {
                  if (selected) selectSessionArtifact(selected, source?.device?.id ?? owner.machineId, {
                    file: path, line,
                  });
                },
                onLoadPreviewAsset: loadPreviewAsset, onAuthorizePreview: authorizePreview,
                onEvictPreviewAssets: evictPreviewAssets,
                onSaveMarkdown: saveMarkdown, onDirtyChange: setArtifactDirty, onClose: close }} />
          </Suspense>;
        }
        if (visibleRightPanel === "files" && fileBrowser) {
          const closeFiles = () => {
            if (!confirmArtifactDiscard()) return;
            setFileBrowser(null);
            dispatch({ type: "clear_artifact" });
          };
          return <Suspense fallback={<div className="artifact-panel" role="status">加载目录…</div>}>
            <SessionFilesPanel key={fileBrowser.id} showingPreview={fileBrowser.preview && !!state.artifact}
              browser={{ sid: fileBrowser.sid, initialPath: fileBrowser.path, ws: wsRef.current,
                hidden: fileBrowser.preview && !!state.artifact, onListen: listenFiles, onClose: closeFiles,
                onOpenFile: (path) => {
                  if (previewFileForSid(fileBrowser.sid, path, undefined, true))
                    setFileBrowser({ ...fileBrowser, preview: true });
                } }}
              onBack={() => {
                if (!confirmArtifactDiscard()) return;
                dispatch({ type: "clear_artifact" });
                setFileBrowser({ ...fileBrowser, preview: false });
              }}
              preview={{ artifact: state.artifact, theme, machineId, previewDevice,
                onRefresh: refreshArtifactFile, onOpenFile: previewArtifactFile,
                onLoadPreviewAsset: loadPreviewAsset, onAuthorizePreview: authorizePreview,
                onEvictPreviewAssets: evictPreviewAssets,
                onSaveMarkdown: saveMarkdown, onDirtyChange: setArtifactDirty, onClose: closeFiles }} />
          </Suspense>;
        }
        if (visibleRightPanel === "agent" && agentPanel) {
          return <Suspense fallback={null}>
            <AgentDetailController dshApi={agentPanel.engine === "dsh" ? dshApi : undefined}
              key={`${agentPanel.sid}:${agentPanel.revision}:${agentPanel.runId}`}
              selection={{ ...agentPanel, revision: rt.historyRevision || agentPanel.revision }} ws={wsRef.current}
              onListen={setAgentDetailListener}
              onClose={() => setAgentPanel(null)}
              onOpenFile={previewAgentFile} />
          </Suspense>;
        }
        if (visibleRightPanel === "diff" && state.artifact)
          return <Suspense fallback={
            <div className="artifact-panel empty" role="status">
              <div className="spinner" aria-hidden="true" />
              <p className="loading-tx">加载预览…</p>
            </div>
          }>
            <ArtifactPanel key={`${state.artifact.sid}:${state.artifact.file}:${state.artifact.requestId}`}
              artifact={state.artifact} machineId={machineId} active="diff"
              hasBtw={!!activeBtwGroup && !!btwPanelKey} dshSidechat={!!dshSides}
              theme={theme}
              onTab={switchRight} onRefresh={refreshArtifactFile} previewDevice={previewDevice}
              onOpenFile={previewArtifactFile} onLoadPreviewAsset={loadPreviewAsset}
              onEvictPreviewAssets={evictPreviewAssets}
              onAuthorizePreview={authorizePreview}
              onSaveMarkdown={saveMarkdown} onDirtyChange={setArtifactDirty}
              onClose={() => { dockPanel(); dispatch({ type: "clear_artifact" }); }} />
          </Suspense>;
        return null;
      })()}
      </RetainedPanel>
      </RightPanelPresentation.Provider>
      <RightPanelPresentation.Provider value={{ expanded: btwExpanded, covered: false, layer: 1, chat: true,
        onOpenChat: toggleCenteredBtw, onExpand: showCenteredBtw, onDock: dockBtw, onDismiss: dismissCenteredBtw }}>
        <RetainedPanel key={`btw:${machineId}`} scope={visibleParentSid
          ? JSON.stringify([space, engine, visibleParentSid]) : null}
          retain={scope => {
            const [savedSpace, savedEngine, sid] = JSON.parse(scope);
            return btwPanelScopes.includes(btwPanelScopeKey(machineId, savedSpace, savedEngine, sid))
              && !!state.btwByParentSid[sid];
          }}>
        {btwRendered ? (<Suspense fallback={null}>
            <WithoutAgentSettings>
            <BtwPanel sid={activeBtwSid ?? undefined} rt={btwRuntime}
            navigation={appearance.turnNavigation ? btwReadingMemory : undefined}
            parentSid={visibleParentSid} directory={state}
            voiceEnabled={voiceConfig?.transcription && state.wrapperOnline && !appUpdates.maintenance}
            engine={activeBtw?.engine ?? focusedEngine} opening={btwOpening}
            openingError={typeof btwOpenState === "string" ? btwOpenState : undefined}
            onDismissOpeningError={() => visibleParentSid && setBtwOpeningFor(visibleParentSid, false)}
            questionErrorRevision={`${state.connState}:${state.wrapperOnline}:${state.bannerRevision}`}
            focusRequested={btwFocusScope === btwScope}
            onFocusConsumed={consumeBtwFocus}
            chats={(activeBtwGroup?.chats ?? []).map((chat, index) => {
              const runtime = state.runtimes[chat.sid];
              const prompt = (runtime?.btwReplayView?.turns ?? runtime?.turns)?.find(
                (turn) => turn.prompt.trim().length > 0)?.prompt.trim();
              return {
                ...chat,
                title: prompt ? prompt.slice(0, 36) : `侧聊 ${index + 1}`,
                state: runtime?.state ?? "idle",
                needsAnswer: !!runtime?.pendingQuestion,
              };
            })}
            active="btw" hasArtifact={!!state.artifact && !btwExpanded}
            chatViewRef={btwChatViewRef}
            artifactKind={state.artifact?.kind}
            onTab={switchRight}
            onOpenArtifacts={activeBtwSid ? () => openSessionArtifacts(activeBtwSid) : undefined}
            onNew={() => createBtw()}
            dshApi={dshSides ? dshApi : undefined}
            saved={dshSides?.saved}
            onRestore={dshSides ? sid => createBtw(sid) : undefined}
            onQuoteMain={dshSides && visibleParentSid && !runtimeIsReadOnly(visibleParentSid)
              ? text => {
                if (stateRef.current.focusedSid !== visibleParentSid || stateRef.current.newChat
                    || previousMachineRef.current !== machineId) return;
                composerDraftsRef.current.setQuote(focusedComposerDraftKey, text);
                if (btwExpanded) dismissCenteredBtw();
                if (btwPanelKey) setBtwPanelScopes(
                  current => setBtwPanelScope(current, btwPanelKey, false));
              } : undefined}
            onSelect={selectBtw}
            onCloseChat={closeBtw}
            catalog={focusedCatalog}
            onRequestModels={requestFocusedModels}
            taskAlertScope={JSON.stringify([pinAccount, activeBtwDraftKey])}
            draftKey={activeBtwDraftKey} draftStore={btwDraftsRef.current}
            questionDrafts={questionDraftsRef.current}
            asyncQuestions={asyncQuestions}
            asyncQuestionSource={activeBtwSid
              ? { account: pinAccount, machineId, space, sessionId: activeBtwSid } : undefined}
            unconfirmedQueued={unconfirmedQueued}
            unconfirmedReplaceable={btwUnconfirmedReplaceable}
            queueCapacity={queueCapacity}
            replaceQueueCapacity={btwReplaceQueueCapacity}
            onSend={sendBtw}
            onSteer={steerBtw}
            onReplyAsyncQuestion={state.connState !== "connected" || !state.wrapperOnline
              ? undefined : (prompt) => {
                if (!activeBtwSid || stateRef.current.newChat
                    || stateRef.current.focusedSid !== visibleParentSid
                    || previousMachineRef.current !== machineId) return null;
                return replyAsyncQuestion(activeBtwSid, prompt, sendBtw, steerBtw);
              }}
            onInterrupt={() => {
              if (activeBtwSid) interruptBtw(activeBtwSid);
            }}
            onEnqueue={(query) => {
              return activeBtwSid
                ? sendDeferredQuery(activeBtwSid, query, "queue") : false;
            }}
            onSetPending={(query) => {
              return activeBtwSid
                ? sendDeferredQuery(activeBtwSid, query, "replace") : false;
            }}
            onRemoveQueued={(query) => {
              if (activeBtwSid) cancelQueuedQuery(activeBtwSid, query);
            }}
            onInspectQueued={(query) => {
              if (activeBtwSid) inspectQueuedQuery(activeBtwSid, query);
            }}
            onSetModel={(model) => {
              if (activeBtwSid) setBtwModel(activeBtwSid, model);
            }}
            onSetEffort={(effort) => {
              if (activeBtwSid) setBtwEffort(activeBtwSid, effort);
            }}
            onSetServiceTier={(tier) => {
              if (!activeBtwSid || activeBtw?.engine !== "codex"
                  || runtimeIsReadOnly(activeBtwSid)) return false;
              return wsRef.current?.sendSetServiceTier(tier, activeBtwSid) ?? false;
            }}
            onSetAutoCompact={(selection) => activeBtwSid
              ? setBtwAutoCompact(activeBtwSid, selection) : false}
            onContext={() => {
              if (activeBtwSid) sendContextRequestTo(activeBtwSid, true);
            }}
            onOpenFile={previewBtwFile} onCollapse={collapseBtw}
            onRequestTaskParameters={activeBtwSid && activeBtw?.engine === "codex"
              ? (itemId, receive) => requestBackgroundTaskParameters(activeBtwSid, itemId, receive)
              : undefined}
            imageAssets={btwInlineImageAssets}
            onLoadImage={loadBtwMessageImage}
            onAuthorizeImage={authorizeMessageImage}
            onAnswerQuestion={(askId, answer, answers) => {
              if (!activeBtwSid) return false;
              if (!wsRef.current?.sendAnswerQuestion(
                activeBtwSid, askId, answer, answers)) return false;
              if (answers || state.runtimes[activeBtwSid]?.pendingQuestion?.model_fallback) return true;
              dispatch({
                type: "answer_question",
                sid: activeBtwSid,
                ask_id: askId,
              });
              return true;
            }}
            onDismissNotice={(noticeId) => {
              if (activeBtwSid) dispatch({ type: "dismiss_notice", sid: activeBtwSid, noticeId });
            }} />
            </WithoutAgentSettings>
          </Suspense>) : null}
        </RetainedPanel>
      </RightPanelPresentation.Provider>
      </RetainedPanelData.Provider>
      </ArtifactReadingMemory.Provider>
      {queuedQueryEditor && <Suspense fallback={null}><QueuedQueryDialog
        key={queuedQueryEditor
          ? `${queuedQueryEditor.sid}:${queuedQueryEditor.msgId}`
          : "closed"}
        editor={queuedQueryEditor}
        retryBlocked={queuedQueryEditor.deliveryUnknown && (!canRetrySavedQuery
          || !recoveredQueries.some(q => q.msg_id === queuedQueryEditor.msgId && q.checked))}
        waitReason={queuedEditorItem?.queueWaitReason}
        onClose={() => {
          if (!queuedQueryEditor?.saving) setQueuedQueryEditor(null);
        }}
        onSave={updateQueuedQuery}
        onRetry={retryQueuedQuery} /></Suspense>}
      {shouldOpenCodexStatus(statusOpenSid, focusedSid, focusedEngine)
        && <Suspense fallback={null}>
          <StatusSheet open report={rt.statusReport}
            notices={rt.notices}
            error={rt.statusError}
            resetCreditLoading={rt.statusRequestId !== null}
            resetCreditResult={rt.resetCreditResult}
            resetCreditDisabled={
              rt.state !== "idle"
              || rt.statusRequestId !== null
              || !!rt.statusError
              || state.connState !== "connected"
              || !state.wrapperOnline
            }
            onClose={() => setStatusOpenSid(null)}
            onRefresh={openStatus}
            onConsumeResetCredit={consumeResetCredit}
            onDismissNotice={(noticeId) => {
              if (focusedSid) dispatch({
                type: "dismiss_notice", sid: focusedSid, noticeId,
              });
            }} />
        </Suspense>}
      {usageActivityOpen && engine === "codex" && <Suspense fallback={null}>
        <UsageActivitySheet
          open
          report={rt.statusReport}
          error={rt.statusError}
          loading={rt.statusRequestId !== null}
          hasSession={!!focusedSid && focusedEngine === "codex" && !state.newChat}
          onClose={() => setUsageActivityOpen(false)}
        />
      </Suspense>}
      {forkWorktreeSession !== null && <Suspense fallback={null}>
        <ForkWorktreeSheet open session={forkWorktreeSession}
          creating={forkWorktreeCreating} error={forkWorktreeError}
          onConfirm={submitForkWorktree} onClose={closeForkWorktree} />
      </Suspense>}
      {space === "work" && <Suspense fallback={null}><WorkDashboardSheet
        key={sessionScopeKey(machineId, engine, "work")}
        open={workManagerOpen && space === "work"}
        scopeKey={sessionScopeKey(machineId, engine, "work")}
        dashboard={activeWorkDashboard}
        claudeProfiles={state.claudeProfiles}
        defaultClaudeProfileId={state.defaultClaudeProfileId}
        claudeProfileId={state.newChat
          ? newChatClaudeProfileId : focusedClaudeProfileId}
        codexProfiles={state.codexProfiles}
        defaultCodexProfileId={state.defaultCodexProfileId}
        codexProfileId={state.newChat
          ? newChatCodexProfileId : focusedCodexProfileId}
        selectedProjectId={activeWorkProjectId}
        onSelectProject={setWorkProjectId}
        onClose={() => setWorkManagerOpen(false)}
        onCreateProject={(name, description) => !!wsRef.current?.sendCreateWorkProject(engine, name, description)}
        onDeleteProject={(projectId) => !!wsRef.current?.sendDeleteWorkProject(engine, projectId)}
        onAddSource={(projectId, kind, title, uri, file) => !!wsRef.current?.sendAddWorkSource(engine, projectId, kind, title, uri, file)}
        onDeleteSource={(sourceId) => !!wsRef.current?.sendDeleteWorkSource(engine, sourceId)}
        onCreateSchedule={(title, prompt, nextRunAt, repeatSeconds, projectId,
          profileId) => !!wsRef.current?.sendCreateWorkSchedule(
          engine, title, prompt, nextRunAt, repeatSeconds, projectId,
          engine === "codex" ? profileId : undefined,
          engine === "claude" ? profileId : undefined)}
        onDeleteSchedule={(scheduleId) => !!wsRef.current?.sendDeleteWorkSchedule(engine, scheduleId)}
        onCreatePlugin={(name, instructions, projectId) => !!wsRef.current?.sendCreateWorkPlugin(engine, name, instructions, projectId)}
        onDeletePlugin={(pluginId) => !!wsRef.current?.sendDeleteWorkPlugin(engine, pluginId)} /></Suspense>}
      {workArtifactsOpen && space === "work" && !state.newChat
        && currentWorkArtifacts.length > 0 && <Suspense fallback={null}>
          <WorkArtifactsSheet open artifacts={currentWorkArtifacts}
            onOpen={(path) => {
              setWorkArtifactsOpen(false);
              previewFile(path);
            }}
            onClose={() => setWorkArtifactsOpen(false)} />
        </Suspense>}
      <Suspense fallback={null}>
      <CapabilitiesSheet key={capabilitiesScope?.key ?? "unavailable"}
        open={capabilitiesOpen && capabilitiesScope !== null}
        engine={capabilitiesScope?.engine ?? engine}
        activeKind={capabilitiesKind}
        readOnly={space === "work" || capabilitiesScope?.engine === "antigravity"}
        report={capabilitiesScope ? capabilitiesByScope[capabilitiesScope.key] ?? null : null}
        loading={capabilitiesLoading}
        onKindChange={setCapabilitiesKind}
        onRefresh={refreshCapabilities}
        onManagePlugin={(item, action) => {
          if (!capabilitiesScope || space === "work") return;
          const verb = action === "install" ? "安装" : "卸载";
          if (!window.confirm(`${verb}插件「${item.name}」将修改本机 ${capabilitiesScope.engine === "codex" ? "Codex" : "Claude"} 配置，确定继续吗？`)) return;
          setCapabilitiesLoading(true);
          const requestId = wsRef.current?.sendManageEnginePlugin(
            capabilitiesScope.engine, space, action, item.id,
            capabilitiesScope.cwd, capabilitiesScope.codexProfileId, capabilitiesScope.claudeProfileId);
          trackCapabilityMutation(requestId, capabilitiesScope);
        }}
        onManageSkill={(item: EngineCapabilityItem, action) => {
          if (!capabilitiesScope || space === "work") return;
          const labels = { enable: "启用", disable: "停用", remove: "删除" } as const;
          if (!window.confirm(`${labels[action]} Skill「${item.name}」？${action === "remove" ? "删除会移动到本机可恢复回收目录。" : ""}`)) return;
          setCapabilitiesLoading(true);
          const requestId = wsRef.current?.sendManageEngineSkill(
            capabilitiesScope.engine, space, action, { skillId: item.id },
            capabilitiesScope.cwd, capabilitiesScope.codexProfileId, capabilitiesScope.claudeProfileId);
          trackCapabilityMutation(requestId, capabilitiesScope);
        }}
        onCreateSkill={(draft: SkillDraft) => {
          if (!capabilitiesScope || space === "work") return;
          setCapabilitiesLoading(true);
          const requestId = wsRef.current?.sendManageEngineSkill(
            capabilitiesScope.engine, space, "create", draft,
            capabilitiesScope.cwd, capabilitiesScope.codexProfileId, capabilitiesScope.claudeProfileId);
          trackCapabilityMutation(requestId, capabilitiesScope);
        }}
        onRemoveHook={(item: EngineCapabilityItem) => {
          if (!capabilitiesScope || space === "work") return;
          if (!window.confirm(`删除 Hook「${item.name}」？配置文件中的其他内容会原样保留。`)) return;
          setCapabilitiesLoading(true);
          const requestId = wsRef.current?.sendManageEngineHook(
            capabilitiesScope.engine, space, "remove", { hookId: item.id },
            capabilitiesScope.cwd, capabilitiesScope.codexProfileId, capabilitiesScope.claudeProfileId);
          trackCapabilityMutation(requestId, capabilitiesScope);
        }}
        onCreateHook={(draft: HookDraft) => {
          if (!capabilitiesScope || space === "work") return;
          setCapabilitiesLoading(true);
          const requestId = wsRef.current?.sendManageEngineHook(
            capabilitiesScope.engine, space, "create", draft,
            capabilitiesScope.cwd, capabilitiesScope.codexProfileId, capabilitiesScope.claudeProfileId);
          trackCapabilityMutation(requestId, capabilitiesScope);
        }}
        onClose={() => setCapabilitiesOpen(false)} />
      </Suspense>
      {deviceSheetOpen !== undefined && <Suspense fallback={null}><DeviceSheet open={deviceSheetOpen}
        currentId={machineId}
        devices={remoteDevices}
        surfaceFor={id => id === machineId ? { engine, space } : deviceSurfaceFor(id)}
        pairing={devicePairing}
        onDevices={(nextDevices, nextPairing) => {
          setRemoteDevices(nextDevices);
          setDevicePairing(nextPairing);
        }}
        onSelect={(nextMachineId) => {
          if (nextMachineId !== machineId && !confirmArtifactDiscard()) return;
          cancelPendingNotificationTarget();
          if (nextMachineId !== machineId) openRememberedDevice(nextMachineId);
          setDeviceSheetOpen(false);
        }}
        onClose={() => setDeviceSheetOpen(false)} /></Suspense>}
    </SidebarShell>
    </ProcessAppearance>
    </RemoteViewerContext.Provider>
    </AgentSettingsProvider>
    </ViewerPagesProvider>
  );
}
