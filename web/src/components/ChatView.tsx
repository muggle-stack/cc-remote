import type { Engine } from "../protocol";
import { SelectionActions } from "./SelectionActions";
import { ChatMediaAttachment } from "./ChatMediaAttachment";
import {
  Fragment,
  lazy,
  Suspense,
  useCallback,
  useContext,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
  type Ref,
  type PointerEvent,
  type TouchEvent,
  type UIEvent,
  type WheelEvent,
} from "react";
import {
  defaultRangeExtractor,
  elementScroll,
  measureElement,
  observeElementOffset,
  observeElementRect,
  type VirtualizerOptions,
  useVirtualizer,
} from "@tanstack/react-virtual";
import type {
  ProcessBlock, TextBlock, Turn,
} from "../domain/conversation";
import { ENGINE_LABELS, type Space } from "../protocol";
import type { SessionMessageNavigation } from "../session-messages";
import type { LoadTurnFilePage } from "../turn-file-pages";
import { MessageBlock } from "./MessageBlock";
import { canonicalTurnId } from "../history-browse";
import { matchesNavigationTurn } from "../turn-navigation";
import {
  TOUCH_RAIL, TurnNavigator, type TurnNavigatorHandle, type TurnNavigatorProps,
} from "./TurnNavigator";
import { assistantContinuations, ContinuationRenderKeys, continuationTerminalOwner, type AssistantContinuation } from "../assistant-continuations";
import { asyncQuestionRows, questionsByResponse } from "../claude-question-history";
import { claudeProcessPages } from "../claude-process-pages";
import { compactGeminiNarrative, geminiNarrative, type GeminiProcessGroup } from "../gemini-narrative";
import { isReturnReceipt, returnRunId, returnedAgents } from "../agent-returns";
import { TimedMessageTag } from "./TimedMessageTag";
import { Icon, ClaudeMark, EngineIcon, EngineWorking, EngineDone } from "../icons";
import { useVoicePlayback } from "../use-voice-playback";
import { isIOS } from "../use-mobile-viewport";
import { PanelVisible } from "../right-panel-presentation";
import { WorkingWord } from "./WorkingWord";
import { canForkTurn } from "../session-worktree";
import { sidebarDragIntent } from "../responsive-layout";
import {
  GeneratedImagePreview,
  ProcessTimeline,
} from "./ProcessTimeline";
import {
  finalTextBlocks,
  generatedImageIdentity,
  generatedOutputImages,
  hasActiveProcess,
  presentableProcessBlocks,
} from "../process-blocks";
import { TurnChangesPanel } from "./TurnChangesPanel";
import type { InlineImageAsset } from "../inline-image-assets";
import type { PreviewAuthorizationState } from "../reducer";
import {
  historyImageAssetKey,
  type HistoryImageAsset,
  type HistoryImageVariant,
} from "../history-image-assets";
import { ChatImageLightbox } from "./ChatImageLightbox";
import { chatImageGallery, type ChatImageSelection, type ChatImageSource } from "../chat-image-gallery";
import TurnProblem from "./TurnProblem";
import { queryImageDimensions } from "../img";
import {
  updateTurnKeySnapshot,
  type TurnKeySnapshot,
} from "../virtual-turn-keys";
import { TurnImagePreviewCache } from "../turn-image-previews";
import type { TextSelectionGuard } from "../history-selection-guard";
import { HistoryUserImage } from "./HistoryUserImage";
import { UserImageButton } from "./UserImageButton";
import {
  HistoryAnchorController,
  HistoryPageActivityController,
  historyPageStatus,
  isAtHistoryEdge,
  isAtLatestEdge,
  measureBottom,
  OlderHistoryLoadGate,
  USER_SCROLL_INTENT_IDLE_MS,
  WHEEL_GESTURE_IDLE_MS,
  pendingArchiveScroll,
  reconcileScrollWrite,
  shouldPrefetchOlderHistory,
  shouldAutoLoadNewerHistory,
  ScrollFollowController,
  type ArchiveScrollOrigin,
  type HistoryAnchorPoint,
  type HistoryPageActivity,
  type HistoryPageDirection,
  type PendingScrollWrite,
  type ScrollFollowSnapshot,
  type ScrollMetrics,
} from "../scroll-follow";
import {
  ScrollCoordinator,
  type ScrollCommand,
} from "../scroll-coordinator";
import {
  HISTORY_DETAIL_REQUEST_TIMEOUT_MS,
  HISTORY_REQUEST_TIMEOUT_MS,
} from "../history-requests";
import { mergeDetailWithLiveTail } from "../history-merge";
import { presentAsyncQuestionReplies } from "../async-question-presentation";
import { bookmarkedReadingNode, captureReadingBookmark, captureReadingPosition, readingPositionDelta, type ReadingPosition } from "../reading-position";
import type { ChatReadingState } from "../chat-reading-memory";
import { supportsProcessStyle, supportsQuestionHistory } from "../appearance";
import { useProcessAppearance } from "../process-appearance";
import type { DshApiClient } from "../dsh-api";
import { DshRecommendation } from "./DshRecommendations";
import { recommendationTurn, useDshRecommendations } from "../dsh-recommendations";

const SessionMessageLinks = lazy(() => import("./SessionMessageLinks"));
const DshProducedFiles = lazy(() => import("./DshProducedFiles"));
const PagePreviewLinks = lazy(() => import("./PagePreviewLinks").then((module) => ({ default: module.PagePreviewLinks })));

const HISTORY_VIRTUAL_ESTIMATE_PX = 280;
const HISTORY_VIRTUAL_OVERSCAN = 6;
const HISTORY_TURN_GAP_PX = 22;
const HISTORY_LOAD_HEADER_PX = 52;
const HISTORY_REVEAL_MAX_PX = 360;
const HISTORY_REVEAL_STEP_PX = 32;
const HISTORY_REVEAL_ACCELERATION_PX = 7;
const THREAD_CONTENT_TOP_PX = 20;
const THREAD_CONTENT_BOTTOM_PX = 8;
const WORK_THREAD_CONTENT_TOP_PX = 26;
const WORK_THREAD_CONTENT_BOTTOM_PX = 20;
// Limit recovery to the keyboard animation and its final native scroll commit.
const IME_SCROLL_SETTLE_MS = 650;
const SIDEBAR_PRESENTATION_MAX_DELAY_MS = 450;
// Overlay scrollbars do not subtract their painted width from clientWidth.
// Keep a small right-edge hit region for the native thumb while still
// requiring the event target to be the scroll container itself.
const SCROLLBAR_POINTER_GUTTER_PX = 14;
// HistoryRequestCoordinator allows replacement after 15 seconds. Release the
// local anchor just after that boundary so an unanswered command cannot lock
// pagination forever.
const HISTORY_PAGE_REQUEST_TIMEOUT_MS = HISTORY_REQUEST_TIMEOUT_MS + 1_000;
// Keep the exact process edge until all synchronous and shortly-delayed
// Markdown/image measurements settle, but never pin a huge virtual row
// indefinitely after a successful detail response.
const DETAIL_ANCHOR_QUIET_MS = 300;
const DETAIL_ANCHOR_MAX_SETTLE_MS = 2_000;
const NO_AMBIGUOUS_TURN_IDS: readonly string[] = [];

type UserScrollDirection = "history" | "latest" | "unknown";

interface ExternalPlanProgress {
  turnId: string;
  itemId: string;
}

interface CapturedHistoryBoundary extends HistoryAnchorPoint {
  anchorOffset: number;
}

interface TouchTransactionBoundary {
  generation: number;
  captureEventTimestamp: number;
  baselineY: number;
  movedAfterCapture: boolean;
}

interface RetainedMeasurementBoundary {
  scope: string;
  sid: string | null;
  revision: string | null;
  viewId: string;
  turnId: string;
  anchorOffset: number;
}

interface HistoryPageReveal {
  generation: number;
  authorityScope: string;
  target: RetainedMeasurementBoundary | null;
  position: RetainedMeasurementBoundary | null;
  step: number;
}

interface HistoryViewportPresentation {
  sid: string | null;
  navigationScope?: string;
  sessionScope: string;
  scope: string;
  authorityScope: string;
  revision: string | null;
  generation: string | null;
  turns: Turn[];
  hasMore: boolean;
  completeArchive: boolean;
  cursor: string | null;
  browseMode: boolean;
  hasNewer: boolean;
  windowEpoch: number;
  // These can change row heights and must be presented with the same turns.
  activeTurnId: string | null;
  waitingForSubagents: boolean;
  ambiguousActiveTurnIds: readonly string[];
  sessionRunning: boolean;
  externalPlanProgress: ExternalPlanProgress | null;
}

interface HistoryPageRequestTransaction {
  sid: string | null;
  revision: string | null;
  authorityScope: string;
  viewId: string | null;
  direction: HistoryPageDirection;
  before: string | null;
  windowEpoch: number;
  activityKey: number;
  automatic: boolean;
}

interface HistoryViewportScopeTransition {
  source: HistoryViewportPresentation;
  request: HistoryPageRequestTransaction;
  presentation: HistoryViewportPresentation;
}

type ReadingBookmark = NonNullable<ReturnType<typeof captureReadingBookmark>>;
type PendingReadingRestore =
  | { position: ReadingBookmark; browsing: boolean; source: "navigation" }
  | { position: ReadingBookmark; scope: string; source: "archive" | "initial" | "detail" };

// Live/replayed turns can be readable before the first History supplies a
// revision. Stage that handoff like an in-place prepend, even during a fling.
function isFirstLiveHistory(
  current: HistoryViewportPresentation,
  incoming: HistoryViewportPresentation,
): boolean {
  return current.revision === null && incoming.revision !== null
    && !!current.sid && current.sessionScope === incoming.sessionScope
    && (current.generation === null || current.generation === incoming.generation)
    && !current.browseMode && !incoming.browseMode
    && current.turns.length > 0 && incoming.turns.length > 0;
}

// A replacement summary normally resets the viewport. Preserve the reader's
// position only while the same, explicitly requested process still owns it.
function restoresDetail(
  current: HistoryViewportPresentation,
  incoming: HistoryViewportPresentation,
  anchor: DetailAnchorTransaction | null,
): boolean {
  // The browse scope embeds the old revision. ChatView itself is keyed by
  // device and session, so verify the stable session and generation here.
  return !!anchor && anchor.scope === current.scope && current.revision !== incoming.revision
    && !!current.sid && current.sid === incoming.sid && current.generation === incoming.generation
    && incoming.turns.some(turn => turn.id === anchor.turnId && turn.detailRestoreOpen);
}

function sameHistoryViewportPresentation(
  left: HistoryViewportPresentation,
  right: HistoryViewportPresentation,
): boolean {
  return left.scope === right.scope
    && left.navigationScope === right.navigationScope
    && left.authorityScope === right.authorityScope
    && left.turns === right.turns
    && left.hasMore === right.hasMore
    && left.completeArchive === right.completeArchive
    && left.cursor === right.cursor
    && left.browseMode === right.browseMode
    && left.hasNewer === right.hasNewer
    && left.windowEpoch === right.windowEpoch
    && left.activeTurnId === right.activeTurnId
    && left.waitingForSubagents === right.waitingForSubagents
    && left.sessionRunning === right.sessionRunning
    && left.ambiguousActiveTurnIds.length === right.ambiguousActiveTurnIds.length
    && left.ambiguousActiveTurnIds.every((id, index) => id === right.ambiguousActiveTurnIds[index])
    && left.externalPlanProgress?.turnId === right.externalPlanProgress?.turnId
    && left.externalPlanProgress?.itemId === right.externalPlanProgress?.itemId;
}

function sameLiveHistoryWindow(
  current: HistoryViewportPresentation,
  incoming: HistoryViewportPresentation,
): boolean {
  return !current.browseMode && !incoming.browseMode
    && current.scope === incoming.scope
    && current.authorityScope === incoming.authorityScope
    && current.windowEpoch === incoming.windowEpoch
    && current.cursor === incoming.cursor
    && current.hasMore === incoming.hasMore
    && current.hasNewer === incoming.hasNewer;
}

function acceptedHistoryViewportTransition(
  leaseActive: boolean,
  transition: HistoryViewportScopeTransition | null,
  request: HistoryPageRequestTransaction | null,
  presented: HistoryViewportPresentation,
  incoming: HistoryViewportPresentation,
): HistoryViewportPresentation | null {
  if (!leaseActive || !transition || !request) return null;
  if (request !== transition.request
      || presented.scope !== transition.source.scope
      || presented.authorityScope !== transition.source.authorityScope
      || incoming.scope !== transition.presentation.scope
      || incoming.authorityScope !== transition.presentation.authorityScope
      || incoming.generation !== transition.presentation.generation
      || !incoming.browseMode) return null;
  return transition.presentation;
}

interface TextSelectionRetention {
  scope: string;
  anchorTurnId: string;
  focusTurnId: string;
  pointerId: number | null;
  interactionToken: number | null;
  dragging: boolean;
  releaseAnchorTurnId: string | null;
  releaseAnchorOffset: number | null;
}

interface TextSelectionCandidate {
  scope: string;
  pointerId: number;
}

function nativeSelectionBoundary(selection: Selection) {
  return {
    anchor: selection.anchorNode, anchorOffset: selection.anchorOffset,
    focus: selection.focusNode, focusOffset: selection.focusOffset,
  };
}

const TEXT_SELECTION_EXCLUDED_SELECTOR = [
  "button",
  "a",
  "input",
  "textarea",
  "select",
  "option",
  "summary",
  "[contenteditable='true']",
  "[role='button']",
  ".mermaid-block",
].join(",");

function selectionTurnId(
  root: HTMLElement | null,
  node: Node | null,
): string | null {
  if (!root || !node || !root.contains(node)) return null;
  const element = node instanceof Element ? node : node.parentElement;
  if (element?.closest("input, textarea, select, [contenteditable='true']")) return null;
  return element?.closest<HTMLElement>("[data-turn-id]")?.dataset.turnId ?? null;
}

type DetailPageDirection = "initial" | "older" | "newer";
type DetailAnchorEdge = "start" | "end";

interface DetailAnchorTransaction {
  scope: string;
  turnId: string;
  processKey?: string;
  edge: DetailAnchorEdge;
  anchorOffset: number;
  token: number;
  initialFingerprint: string;
  sawLoading: boolean;
  responseSettled: boolean;
  requestTimer: number | null;
  quietTimer: number | null;
  maxSettleTimer: number | null;
  firstFrame: number | null;
  secondFrame: number | null;
  observer: ResizeObserver | null;
  observedNode: HTMLElement | null;
}

function detailProcessNode(turn: HTMLElement, processKey?: string): HTMLElement | null {
  return turn.querySelector<HTMLElement>(processKey == null
    ? "[data-process-detail-root]"
    : `[data-process-detail-key="${CSS.escape(processKey)}"]`);
}

interface HistoryPageLoadAcceptance {
  accepted: true;
  /** The first runtime page creates its browse view synchronously in App. */
  viewId?: string;
  /** The first runtime page also freezes its new cache authority scope. */
  scopeKey?: string;
  generation?: string | null;
}

type HistoryPageLoadResult = boolean | HistoryPageLoadAcceptance;

// A cursor counts as scroll room even on a short page. At a real edge,
// let the browser scroll the thread and track its reading position.
function scrollsWithinActivity(target: EventTarget | null, deltaY: number): boolean {
  const selector = ".dsh-command-output, .claude-process-viewport:not([data-full]), "
    + ".codex-process .codex-patch, .claude-process-viewport .tool-pre";
  let body = target instanceof Element ? target.closest(selector) : null;
  while (body) {
    const end = body.scrollHeight - body.clientHeight;
    if ((deltaY <= 0 && body.hasAttribute("data-page-older"))
        || (deltaY >= 0 && body.hasAttribute("data-page-newer"))) return true;
    const tolerance = body.classList.contains("claude-process-viewport") ? 1 : 0;
    if (end > tolerance && (!deltaY || (deltaY < 0
        ? body.scrollTop > tolerance : body.scrollTop < end - tolerance))) return true;
    body = body.parentElement?.closest(selector) ?? null;
  }
  return false;
}

function readScrollMetrics(el: HTMLDivElement): ScrollMetrics {
  return {
    scrollHeight: el.scrollHeight,
    scrollTop: el.scrollTop,
    clientHeight: el.clientHeight,
  };
}

interface MomentumShift {
  offset: number;
  // The range already ends at the shifted tail. Don't subtract the shift twice.
  limited: boolean;
}

function visibleBottom(metrics: ScrollMetrics, { offset, limited }: MomentumShift) {
  return measureBottom(limited || !offset ? metrics : { ...metrics, scrollTop: metrics.scrollTop + offset });
}

// Keep the destination in the virtualizer's full coordinates across a
// handoff. The negative margin only shortens the native scroll range.
function fullScrollEnd(metrics: ScrollMetrics, { offset, limited }: MomentumShift) {
  return metrics.scrollHeight - metrics.clientHeight + (limited ? offset : 0);
}

function formatTime(ts: number): string {
  const d = new Date(ts);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

// composePastePrompt prefixes selected lines before sending. Render only that
// leading quote as plain text, without interpreting the user's own Markdown.
function renderPrompt(prompt: string) {
  if (!prompt.startsWith("> ")) return prompt;
  const split = prompt.indexOf("\n\n");
  const quoted = split < 0 ? prompt : prompt.slice(0, split);
  if (/\n(?!> |>(?:\n|$))/.test(quoted)) return prompt;
  const text = quoted.replace(/^> ?/gm, "");
  if (!text.trim()) return prompt;
  return <><blockquote className="user-quote">{text}</blockquote>
    {split < 0 ? null : <div>{prompt.slice(split + 2)}</div>}</>;
}

function detailTurnFingerprint(turn: Turn): string {
  return [
    turn.detailLoaded ? "1" : "0",
    turn.detailOldestCursor ?? "",
    turn.detailNewerCursor ?? "",
    turn.detailHasMore ? "1" : "0",
    turn.detailHasNewer ? "1" : "0",
    turn.detailAutoLoad ? "1" : "0",
    turn.detailProjection?.segments.length ?? 0,
    turn.detailProjection?.blocks.length ?? 0,
    turn.liveSpillBlocks?.length ?? 0,
    turn.liveSpilledBlockCount ?? 0,
    turn.blocks.length,
  ].join("\u0000");
}

export interface ChatViewHandle {
  prepareLayoutChange: () => void;
  revealTurn: (turnId: string, questionKey?: string) => boolean;
}

export function ChatView({ ref, sid, machineId, turns: incomingTurns, engine = "claude", loading,
  hasMore: incomingHasMore,
  completeArchive = false,
  historyPagingReady = true,
  historyRevision = null, historyViewRevision = historyRevision,
  historyGeneration = null,
  historyViewId = null, historyScopeKey = null,
  historyWindowEpoch: incomingHistoryWindowEpoch = 0,
  historyCursor: incomingHistoryCursor = null,
  browseMode: incomingBrowseMode = false, hasNewer: incomingHasNewer = false,
  onLoadMore, onLoadNewer, onReturnLatest, onPrefetchOlder,
  onLoadDetail, onEdit, onQuote, onQuoteBtw, onQuoteMain, onRewind, onToggleTurnPin, isTurnPinned,
  pendingReplyId, onOpenTurnDiff, onOpenArchivedDiff, onLoadFilePage, onPreviewMarkdown, onOpenFile: openFile,
  onOpenArtifacts, onFork, forkingPointId, imageAssets, onLoadImage,
  onAuthorizeImage,
  historyImageAssets, onLoadHistoryImage,
  onTextSelectionGuardChange,
  externalPlanProgress: incomingExternalPlanProgress = null,
  onOpenAgent,
  sessionLink, onOpenSession, dshApi, onDshPlugin,
  activeTurnId: incomingActiveTurnId = null,
  waitingForSubagents: incomingWaitingForSubagents = false,
  ambiguousActiveTurnIds: incomingAmbiguousActiveTurnIds = NO_AMBIGUOUS_TURN_IDS,
  sessionRunning: incomingSessionRunning = false,
  initialReadingState, onReadingStateSave,
  surface = "code", voiceSpeech, turnNavigator }: {
  ref?: Ref<ChatViewHandle>;
  sessionLink?: SessionMessageNavigation["sessionLink"];
  onOpenSession?: (nativeId: string) => void;
  dshApi?: DshApiClient;
  onDshPlugin?: (name: string) => void;
  sid: string | null;
  machineId?: string;
  turns: Turn[];
  completeArchive?: boolean;
  turnNavigator?: TurnNavigatorProps & { retained?: boolean; loadingArchive?: boolean };
  voiceSpeech?: boolean;
  initialReadingState?: ChatReadingState;
  onReadingStateSave?: (position: ChatReadingState | null) => void;
  surface?: Space;
  engine?: Engine;
  loading?: boolean;
  hasMore?: boolean;
  historyPagingReady?: boolean;
  historyRevision?: string | null;
  // A non-destructive replay recovery keeps the prior view scope across the
  // atomic History swap so the virtualizer preserves the current reading row.
  // Pagination/detail still use the authoritative historyRevision above.
  historyViewRevision?: string | null;
  historyGeneration?: string | null;
  historyViewId?: string | null;
  historyScopeKey?: string | null;
  historyWindowEpoch?: number;
  historyCursor?: string | null;
  browseMode?: boolean;
  hasNewer?: boolean;
  onLoadMore?: (anchorTurnId?: string) => HistoryPageLoadResult;
  onPrefetchOlder?: () => void;
  onLoadNewer?: (anchorTurnId?: string) => HistoryPageLoadResult;
  onReturnLatest?: () => void;
  onLoadDetail?: (
    turnId: string,
    before?: string | null,
    autoLoad?: boolean,
  ) => boolean;
  onEdit?: (prompt: string) => void;
  onQuote?: (text: string) => void;
  onQuoteBtw?: (text: string) => void;
  onQuoteMain?: (text: string) => void;
  onRewind?: (turn: Turn) => void;
  onToggleTurnPin?: (turn: Turn) => void;
  isTurnPinned?: (turn: Turn) => boolean;
  pendingReplyId?: string | null;
  onGetDiff?: (file: string) => void;
  onOpenTurnDiff?: (files: string[], diff: string) => void;
  onOpenArchivedDiff?: (turnId: string, revision: string, path: string) => void;
  onLoadFilePage?: LoadTurnFilePage;
  onPreviewMarkdown?: (file: string) => void;
  onOpenFile?: (file: string, line?: number) => void;
  onOpenArtifacts?: () => void;
  onFork?: (forkPointId: string) => void;
  forkingPointId?: string | null;
  imageAssets?: Record<string, InlineImageAsset>;
  onLoadImage?: (path: string, previewId?: string) => boolean;
  onAuthorizeImage?: (
    authorization: PreviewAuthorizationState,
    decision: "allow" | "deny",
  ) => boolean;
  historyImageAssets?: Record<string, HistoryImageAsset>;
  onLoadHistoryImage?: (
    turnId: string, imageId: string, variant: HistoryImageVariant,
  ) => boolean;
  onTextSelectionGuardChange?: (guard: TextSelectionGuard | null) => void;
  onOpenAgent?: (runId: string, title?: string) => void;
  externalPlanProgress?: ExternalPlanProgress | null;
  /** Exact displayed row owned by the still-running native task. Runtime-only:
   * never infer this from array position, final text, or historical activity. */
  activeTurnId?: string | null;
  waitingForSubagents?: boolean;
  /** More than one displayed row exactly aliases the active native owner.
   * Empty for idle/browse/missing-owner states, which must stay fail-closed. */
  ambiguousActiveTurnIds?: readonly string[];
  sessionRunning?: boolean;
}) {
  const { grouped } = useProcessAppearance(engine);
  const visible = useContext(PanelVisible);
  const voicePlayback = useVoicePlayback(voiceSpeech === true && visible && typeof AudioContext !== "undefined");
  const visibleRef = useRef(visible);
  visibleRef.current = visible;
  const recommendations = useDshRecommendations(engine === "dsh" ? dshApi : undefined, sid, incomingTurns);
  const scrollRef = useRef<HTMLDivElement>(null);
  const turnNavigatorRef = useRef<TurnNavigatorHandle>(null);
  const pendingRailJumpRef = useRef<{ key: string; id: string } | null>(null);
  const contentSizerRef = useRef<HTMLDivElement>(null);
  const controllerRef = useRef<ScrollFollowController | null>(null);
  if (!controllerRef.current) {
    controllerRef.current = new ScrollFollowController();
    if (initialReadingState) controllerRef.current.pause({
      scrollTop: initialReadingState.scrollTop, scrollHeight: 0, clientHeight: 0,
    });
  }
  const pendingReadingRestoreRef = useRef<PendingReadingRestore | undefined>(
    initialReadingState ? { position: initialReadingState,
      browsing: initialReadingState.browsing, source: "navigation" } : undefined,
  );
  const scrollCoordinatorRef = useRef(new ScrollCoordinator());
  const applyingScrollCommandRef = useRef(false);
  const [scrollPolicyEpoch, setScrollPolicyEpoch] = useState(0);
  const [scrollState, setScrollState] = useState<ScrollFollowSnapshot>(() =>
    controllerRef.current!.snapshot());
  const [zoom, setZoom] = useState<ChatImageSelection | null>(null);
  const openFileRef = useRef(openFile);
  useLayoutEffect(() => { openFileRef.current = openFile; }, [openFile]);
  const openCurrentFile = useCallback((file: string, line?: number) => {
    openFileRef.current?.(file, line);
  }, []);
  const onOpenFile = openFile ? openCurrentFile : undefined;
  const previewImage = useCallback((image: ChatImageSource) => {
    setZoom({ images: [{ key: "single", image }], index: 0 });
  }, []);
  const previewInlineImage = useCallback((src: string, alt: string) =>
    previewImage({ kind: "data", src, alt }), [previewImage]);
  const previewGallery = (key: string, openedImage?: ChatImageSource) => {
    const images = chatImageGallery(turns, turnImagePreviewCacheRef.current);
    const index = images.findIndex((entry) => entry.key === key);
    if (index >= 0) {
      // Preserve the clicked preview through live -> canonical handoff. Other
      // images keep lightweight references and load only when selected.
      if (openedImage) images[index] = { ...images[index], image: openedImage };
      setZoom({ images, index });
    }
  };
  const historyAnchorRef = useRef(new HistoryAnchorController());
  const automaticHistoryGeneration = useRef<number | null>(null);
  const historyPageActivityRef = useRef(new HistoryPageActivityController());
  const [historyPageActivity, setHistoryPageActivity] =
    useState<HistoryPageActivity | null>(null);
  const [failedOlderPage, setFailedOlderPage] = useState<{
    scope: string;
    before: string | null;
  } | null>(null);
  const beginHistoryPageActivity = useCallback((
    input: Omit<HistoryPageActivity, "key">,
  ): HistoryPageActivity => {
    const activity = historyPageActivityRef.current.begin(input);
    setHistoryPageActivity(activity);
    return activity;
  }, []);
  const completeHistoryPageActivity = useCallback((key?: number): boolean => {
    if (!historyPageActivityRef.current.complete(key)) return false;
    setHistoryPageActivity(null);
    return true;
  }, []);
  const historyRequestRef = useRef<HistoryPageRequestTransaction | null>(null);
  const prepareAutomaticPrepend = useRef<(next: HistoryViewportPresentation) => boolean>(() => false);
  const turnNodeRefs = useRef(new Map<string, HTMLDivElement>());
  const turnSizeObserverRef = useRef<ResizeObserver | null>(null);
  const textSelectionCandidateRef = useRef<TextSelectionCandidate | null>(null);
  const textSelectionRef = useRef<TextSelectionRetention | null>(null);
  const nativeSelectionBoundaryRef = useRef<ReturnType<typeof nativeSelectionBoundary> | null>(null);
  const textSelectionReleaseFrameRef = useRef<number | null>(null);
  const selectionScrollIntentFnRef = useRef<(() => void) | null>(null);
  const [textSelection, setTextSelection] =
    useState<TextSelectionRetention | null>(null);
  const detailAnchorRef = useRef<DetailAnchorTransaction | null>(null);
  const cancelDetailAnchorFnRef = useRef<
    ((releaseInteraction?: boolean) => void) | null
  >(null);
  const historyReleaseFrameRef = useRef<number | null>(null);
  const historyRevealRef = useRef<HistoryPageReveal | null>(null);
  const historyRequestTimeoutRef = useRef<{
    generation: number | null;
    activityKey: number;
    timer: number;
  } | null>(null);
  const historyLoadGateRef = useRef(new OlderHistoryLoadGate());
  const wheelHistoryLoadGateRef = useRef(new OlderHistoryLoadGate());
  const wheelGestureTimerRef = useRef<number | null>(null);
  const wheelGestureActiveRef = useRef(false);
  const autoLoadedBoundaryRef = useRef<string | null>(null);
  const lastScrollTopRef = useRef(0);
  const renderedScrollScopeRef = useRef<string | null>(null);
  const touchYRef = useRef<number | null>(null);
  const processTouchRef = useRef<TouchEvent<HTMLDivElement>["touches"][number] | null>(null);
  const navigationVerticalTouchRef = useRef(false);
  const touchOriginRef = useRef<{
    x: number;
    y: number;
    intent: "pending" | "vertical" | "sidebar";
  } | null>(null);
  const detachedTouchEndRef = useRef<((event: globalThis.TouchEvent) => void) | null>(null);
  const touchEndListenerRef = useRef<AbortController | null>(null);
  const clearTouchEndListener = useCallback(() => {
    touchEndListenerRef.current?.abort();
    touchEndListenerRef.current = null;
  }, []);
  const touchMomentumActiveRef = useRef(false);
  const touchTailDistanceRef = useRef(0);
  const momentumRef = useRef<MomentumShift>({ offset: 0, limited: false });
  const deferredScrollRef = useRef<PendingScrollWrite | null>(null);
  const recentArchiveScrollRef = useRef<ArchiveScrollOrigin | null>(null);
  const rememberArchiveScroll = useCallback((priorTop: number, target: number) => {
    const archive = { priorTop, target, expires: performance.now() + USER_SCROLL_INTENT_IDLE_MS };
    recentArchiveScrollRef.current = archive;
    return archive;
  }, []);
  const touchEventClockOffsetRef = useRef<number | null>(null);
  const touchTransactionBoundaryRef =
    useRef<TouchTransactionBoundary | null>(null);
  const touchHistoryGenerationRef = useRef<number | null>(null);
  const userScrollIntentRef = useRef(false);
  const userScrollDirectionRef = useRef<UserScrollDirection | null>(null);
  const userScrollIntentTimerRef = useRef<number | null>(null);
  const explicitLatestRef = useRef<{
    target: number; leadingPad: string | undefined; pendingOffset: boolean; source: "touch" | "jump";
  } | null>(null);
  const restoreNativeScrollRef = useRef<(() => void) | null>(null);
  const imeTailUntilRef = useRef(0);
  const clearScrollGesture = useCallback(() => {
    clearTouchEndListener();
    processTouchRef.current = null;
    touchYRef.current = null;
    touchOriginRef.current = null;
    touchTransactionBoundaryRef.current = null;
    touchEventClockOffsetRef.current = null;
    touchMomentumActiveRef.current = false;
    navigationVerticalTouchRef.current = false;
    userScrollIntentRef.current = false;
    userScrollDirectionRef.current = null;
    wheelGestureActiveRef.current = false;
    if (userScrollIntentTimerRef.current !== null) {
      window.clearTimeout(userScrollIntentTimerRef.current);
      userScrollIntentTimerRef.current = null;
    }
    if (wheelGestureTimerRef.current !== null) {
      window.clearTimeout(wheelGestureTimerRef.current);
      wheelGestureTimerRef.current = null;
    }
    historyLoadGateRef.current.endGesture();
    wheelHistoryLoadGateRef.current.endGesture();
  }, [clearTouchEndListener]);
  const scrollbarDragIntentRef = useRef<{
    scope: string;
    pointerId: number;
  } | null>(null);
  // A real downward gesture may finish while the final cached-newer page is
  // still installing. Remember only that exact viewport scope so the settled
  // page can hand back to the live runtime without requiring a second scroll.
  const manualLatestIntentRef = useRef<string | null>(null);
  const turnKeySnapshotRef = useRef<TurnKeySnapshot | null>(null);
  const continuationRenderKeysRef = useRef(new ContinuationRenderKeys());
  const turnImagePreviewCacheRef = useRef(new TurnImagePreviewCache());
  // `historyViewRevision` is kept as a compatibility scope for the
  // non-destructive recovery path. Deep-history browsing supplies an explicit
  // stable view id: revision/view changes reset, window paging does not.
  const resolvedHistoryViewId = historyViewId ?? historyViewRevision ?? "";
  const sessionScope = `${historyScopeKey ?? ""}\u0000${sid ?? ""}`;
  const incomingScrollScope = historyViewId == null
    ? `${sessionScope}\u0000${resolvedHistoryViewId}`
    : `${sessionScope}\u0000${historyViewRevision ?? historyRevision ?? ""}\u0000${resolvedHistoryViewId}`;
  const incomingHistoryPresentation: HistoryViewportPresentation = {
    sid,
    navigationScope: turnNavigator?.scopeKey,
    sessionScope,
    scope: incomingScrollScope,
    authorityScope: [sessionScope, historyRevision ?? "", historyGeneration ?? ""].join("\u0000"),
    revision: historyRevision,
    generation: historyGeneration,
    turns: incomingTurns,
    hasMore: !!incomingHasMore,
    completeArchive,
    cursor: incomingHistoryCursor,
    browseMode: incomingBrowseMode,
    hasNewer: !!incomingHasNewer,
    windowEpoch: incomingHistoryWindowEpoch,
    activeTurnId: incomingActiveTurnId,
    waitingForSubagents: incomingWaitingForSubagents,
    ambiguousActiveTurnIds: incomingAmbiguousActiveTurnIds,
    sessionRunning: incomingSessionRunning,
    externalPlanProgress: incomingExternalPlanProgress,
  };
  const latestHistoryPresentationRef =
    useRef<HistoryViewportPresentation>(incomingHistoryPresentation);
  latestHistoryPresentationRef.current = incomingHistoryPresentation;
  const pendingHistoryPresentationRef =
    useRef<HistoryViewportPresentation | null>(null);
  const historyViewportLeaseRef = useRef(false);
  const historyViewportTransitionRef =
    useRef<HistoryViewportScopeTransition | null>(null);
  const [presentedHistory, setPresentedHistory] =
    useState<HistoryViewportPresentation>(incomingHistoryPresentation);
  const presentedHistoryRef = useRef(presentedHistory);
  presentedHistoryRef.current = presentedHistory;
  const sidebarShellRef = useRef<HTMLElement | null>(null);
  const sidebarPresentationTimerRef = useRef<number | null>(null);
  const cancelSidebarPresentation = useCallback(() => {
    const timer = sidebarPresentationTimerRef.current;
    if (timer === null) return;
    sidebarPresentationTimerRef.current = null;
    window.clearTimeout(timer);
  }, []);
  useLayoutEffect(() => cancelSidebarPresentation, [cancelSidebarPresentation]);

  const flushSidebarPresentation = useCallback(() => {
    if (sidebarPresentationTimerRef.current === null) return;
    cancelSidebarPresentation();
    if (historyViewportLeaseRef.current) return;
    const incoming = latestHistoryPresentationRef.current;
    setPresentedHistory(current =>
      sameLiveHistoryWindow(current, incoming)
        && !sameHistoryViewportPresentation(current, incoming) ? incoming : current);
  }, [cancelSidebarPresentation]);

  const presentHistory = useCallback((incoming: HistoryViewportPresentation) => {
    const current = presentedHistoryRef.current;
    if (sameHistoryViewportPresentation(current, incoming)) {
      cancelSidebarPresentation();
      return;
    }
    if (visibleRef.current && sidebarShellRef.current?.hasAttribute("data-sidebar-motion")
        && sameLiveHistoryWindow(current, incoming)) {
      // Each snapshot is cumulative. Bound the wait from the first pending
      // update so continuous output and a held swipe cannot postpone it.
      sidebarPresentationTimerRef.current ??= window.setTimeout(
        flushSidebarPresentation, SIDEBAR_PRESENTATION_MAX_DELAY_MS,
      );
      return;
    }
    cancelSidebarPresentation();
    const firstHistory = isFirstLiveHistory(current, incoming);
    const installingArchive = !current.completeArchive && incoming.completeArchive
      && current.scope === incoming.scope && current.authorityScope === incoming.authorityScope;
    const refreshingDetail = restoresDetail(current, incoming, detailAnchorRef.current);
    if ((firstHistory || installingArchive || refreshingDetail)
        && !pendingReadingRestoreRef.current && !controllerRef.current?.isFollowing()
        && (refreshingDetail || (!detailAnchorRef.current
          && !scrollCoordinatorRef.current.isInteractionLocked()))) {
      // Capture the last visible block even if an older page still owns an
      // anchor. Its old virtual index may be thousands of rows away.
      const viewport = scrollRef.current;
      const position = viewport && captureReadingBookmark(viewport, firstHistory);
      if (position) {
        let target = incoming.turns.find(turn => turn.id === position.turnId);
        if (!target && firstHistory) {
          const live = current.turns.find(turn => turn.id === position.turnId);
          const matches = live && incoming.turns.filter(turn => matchesNavigationTurn(live, turn));
          if (matches?.length === 1) target = matches[0];
        }
        if (target) pendingReadingRestoreRef.current = {
          position: { ...position, turnId: target.id }, scope: incoming.scope,
          source: refreshingDetail ? "detail" : firstHistory ? "initial" : "archive",
        };
      }
    }
    setPresentedHistory(incoming);
  }, [cancelSidebarPresentation, flushSidebarPresentation]);

  const transitionPresentation = acceptedHistoryViewportTransition(
    historyViewportLeaseRef.current,
    historyViewportTransitionRef.current,
    historyRequestRef.current,
    presentedHistory,
    incomingHistoryPresentation,
  );
  // A revision/generation handoff can briefly expose an empty replacement.
  // Keep the same session's complete old scope mounted until its rows arrive;
  // same-authority rollback invalidation deliberately does not qualify.
  const retainPendingHistory = loading && sid
    && presentedHistory.sid === sid && presentedHistory.turns.length
    && !incomingTurns.length
    && presentedHistory.authorityScope
      !== incomingHistoryPresentation.authorityScope;
  const stageFirstHistory = isFirstLiveHistory(presentedHistory, incomingHistoryPresentation);
  const stageReadingHandoff = stageFirstHistory
    || restoresDetail(presentedHistory, incomingHistoryPresentation, detailAnchorRef.current);
  const scopedPresentedHistory = retainPendingHistory || stageReadingHandoff
    ? presentedHistory
    : (presentedHistory.scope === incomingScrollScope
      ? presentedHistory
      : transitionPresentation ?? incomingHistoryPresentation);
  // Every scroll/virtualization transaction must use the presentation's own
  // scope. During a pending empty handoff that is intentionally the old scope,
  // never the incoming revision's scope.
  const scrollScope = scopedPresentedHistory.scope;
  useLayoutEffect(() => () => {
    imeTailUntilRef.current = 0;
    restoreNativeScrollRef.current?.();
  }, [scrollScope, visible]);
  const {
    turns,
    hasMore,
    cursor: historyCursor,
    browseMode,
    hasNewer,
    windowEpoch: historyWindowEpoch,
    activeTurnId,
    waitingForSubagents,
    ambiguousActiveTurnIds,
    sessionRunning,
    externalPlanProgress,
  } = scopedPresentedHistory;
  const hasHistoryViewport = turns.length > 0 || (sessionRunning && !browseMode);
  const supplemental = useMemo(() => presentAsyncQuestionReplies(turns, pendingReplyId), [turns, pendingReplyId]);
  turnImagePreviewCacheRef.current.update(sid, turns);

  useLayoutEffect(() => {
    if (!hasHistoryViewport) return;
    const shell = scrollRef.current?.closest<HTMLElement>(".shell");
    if (!shell || typeof MutationObserver === "undefined") return;
    sidebarShellRef.current = shell;
    const observer = new MutationObserver(() => {
      if (!shell.hasAttribute("data-sidebar-motion")) flushSidebarPresentation();
    });
    observer.observe(shell, { attributes: true, attributeFilter: ["data-sidebar-motion"] });
    return () => {
      sidebarShellRef.current = null;
      observer.disconnect();
    };
  }, [flushSidebarPresentation, hasHistoryViewport]);

  const presentAutomaticPrepend = useCallback((incoming: HistoryViewportPresentation) => {
    const request = historyRequestRef.current;
    const current = presentedHistoryRef.current;
    if (!request?.automatic || incoming.completeArchive || current.scope !== incoming.scope
        || request.authorityScope !== incoming.authorityScope
        || request.windowEpoch !== current.windowEpoch || request.before !== current.cursor
        || request.windowEpoch === incoming.windowEpoch || request.before === incoming.cursor
        || !prepareAutomaticPrepend.current(incoming)) return false;
    pendingHistoryPresentationRef.current = null;
    cancelSidebarPresentation();
    setPresentedHistory(incoming);
    return true;
  }, [cancelSidebarPresentation]);

  useLayoutEffect(() => {
    const incoming = latestHistoryPresentationRef.current;
    if (retainPendingHistory) {
      cancelSidebarPresentation();
      pendingHistoryPresentationRef.current = incoming;
      return;
    }
    if (presentedHistory.scope !== incoming.scope && !stageReadingHandoff) {
      cancelSidebarPresentation();
      const retained = acceptedHistoryViewportTransition(
        historyViewportLeaseRef.current,
        historyViewportTransitionRef.current,
        historyRequestRef.current,
        presentedHistory,
        incoming,
      );
      if (retained) {
        // The first runtime page creates a cache-backed browse scope. Keep the
        // exact pre-request rows mounted under that accepted target scope until
        // the physical gesture ends; even a zero-latency response is staged.
        pendingHistoryPresentationRef.current =
          sameHistoryViewportPresentation(retained, incoming) ? null : incoming;
        historyViewportTransitionRef.current = null;
        setPresentedHistory(retained);
        return;
      }
      historyViewportLeaseRef.current = false;
      historyViewportTransitionRef.current = null;
      pendingHistoryPresentationRef.current = null;
      setPresentedHistory(incoming);
      return;
    }
    // A prepend changes the scroll origin. Keep the previous origin until
    // the native gesture stops decelerating.
    if (!(touchMomentumActiveRef.current && isIOS()) && presentAutomaticPrepend(incoming)) return;
    if (historyViewportLeaseRef.current) {
      pendingHistoryPresentationRef.current = incoming;
      return;
    }
    presentHistory(incoming);
  }, [
    cancelSidebarPresentation,
    incomingActiveTurnId, incomingAmbiguousActiveTurnIds, incomingExternalPlanProgress,
    incomingSessionRunning, incomingWaitingForSubagents,
    incomingBrowseMode, incomingHasMore, incomingHasNewer,
    incomingHistoryCursor, incomingHistoryWindowEpoch, incomingTurns,
    incomingHistoryPresentation.completeArchive,
    incomingHistoryPresentation.authorityScope,
    incomingScrollScope, presentAutomaticPrepend, presentHistory, presentedHistory, retainPendingHistory,
    stageReadingHandoff,
  ]);

  const beginHistoryViewportLease = useCallback(() => {
    historyViewportLeaseRef.current = true;
  }, []);
  const flushHistoryViewportLease = useCallback(() => {
    historyViewportLeaseRef.current = false;
    historyViewportTransitionRef.current = null;
    const pending = pendingHistoryPresentationRef.current
      ?? latestHistoryPresentationRef.current;
    pendingHistoryPresentationRef.current = null;
    presentHistory(pending);
  }, [presentHistory]);
  const activeScrollScopeRef = useRef(scrollScope);
  activeScrollScopeRef.current = scrollScope;
  const newestTurn = turns.at(-1);
  const hasOpenTail = !!newestTurn && (
    !newestTurn.done || newestTurn.blocks.some((block) => !block.done)
  );
  const committedTailRef = useRef<{
    scope: string;
    newest: Turn | undefined;
    open: boolean;
    visible: boolean;
    topInset: number;
    completeArchive: boolean;
  } | null>(null);
  const clearArchiveOffsetRef = useRef<(() => void) | null>(null);
  useLayoutEffect(() => () => clearArchiveOffsetRef.current?.(), [scrollScope, visible]);
  const turnKeySnapshot = updateTurnKeySnapshot(
    turnKeySnapshotRef.current,
    turns,
    scrollScope,
  );
  turnKeySnapshotRef.current = turnKeySnapshot;
  // Live and paginated views have separate scroll anchors. A reader's
  // disclosure choices belong to the turn across both views of the same
  // session revision, including when a virtual row is remounted.
  const disclosureScope = [
    machineId, surface, engine, scopedPresentedHistory.sid,
    scopedPresentedHistory.revision, scopedPresentedHistory.generation,
  ].join("\u0000");
  continuationRenderKeysRef.current.update(disclosureScope, turns);
  const [activeHistoryGeneration, setActiveHistoryGeneration] = useState<number | null>(null);
  const [measurementBoundary, setMeasurementBoundary] =
    useState<RetainedMeasurementBoundary | null>(null);
  const navigationBoundaryRef = useRef<RetainedMeasurementBoundary | null>(null);
  const readingPositionRef = useRef<ReadingPosition | null>(null);
  const [processDisclosureOpen, setProcessDisclosureOpen] = useState<
    Record<string, boolean>
  >({});
  const processDisclosure = (key: string) => processDisclosureOpen[key]
    ?? initialReadingState?.disclosures[key.slice(disclosureScope.length + 1)];
  const rememberProcessDisclosure = useCallback((key: string, open: boolean) => {
    setProcessDisclosureOpen((current) => {
      const next = { ...current, [key]: open };
      const keys = Object.keys(next);
      if (keys.length > 512) delete next[keys[0]];
      return next;
    });
  }, []);
  const stagedOlderMetadata = (
    scopedPresentedHistory.scope !== incomingHistoryPresentation.scope
    || scopedPresentedHistory.generation
      !== incomingHistoryPresentation.generation
    || scopedPresentedHistory.cursor !== incomingHistoryPresentation.cursor
    || scopedPresentedHistory.hasMore !== incomingHistoryPresentation.hasMore
  );
  const olderHistoryAvailability: "unavailable" | "pending" | "ready" =
    !incomingHistoryPresentation.hasMore
      ? "unavailable"
      : stagedOlderMetadata || !historyPagingReady || !hasMore
          || !incomingHistoryPresentation.cursor
        ? "pending"
        : "ready";
  const showOlderHistory = olderHistoryAvailability !== "unavailable";
  const canLoadOlder = olderHistoryAvailability === "ready";
  const warmOlderRef = useRef(onPrefetchOlder);
  warmOlderRef.current = onPrefetchOlder;
  useEffect(() => {
    if (visible && canLoadOlder && !historyRequestRef.current
        && (!browseMode || automaticHistoryGeneration.current !== null)) {
      warmOlderRef.current?.();
    }
  }, [visible, canLoadOlder, browseMode, scrollScope, historyCursor]);
  const deferredOlderIntentRef = useRef<{
    authorityScope: string;
    viewId: string;
    cursor: string | null;
  } | null>(null);
  const canLoadNewer = browseMode && !!hasNewer;
  const historyInsetRef = useRef({
    scope: scrollScope,
    enabled: !!hasMore,
  });
  if (historyInsetRef.current.scope !== scrollScope) {
    // At scrollTop 0 the old pagination inset cannot be recovered by
    // scrolling up. Keep it through this in-place refresh, as for a prepend.
    const restore = pendingReadingRestoreRef.current;
    historyInsetRef.current = {
      scope: scrollScope,
      enabled: !!hasMore || (restore?.source === "detail" && restore.scope === scrollScope
        && historyInsetRef.current.enabled),
    };
  } else if (hasMore) {
    historyInsetRef.current.enabled = true;
  }
  const contentTopInset = surface === "work"
    ? WORK_THREAD_CONTENT_TOP_PX : THREAD_CONTENT_TOP_PX;
  const contentBottomInset = surface === "work"
    ? WORK_THREAD_CONTENT_BOTTOM_PX : THREAD_CONTENT_BOTTOM_PX;
  const historyTopInset = contentTopInset + (
    historyInsetRef.current.enabled ? HISTORY_LOAD_HEADER_PX : 0
  );
  const historyBottomInsetRef = useRef({
    scope: scrollScope,
    enabled: canLoadNewer,
  });
  if (historyBottomInsetRef.current.scope !== scrollScope) {
    historyBottomInsetRef.current = { scope: scrollScope, enabled: canLoadNewer };
  } else if (canLoadNewer) {
    historyBottomInsetRef.current.enabled = true;
  }
  const historyBottomInset = contentBottomInset + (
    historyBottomInsetRef.current.enabled
      ? HISTORY_LOAD_HEADER_PX + 8 : 8
  );
  const activeHistoryAnchor = historyAnchorRef.current.current();
  const keyedPrependActive = activeHistoryGeneration !== null
    && activeHistoryAnchor?.generation === activeHistoryGeneration
    && activeHistoryAnchor.sid === sid
    && activeHistoryAnchor.revision === historyRevision
    && (activeHistoryAnchor.viewId ?? null) === resolvedHistoryViewId;
  const keyedPrependResponseReady = keyedPrependActive
    && historyPageStatus(activeHistoryAnchor, {
      sid, revision: historyRevision, cursor: historyCursor,
      viewId: resolvedHistoryViewId, hasMore: !!hasMore,
      windowEpoch: historyWindowEpoch, hasNewer: canLoadNewer,
    }) === "complete";
  // An explicit pagination, detail, or selection anchor still owns its row
  // until its transaction releases the viewport.
  const shouldRetainReadingBoundary = useCallback(() =>
    !controllerRef.current?.isFollowing()
    || historyRequestRef.current !== null
    || historyAnchorRef.current.current() !== null
    || detailAnchorRef.current !== null
    || textSelectionRef.current !== null,
  []);
  const scopedMeasurementBoundary = measurementBoundary?.scope === scrollScope
    && shouldRetainReadingBoundary()
    ? measurementBoundary : null;
  const activeTextSelection = textSelection?.scope === scrollScope
    ? textSelection : null;
  const retainedSelectionBoundary =
    activeTextSelection?.releaseAnchorTurnId != null
    && activeTextSelection.releaseAnchorOffset != null
      ? {
        scope: scrollScope,
        sid,
        revision: historyRevision,
        viewId: resolvedHistoryViewId,
        turnId: activeTextSelection.releaseAnchorTurnId,
        anchorOffset: activeTextSelection.releaseAnchorOffset,
      }
      : null;
  const historyReveal = historyRevealRef.current;
  const precedingTurnId = keyedPrependResponseReady
      && activeHistoryAnchor?.phase === "pending"
      && historyReveal?.generation === activeHistoryAnchor.generation
      && historyReveal.authorityScope === incomingHistoryPresentation.authorityScope
    ? turns[turns.findIndex(turn => turn.id === activeHistoryAnchor.oldestTurnId) - 1]?.id
    : undefined;
  const retainedMeasurementBoundary = retainedSelectionBoundary
    ?? (historyReveal?.position?.scope === scrollScope ? historyReveal.position : null)
    ?? scopedMeasurementBoundary
    ?? (keyedPrependActive && activeHistoryAnchor ? {
      scope: scrollScope,
      sid,
      revision: historyRevision,
      viewId: resolvedHistoryViewId,
      turnId: activeHistoryAnchor.anchorTurnId,
      anchorOffset: activeHistoryAnchor.anchorOffset,
    } : null);
  const retainedMeasurementBoundaryRef =
    useRef<RetainedMeasurementBoundary | null>(retainedMeasurementBoundary);
  retainedMeasurementBoundaryRef.current = retainedMeasurementBoundary;
  const activeDetailAnchor = detailAnchorRef.current?.scope === scrollScope
    ? detailAnchorRef.current : null;
  // Read the epoch so pointer interaction changes synchronously reconfigure
  // the virtualizer even when no other chat state changed.
  void scrollPolicyEpoch;
  const virtualScrollPolicy = scrollCoordinatorRef.current.policy(
    scrollState.followOutput,
  );
  const virtualAnchorTo = keyedPrependActive
      && activeHistoryAnchor?.direction === "newer"
    ? "end" : "start";
  const canFollowLiveTail = useCallback((source: "layout" | "touch" = "layout") =>
    visibleRef.current && activeScrollScopeRef.current === scrollScope
      && renderedScrollScopeRef.current === scrollScope
      && !browseMode
      && !shouldRetainReadingBoundary()
      && (!userScrollIntentRef.current || (source === "touch" && touchMomentumActiveRef.current
        && userScrollDirectionRef.current === "latest"))
      && touchYRef.current === null
      && !wheelGestureActiveRef.current
      && !scrollCoordinatorRef.current.isInteractionLocked(),
  [browseMode, scrollScope, shouldRetainReadingBoundary]);
  const followArchiveTail = committedTailRef.current !== null
    && committedTailRef.current.completeArchive !== scopedPresentedHistory.completeArchive
    && (committedTailRef.current.scope === scrollScope
      ? canFollowLiveTail()
      : visible && !browseMode && !pendingReadingRestoreRef.current);
  const readingRestore = pendingReadingRestoreRef.current;
  const turnIndexes = useMemo(() => new Map(turns.map((turn, index) => [turn.id, index])),
    [turns]);
  const readingRestoreIndex = readingRestore
    && (readingRestore.source === "navigation" || readingRestore.scope === scrollScope)
    ? turnIndexes.get(readingRestore.position.turnId) ?? -1 : -1;
  const virtualizer = useVirtualizer({
    count: turns.length,
    getScrollElement: () => scrollRef.current,
    // Hidden retained panels report zero-sized DOM. Keep the last viewport and
    // row measurements until the same nodes are visible again.
    observeElementRect: useCallback<VirtualizerOptions<HTMLDivElement, Element>["observeElementRect"]>((instance, callback) => observeElementRect(instance,
      rect => { if (visibleRef.current && rect.height > 0) callback(rect); }), []),
    observeElementOffset: useCallback<VirtualizerOptions<HTMLDivElement, Element>["observeElementOffset"]>((instance, callback) => observeElementOffset(instance,
      (offset, scrolling) => {
        if (!visibleRef.current) return;
        // The debounced idle notification carries the last event's offset.
        // A prepend may have moved the viewport before its scroll event fires.
        const top = scrolling ? offset : instance.scrollElement?.scrollTop ?? offset;
        callback(top + momentumRef.current.offset, scrolling);
      }), []),
    measureElement: useCallback<NonNullable<VirtualizerOptions<HTMLDivElement, Element>["measureElement"]>>((element, entry, instance) => {
      if (!visibleRef.current || !element.getClientRects().length) {
        const index = instance.indexFromElement(element);
        return instance.itemSizeCache.get(instance.options.getItemKey(index))
          ?? instance.options.estimateSize(index);
      }
      return measureElement(element, entry, instance);
    }, []),
    estimateSize: index => initialReadingState?.sizes[turns[index]?.id]
      ?? HISTORY_VIRTUAL_ESTIMATE_PX,
    // A newly mounted live view follows the tail. Seed the virtual range
    // there before the browser has measured the incoming scroll element.
    initialOffset: initialReadingState?.scrollTop ?? Math.max(0, turns.length - 1)
      * (HISTORY_VIRTUAL_ESTIMATE_PX + HISTORY_TURN_GAP_PX),
    getItemKey: turnKeySnapshot.getItemKey,
    // In-flow rows use the DOM reading/history anchors below. A second keyed
    // virtual-core anchor can apply after touchend and undo their correction,
    // so history always uses a start anchor here. Live-tail follow
    // remains owned by ChatView's measured-tail observer below.
    anchorTo: virtualAnchorTo,
    followOnAppend: virtualScrollPolicy.followOnAppend,
    scrollToFn: (offset, options, instance) => {
      if (!visibleRef.current) return;
      // scrollToEnd keeps reconciling its target as streamed rows or the IME
      // resize. Changing followOnAppend does not cancel that pending operation.
      // Check ownership at the actual DOM write, including delayed corrections;
      // otherwise they can fight the reader's anchor or impersonate momentum.
      // Explicit history/detail offsets and scope resets own their synchronous
      // write even when output following is paused.
      if (!applyingScrollCommandRef.current && !canFollowLiveTail()) return;
      elementScroll(offset, options, instance);
    },
    scrollEndThreshold: 80,
    overscan: HISTORY_VIRTUAL_OVERSCAN,
    rangeExtractor: (range) => {
      const indexes = defaultRangeExtractor(range);
      let first = indexes[0] ?? 0;
      let last = indexes[indexes.length - 1] ?? 0;
      const retain = (index: number) => {
        if (index < 0) return;
        first = Math.min(first, index);
        last = Math.max(last, index);
      };
      if (readingRestoreIndex >= 0 && (readingRestoreIndex < first || readingRestoreIndex > last)) {
        // Restoring can cross thousands of virtual rows after the history
        // window changes. Render only a viewport around the destination.
        const width = range.endIndex - range.startIndex;
        return defaultRangeExtractor({ ...range, startIndex: readingRestoreIndex,
          endIndex: Math.min(range.count - 1, readingRestoreIndex + width) });
      }
      // A direct jump changes the virtual range itself. Until the new offset
      // is observed, retaining its target could mount thousands of intervening
      // rows just to join it to the outgoing viewport.
      const retained = retainedMeasurementBoundaryRef.current;
      const anchorIndex = retained && retained !== navigationBoundaryRef.current
        ? turnIndexes.get(retained.turnId) ?? -1 : -1;
      // A native fling can move ahead of the current DOM. A passive anchor
      // must never bridge the distance between two far-apart virtual windows.
      if (!scopedPresentedHistory.completeArchive
          || (anchorIndex >= first - HISTORY_VIRTUAL_OVERSCAN
            && anchorIndex <= last + HISTORY_VIRTUAL_OVERSCAN)) retain(anchorIndex);
      const revealTurnId = precedingTurnId ?? (historyReveal?.target?.scope === scrollScope
        ? historyReveal.target.turnId : undefined);
      if (revealTurnId) retain(turnIndexes.get(revealTurnId) ?? -1);
      retain(activeDetailAnchor
        ? turnIndexes.get(activeDetailAnchor.turnId) ?? -1
        : -1);
      if (activeTextSelection) {
        retain(turnIndexes.get(activeTextSelection.anchorTurnId) ?? -1);
        retain(turnIndexes.get(activeTextSelection.focusTurnId) ?? -1);
      }
      // Normal-flow virtual rows must be contiguous. During the short bounded
      // history/detail/selection transaction, keep the complete span to the
      // retained row mounted: clipping that span can remove the only native
      // anchor exactly when a page is prepended. Transactions already have
      // explicit release/timeout paths, so this does not permanently expand
      // the resident DOM.
      const span: number[] = [];
      for (let index = first; index <= last; index += 1) span.push(index);
      return span;
    },
    gap: HISTORY_TURN_GAP_PX,
    paddingStart: historyTopInset,
    paddingEnd: historyBottomInset,
  });
  // DOM reading-position compensation below owns in-flow row growth. CSS and
  // virtualizer anchoring stay disabled to avoid applying the same delta twice.
  virtualizer.shouldAdjustScrollPositionOnItemSizeChange = () => false;

  const setMomentumOffset = useCallback((el: HTMLDivElement, offset: number, limit = false) => {
    const content = contentSizerRef.current;
    if (!content) return;
    const previous = momentumRef.current;
    // When a pan turns back toward the tail, move the native end by the
    // same amount as the rows. WebKit can then decelerate and bounce at
    // the visible edge without a JS correction on each scroll event.
    const end = el.scrollHeight - el.clientHeight;
    const remaining = Math.max(0, end - el.scrollTop) + (previous.limited ? previous.offset : 0);
    const next = Math.min(offset, remaining);
    const limited = next > 0 && (previous.limited || limit);
    if (next === previous.offset && limited === previous.limited) return;
    momentumRef.current = { offset: next, limited };
    content.style.top = next ? `${-next}px` : "";
    content.style.marginBottom = limited ? content.style.top : "";
    virtualizer.scrollOffset = el.scrollTop + next;
    if (readingPositionRef.current) readingPositionRef.current = captureReadingPosition(el, scrollScope);
  }, [scrollScope, virtualizer]);

  // A new absolute destination supersedes the entire previous gesture.
  const discardMomentumOffset = (el: HTMLDivElement) => {
    recentArchiveScrollRef.current = null;
    deferredScrollRef.current = null;
    setMomentumOffset(el, 0);
  };

  // iOS keeps delivering native offsets in the pre-reflow coordinate space.
  // Transfer the temporary offset to the scroller once the fling is over.
  const settleMomentumOffset = useCallback(function transfer(retry = 0) {
    deferredScrollRef.current = null;
    const { offset, limited } = momentumRef.current;
    const el = scrollRef.current;
    const content = contentSizerRef.current;
    if (!offset || !el || !content) return;
    const before = el.scrollTop;
    // Transfer both the range and the position in one paint. A delayed
    // write must not expose the full range underneath a shifted tail.
    if (limited) {
      content.style.marginBottom = "";
      momentumRef.current = { offset, limited: false };
    }
    const target = Math.max(0, Math.min(el.scrollHeight - el.clientHeight, before + offset));
    // Some WebKit scroll surfaces truncate fractional writes. Round once at
    // the transfer to avoid drifting a pixel on every interrupted gesture.
    if (retry) el.scrollTo({ top: Math.round(target), behavior: "auto" });
    else el.scrollTop = Math.round(target);
    // Keep the residual visible until WebKit has actually applied the write.
    const remaining = target - el.scrollTop;
    if (Math.abs(remaining) > 1) {
      const pending = { target, priorTop: null };
      deferredScrollRef.current = pending;
      // A new pan, scope, destination or native acknowledgement supersedes
      // the transfer. Never keep writing scrollTop against a moving finger.
      if (retry < 2) window.requestAnimationFrame(() => {
        if (deferredScrollRef.current === pending && !userScrollIntentRef.current
            && touchYRef.current === null) transfer(retry + 1);
      });
    }
    // The last write after an interrupted archive scroll can itself precede
    // another old-range sample. Give this transfer its own short guard.
    else if (recentArchiveScrollRef.current && el.scrollTop - before > el.clientHeight) {
      rememberArchiveScroll(before, el.scrollTop);
    }
    setMomentumOffset(el, deferredScrollRef.current ? remaining : 0, limited);
    lastScrollTopRef.current = el.scrollTop;
    const metrics = readScrollMetrics(el);
    const latest = explicitLatestRef.current;
    if (limited && !deferredScrollRef.current && latest?.source === "touch" && measureBottom(metrics).atBottom) {
      // Native heights round to whole pixels. Confirm the restored edge
      // before a late sample can reach capture, without rearming the fling.
      latest.target = fullScrollEnd(metrics, momentumRef.current);
      latest.leadingPad = content.dataset.lead;
    }
    controllerRef.current?.recordProgrammaticScroll(metrics);
  }, [rememberArchiveScroll, setMomentumOffset]);
  useLayoutEffect(() => {
    const content = contentSizerRef.current;
    return () => {
      explicitLatestRef.current = null;
      recentArchiveScrollRef.current = null;
      deferredScrollRef.current = null;
      momentumRef.current = { offset: 0, limited: false };
      if (content) {
        content.style.top = "";
        content.style.marginBottom = "";
      }
    };
  }, [hasHistoryViewport, scrollScope, visible]);

  const measureTurnOffset = useCallback((turnId: string): number | null => {
    const el = scrollRef.current;
    const node = turnNodeRefs.current.get(turnId);
    if (!el || !node) return null;
    return node.getBoundingClientRect().top - el.getBoundingClientRect().top;
  }, []);

  const restoreRetainedMeasurementBoundary = useCallback((duringLayout = false): boolean => {
    const pending = pendingReadingRestoreRef.current;
    if (!visibleRef.current || (pending && pending.source !== "navigation")) return false;
    const boundary = retainedMeasurementBoundaryRef.current;
    const el = scrollRef.current;
    const controller = controllerRef.current;
    if (!el || !controller || !shouldRetainReadingBoundary()) return false;
    const reading = readingPositionRef.current;
    const archiveGestureReflow = presentedHistoryRef.current.completeArchive
      && (touchOriginRef.current?.intent === "vertical" || touchMomentumActiveRef.current);
    let prependingUnderTouch = false;
    let delta: number | null = null;
    if (reading?.scope === activeScrollScopeRef.current
        && !controller.isFollowing()
        && !historyAnchorRef.current.current() && !detailAnchorRef.current
        && !textSelectionRef.current && !scrollCoordinatorRef.current.isInteractionLocked()
        // A terminal collapse can arrive during the touchend idle lease.
        // A populated archive also measures rows above the viewport as each
        // swipe reveals them. The content coordinate excludes native motion.
        && (archiveGestureReflow || (touchYRef.current === null
          && (!touchMomentumActiveRef.current || reading.expandedProcesses.some(
            process => process.dataset.processAutoCollapsed === "true"))))
        && !scrollbarDragIntentRef.current) {
      delta = readingPositionDelta(el, reading);
    }
    // Preserve native motion that has not reached onScroll yet. Explicit
    // history/selection transactions instead own their exact viewport offset.
    const maxScrollTop = Math.max(0, el.scrollHeight - el.clientHeight);
    // Collapsing a tall process can make the old scrollTop exceed the new
    // range. Browsers clamp it before observers run. That lost distance is
    // layout movement, not a user scroll; applying the content delta to the
    // already-clamped position would move the reading paragraph twice.
    const clampedDistance = delta != null && delta < 0 && el.scrollTop >= maxScrollTop - 0.5
      ? Math.max(0, lastScrollTopRef.current - maxScrollTop) : 0;
    let nativeMotion = delta == null ? 0
      : el.scrollTop + clampedDistance - lastScrollTopRef.current;
    if (delta != null) delta += clampedDistance;
    if (delta == null) {
      const request = historyRequestRef.current;
      const presented = presentedHistoryRef.current;
      const committingOlderPage = request?.automatic
        && request.authorityScope === presented.authorityScope
        && request.windowEpoch !== presented.windowEpoch
        && request.before !== presented.cursor;
      prependingUnderTouch = !!committingOlderPage && touchYRef.current !== null && isIOS();
      const historyAnchor = historyAnchorRef.current.current();
      const retainingAutomaticPage = historyAnchor?.phase === "applied"
        && historyAnchor.generation === automaticHistoryGeneration.current
        && !textSelectionRef.current;
      const placingNavigationTurn = boundary != null && boundary === navigationBoundaryRef.current;
      if (!boundary || boundary.scope !== activeScrollScopeRef.current
          || scrollCoordinatorRef.current.isInteractionLocked()
          || (placingNavigationTurn && !duringLayout)
          || (!committingOlderPage && !retainingAutomaticPage && !placingNavigationTurn && (userScrollIntentRef.current
            || touchYRef.current !== null || wheelGestureActiveRef.current))) return false;
      // The scroll handler rebases the page synchronously. The render's row
      // boundary can still be from the preceding scroll event.
      const point = retainingAutomaticPage ? historyAnchor : null;
      const offset = measureTurnOffset(point?.anchorTurnId ?? boundary.turnId);
      if (offset == null) return false;
      delta = offset - (point?.anchorOffset ?? boundary.anchorOffset);
      if (retainingAutomaticPage) {
        // A late image/Markdown resize can land between native scroll events.
        // Correct only the reflow component; the scroll delta still belongs to
        // the reader, who can keep moving into the next prefetched page.
        nativeMotion = el.scrollTop - lastScrollTopRef.current;
        delta += nativeMotion;
      }
      if (placingNavigationTurn && (Math.abs(delta) <= 0.5
          || (delta > 0 && el.scrollTop >= maxScrollTop - 0.5))) {
        navigationBoundaryRef.current = null;
        setMeasurementBoundary({ ...boundary, anchorOffset: offset });
        return false;
      }
    }
    if (Math.abs(delta) <= 0.5) return false;
    const content = contentSizerRef.current;
    if (((isIOS() && (archiveGestureReflow || touchMomentumActiveRef.current))
          || deferredScrollRef.current?.priorTop === null)
        && content && !controller.isFollowing()) {
      // Let the browser own scrollTop through the pan, deceleration and any
      // outstanding write. Shift only the measured reflow above the reader.
      setMomentumOffset(el, momentumRef.current.offset + delta);
      return true;
    }
    const previousTop = el.scrollTop;
    // Let the native scroller clamp at its real edges.
    el.scrollTop += delta;
    // The first measured rows can differ from the archive's estimates.
    // Rebase the destination by the layout write only, never by finger motion.
    const origin = recentArchiveScrollRef.current;
    if (origin && performance.now() < origin.expires) origin.target += el.scrollTop - previousTop;
    // Consecutive measurements can precede the native scroll event. A stale
    // virtual range would unmount the row whose offset we just corrected.
    if (presentedHistoryRef.current.completeArchive) {
      virtualizer.scrollOffset = el.scrollTop + momentumRef.current.offset;
    }
    if (prependingUnderTouch && delta > 1) {
      const target = Math.min(maxScrollTop, previousTop + delta);
      if (target - el.scrollTop > 1) {
        deferredScrollRef.current = { target, priorTop: null };
        setMomentumOffset(el, target - el.scrollTop);
      } else if (touchOriginRef.current?.intent === "pending") {
        // Only a page installed at touchstart can precede the first sample
        // of a new pan. An ongoing swipe can reach the next page immediately.
        deferredScrollRef.current = { target, priorTop: previousTop };
      }
    }
    lastScrollTopRef.current = el.scrollTop - nativeMotion;
    controller.recordProgrammaticScroll({
      ...readScrollMetrics(el), scrollTop: lastScrollTopRef.current,
    });
    return Math.abs(el.scrollTop - previousTop) > 0.5;
  }, [measureTurnOffset, setMomentumOffset, shouldRetainReadingBoundary, virtualizer]);

  const rememberReadingPosition = () => {
    if (!visibleRef.current) return;
    const el = scrollRef.current;
    if (!el || controllerRef.current?.isFollowing()
        || historyAnchorRef.current.current() || detailAnchorRef.current
        || textSelectionRef.current || scrollCoordinatorRef.current.isInteractionLocked()) {
      readingPositionRef.current = null;
      return;
    }
    readingPositionRef.current = captureReadingPosition(el, scrollScope);
  };

  const saveReadingStateRef = useRef<() => void>(() => {});
  saveReadingStateRef.current = () => {
    const el = scrollRef.current;
    if (!onReadingStateSave || !el?.clientHeight || pendingReadingRestoreRef.current) return;
    const bookmark = controllerRef.current?.isFollowing() ? null : captureReadingBookmark(el);
    if (!bookmark) {
      onReadingStateSave(null);
      return;
    }
    const sizes: Record<string, number> = {};
    for (const item of virtualizer.takeSnapshot()) {
      const turn = turns[item.index];
      if (turn) sizes[turn.id] = item.size;
    }
    const disclosures = { ...initialReadingState?.disclosures };
    for (const [key, value] of Object.entries(processDisclosureOpen)) {
      if (key.startsWith(`${disclosureScope}\u0000`)) disclosures[key.slice(disclosureScope.length + 1)] = value;
    }
    onReadingStateSave({ ...bookmark, sizes,
      disclosures: Object.fromEntries(Object.entries(disclosures).slice(-512)), browsing: browseMode });
  };
  // Save as the visible view leaves, before RetainedPanel hides the thread.
  // A later eviction of that hidden panel must not overwrite the bookmark.
  useLayoutEffect(() => {
    if (visible) return () => saveReadingStateRef.current();
  }, [visible]);

  const measureDetailEdge = useCallback((
    turnId: string,
    edge: DetailAnchorEdge,
    processKey?: string,
  ): number | null => {
    const el = scrollRef.current;
    const turnNode = turnNodeRefs.current.get(turnId);
    if (!el || !turnNode) return null;
    const processNode = detailProcessNode(turnNode, processKey)
      ?? (processKey == null ? turnNode : null);
    if (!processNode) return null;
    const viewportRect = el.getBoundingClientRect();
    const processRect = processNode.getBoundingClientRect();
    return (edge === "end" ? processRect.bottom : processRect.top)
      - viewportRect.top;
  }, []);

  const firstTurnId = turns[0]?.id ?? null;
  const captureHistoryBoundary = useCallback(
    (): CapturedHistoryBoundary | null => {
      const el = scrollRef.current;
      const viewportTop = el?.getBoundingClientRect().top;
      let anchorTurnId: string | null = null;
      let bestDistance = Number.POSITIVE_INFINITY;
      if (el && viewportTop != null) {
        for (const [turnId, node] of turnNodeRefs.current) {
          const rect = node.getBoundingClientRect();
          if (rect.bottom <= viewportTop
              || rect.top >= viewportTop + el.clientHeight) continue;
          const distance = Math.abs(rect.top - viewportTop);
          if (distance < bestDistance) {
            anchorTurnId = turnId;
            bestDistance = distance;
          }
        }
      }
      // The virtual range may still describe the previous viewport. Only the
      // physical history edge can substitute the first row for a missing DOM
      // anchor; elsewhere wait until the new visible range has mounted.
      if (!anchorTurnId && el && isAtHistoryEdge(readScrollMetrics(el))) {
        anchorTurnId = firstTurnId;
      }
      if (!anchorTurnId) return null;
      // A fast native scroll can reach the edge before virtualization mounts
      // the first row. Its known top inset is still part of the reading offset;
      // using zero would discard the history header on the next prepend.
      const anchorOffset = measureTurnOffset(anchorTurnId)
        ?? historyTopInset - (el?.scrollTop ?? 0);
      return {
        anchorTurnId,
        oldestTurnId: firstTurnId,
        anchorOffset,
      };
    },
    [firstTurnId, historyTopInset, measureTurnOffset],
  );
  const beginHistoryAnchor = (request: HistoryPageRequestTransaction, point: HistoryAnchorPoint) => {
    const { sid, revision, viewId, before, windowEpoch, direction } = request;
    const generation = historyAnchorRef.current.begin({
      sid, revision, viewId, before, windowEpoch, direction,
      source: direction === "older" ? "server" : "local",
      ...point,
    });
    automaticHistoryGeneration.current = request.automatic ? generation : null;
    if (touchYRef.current !== null) {
      touchHistoryGenerationRef.current = generation;
      const clockOffset = touchEventClockOffsetRef.current;
      touchTransactionBoundaryRef.current = {
        generation,
        captureEventTimestamp: clockOffset == null
          ? Number.POSITIVE_INFINITY
          : window.performance.now() - clockOffset,
        baselineY: touchYRef.current,
        movedAfterCapture: false,
      };
    } else {
      touchHistoryGenerationRef.current = null;
      touchTransactionBoundaryRef.current = null;
    }
    setActiveHistoryGeneration(generation);
    return generation;
  };

  prepareAutomaticPrepend.current = next => {
    if (textSelectionRef.current?.dragging || touchOriginRef.current?.intent === "sidebar"
        || scrollCoordinatorRef.current.isInteractionLocked()) return false;
    const anchor = historyAnchorRef.current.current();
    const point = captureHistoryBoundary();
    if (!point || !next.turns.some(turn => turn.id === point.anchorTurnId)) return false;
    if (anchor) {
      if (!historyAnchorRef.current.rebasePending(anchor.generation, point)) return false;
    } else {
      // A fast pan can outrun the virtual rows at request time. Use the
      // now-visible row only for a request that never had an anchor. Never
      // resurrect an anchor cancelled by a later gesture.
      const request = historyRequestRef.current;
      const pending = historyRequestTimeoutRef.current;
      if (!request?.automatic || !pending || pending.activityKey !== request.activityKey
          || pending.generation !== null) return false;
      pending.generation = beginHistoryAnchor(request, point);
    }
    setMeasurementBoundary({
      scope: next.scope, sid, revision: historyRevision, viewId: resolvedHistoryViewId,
      turnId: point.anchorTurnId, anchorOffset: point.anchorOffset,
    });
    return true;
  };

  const clearHistoryRequestTimeout = useCallback((generation?: number) => {
    const pending = historyRequestTimeoutRef.current;
    if (!pending || (generation != null
        && pending.generation !== generation)) return;
    window.clearTimeout(pending.timer);
    historyRequestTimeoutRef.current = null;
  }, []);

  const cancelHistoryAnchor = useCallback((generation?: number): boolean => {
    const activeGeneration =
      historyAnchorRef.current.current()?.generation ?? null;
    const cancelled = historyAnchorRef.current.cancel(generation);
    if (!cancelled) return false;
    if (automaticHistoryGeneration.current === activeGeneration) {
      automaticHistoryGeneration.current = null;
    }
    if (historyRevealRef.current?.generation === activeGeneration) {
      historyRevealRef.current = null;
    }
    if (touchHistoryGenerationRef.current === activeGeneration) {
      touchHistoryGenerationRef.current = null;
      touchTransactionBoundaryRef.current = null;
    }
    if (historyReleaseFrameRef.current !== null) {
      window.cancelAnimationFrame(historyReleaseFrameRef.current);
      historyReleaseFrameRef.current = null;
    }
    setActiveHistoryGeneration(null);
    return cancelled;
  }, []);

  // A layout observer can see WebKit's old offset before scroll capture.
  // Use the same bounds for the Latest button and the virtualized rows.
  const touchReboundDistance = useCallback((el: HTMLDivElement) => {
    const latest = explicitLatestRef.current;
    if (latest?.source !== "touch" || momentumRef.current.limited || deferredScrollRef.current
        || clearArchiveOffsetRef.current || applyingScrollCommandRef.current || pendingRailJumpRef.current
        || imeTailUntilRef.current > performance.now() || !canFollowLiveTail("touch")) return 0;
    const metrics = readScrollMetrics(el);
    if (latest.target !== fullScrollEnd(metrics, momentumRef.current)) return 0;
    const bottom = measureBottom(metrics);
    if (bottom.atBottom || (!bottom.nearBottom && bottom.distance > touchTailDistanceRef.current)) return 0;
    return bottom.distance;
  }, [canFollowLiveTail]);

  const syncScrollState = useCallback((next: ScrollFollowSnapshot) => {
    // The controls follow the visible rows while native scrollTop catches up.
    const el = scrollRef.current;
    if (clearArchiveOffsetRef.current || (el && next.followOutput && !next.nearBottom
        && touchReboundDistance(el) > 0)) {
      next = { ...next, atBottom: true, nearBottom: true };
    } else if (momentumRef.current.offset && el) {
      const { atBottom, nearBottom } = visibleBottom(readScrollMetrics(el), momentumRef.current);
      next = { ...next, atBottom, nearBottom };
    }
    setScrollState((previous) =>
      previous.followOutput === next.followOutput && previous.nearBottom === next.nearBottom
        && previous.atBottom === next.atBottom
        ? previous
        : next);
  }, [touchReboundDistance]);

  const observeScrollLayout = useCallback(() => {
    const el = scrollRef.current;
    const controller = controllerRef.current;
    if (visibleRef.current && el && el.clientHeight > 0 && controller)
      syncScrollState(controller.observeLayout(readScrollMetrics(el)));
  }, [syncScrollState]);

  const applyScrollCommand = useCallback((command: ScrollCommand | null, followTarget?: number) => {
    if (!visibleRef.current || !command) return;
    const el = scrollRef.current;
    const controller = controllerRef.current;
    if (!el || !controller) return;
    applyingScrollCommandRef.current = true;
    try {
      if (command.kind === "bottom") {
        virtualizer.scrollToEnd({ behavior: command.behavior });
      } else {
        virtualizer.scrollToOffset(command.offset, { behavior: "auto" });
      }
    } finally {
      applyingScrollCommandRef.current = false;
    }
    if (followTarget != null) {
      // Only the handoff can retire a constrained offset. If the native
      // write lags, keep any new output aligned on top of that offset.
      const { offset, limited } = momentumRef.current;
      const pending = Math.max(limited ? offset : 0, followTarget - el.scrollTop);
      if (pending !== offset) setMomentumOffset(el, pending);
    }
    lastScrollTopRef.current = el.scrollTop;
    syncScrollState(controller.recordProgrammaticScroll(readScrollMetrics(el)));
  }, [setMomentumOffset, syncScrollState, virtualizer]);

  const rememberLatestTarget = (el: HTMLDivElement, source: "touch" | "jump") => {
    explicitLatestRef.current = {
      source,
      target: fullScrollEnd(el, momentumRef.current),
      leadingPad: contentSizerRef.current?.dataset.lead,
      pendingOffset: true,
    };
  };

  const maintainFollowedLiveTail = useCallback((cause: "layout" | "momentum" = "layout") => {
    const el = scrollRef.current;
    if (!el || !canFollowLiveTail()) return;
    const metrics = readScrollMetrics(el);
    const latest = explicitLatestRef.current;
    const atEnd = measureBottom(metrics).distance <= 0.5;
    // If the viewport grows by exactly the residual offset, scrollTop
    // doesn't change and no native scroll event will clear the translation.
    if (atEnd && latest?.source === "touch" && momentumRef.current.offset
        && !momentumRef.current.limited) setMomentumOffset(el, 0);
    const target = fullScrollEnd(metrics, momentumRef.current);
    if (latest) {
      // A touch rebound can swap rows for an equally tall leading spacer.
      // Only a change to the full range matters for that gesture. Jumps
      // still need to repair WebKit's clamp when distant rows are recycled.
      const leadingPad = contentSizerRef.current?.dataset.lead;
      if (cause === "layout" && latest.target === target
          && (latest.source === "touch" || latest.leadingPad === leadingPad)) return;
      latest.target = target;
      latest.leadingPad = leadingPad;
    }
    if (atEnd) return;
    // Initial archive alignment can also stall before the first gesture.
    applyScrollCommand(
      scrollCoordinatorRef.current.requestBottom("auto"),
      latest?.source === "touch" || momentumRef.current.limited ? target : undefined,
    );
  }, [applyScrollCommand, canFollowLiveTail, setMomentumOffset]);

  const pauseNativeScroll = useCallback((el: HTMLDivElement, afterPaint?: () => void) => {
    // Keep programmatic scrolls enabled but remove the native pan target for
    // two full paints. Restoring in the first frame can coalesce both styles.
    restoreNativeScrollRef.current?.();
    const overflowY = el.style.overflowY;
    el.style.overflowY = "hidden";
    let paints = 0;
    const settle = () => {
      if (++paints < 3) {
        frame = window.requestAnimationFrame(settle);
        return;
      }
      restoreNativeScrollRef.current?.();
      afterPaint?.();
    };
    let frame = window.requestAnimationFrame(settle);
    restoreNativeScrollRef.current = () => {
      window.cancelAnimationFrame(frame);
      el.style.overflowY = overflowY;
      restoreNativeScrollRef.current = null;
    };
  }, []);

  useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    let previousHeight = el.clientHeight;
    const keyboardOpen = () => document.documentElement.hasAttribute("data-ios-chat-ime");
    let imeViewportHeight = keyboardOpen() ? window.visualViewport?.height ?? 0 : 0;
    const observer = new ResizeObserver(() => {
      const nextHeight = el.clientHeight;
      if (!visibleRef.current || nextHeight === 0) return;
      if (Math.abs(nextHeight - previousHeight) < 0.5) return;
      const viewport = window.visualViewport;
      // A tap in the thread already owns its native scroll gesture. Only
      // reset a following pane when the keyboard retracts without a gesture
      // (e.g. Done). Rewriting the same scrollTop can leave WebKit painting
      // the old scroll layer even though the DOM reports the new maximum.
      const open = keyboardOpen();
      // A focus pan can commit an old thread offset *after* the smaller
      // viewport and its new bottom have already painted. Idle turns have
      // no streaming update to correct it. Retain only an existing follow,
      // never an archive, selection or user-owned reading position.
      if (open && nextHeight < previousHeight && !touchMomentumActiveRef.current
          && canFollowLiveTail() && contentSizerRef.current?.dataset.trail === "0") {
        imeTailUntilRef.current = performance.now() + IME_SCROLL_SETTLE_MS;
      }
      const closing = !open && imeViewportHeight > 0 && viewport && viewport.scale <= 1.01
        && canFollowLiveTail() && !touchMomentumActiveRef.current;
      if (closing && viewport.height > imeViewportHeight && nextHeight > previousHeight
          && controllerRef.current?.isFollowing() && contentSizerRef.current?.dataset.trail === "0"
          && isAtLatestEdge(readScrollMetrics(el))) {
        pauseNativeScroll(el);
        const max = Math.max(0, el.scrollHeight - nextHeight);
        if (el.scrollTop > max) el.scrollTop = max;
      }
      // Blur can release the fixed shell before visualViewport starts growing.
      imeViewportHeight = open || (closing
        && viewport.height + 1 < Math.max(window.innerHeight, document.documentElement.clientHeight))
        ? viewport?.height ?? 0 : 0;
      previousHeight = nextHeight;
      // Composer actions and the mobile keyboard resize the thread from
      // outside the virtual list. ResizeObserver runs before paint, so retain
      // the live-tail intent here instead of exposing one wrong-height frame.
      maintainFollowedLiveTail();
      observeScrollLayout();
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [canFollowLiveTail, hasHistoryViewport, maintainFollowedLiveTail, observeScrollLayout, pauseNativeScroll, scrollScope]);

  useLayoutEffect(() => {
    const el = scrollRef.current;
    const content = contentSizerRef.current;
    if (!el || !content || typeof ResizeObserver === "undefined") return;
    const shell = content.closest(".shell");
    let measuredWidth = el.clientWidth;
    const followMeasuredTail = () => {
      if (!visibleRef.current) return;
      measuredWidth = el.clientWidth;
      // TanStack updates the in-flow leading spacer from ResizeObserver
      // measurements. Correct the retained reading row in this same
      // pre-paint notification so the spacer update never becomes a visible
      // intermediate jump.
      const tail = committedTailRef.current;
      if (shouldRetainReadingBoundary()) restoreRetainedMeasurementBoundary();
      else if (explicitLatestRef.current || (tail?.open && tail.scope === scrollScope))
        maintainFollowedLiveTail();
      observeScrollLayout();
    };
    const observer = new ResizeObserver((entries) => {
      if (!visibleRef.current) return;
      for (const entry of entries) {
        const node = entry.target as HTMLElement;
        if (node !== content && node.isConnected) virtualizer.resizeItem(
          Number(node.dataset.index), node.getBoundingClientRect().height,
        );
      }
      followMeasuredTail();
    });
    turnSizeObserverRef.current = observer;
    for (const node of turnNodeRefs.current.values()) observer.observe(node);
    observer.observe(content);
    // WebKit can commit TanStack's in-flow spacer mutation after its current
    // ResizeObserver delivery, leaving one painted estimate-height gap before
    // the next delivery. DOM mutations run at the pre-paint microtask boundary,
    // so observe the actual streamed text/tool/spacer commit as well. The same
    // strict follow/gesture/selection/transaction gates above still own whether
    // a bottom command is allowed.
    const mutationObserver = typeof MutationObserver === "undefined"
      ? null
      : new MutationObserver((records) => {
        if (records.every(record => record.target === shell
            || (record.attributeName === "style" && record.target instanceof Element
              && record.target.classList.contains("claude-process-rail")))
            && el.clientWidth === measuredWidth) return;
        followMeasuredTail();
      });
    mutationObserver?.observe(content, {
      childList: true,
      characterData: true,
      subtree: true,
      attributes: true,
      attributeFilter: ["style"],
    });
    // Desktop sidebar changes can reflow the thread without a ChatView commit.
    // Mobile drawer transforms leave its layout width unchanged.
    if (shell) mutationObserver?.observe(shell, {
      attributes: true, attributeFilter: ["class", "style"],
    });
    // Session/revision switches request bottom before every virtual row has
    // necessarily been measured. Re-assert the same follow intent on the next
    // frame after the replacement sizer is mounted.
    followMeasuredTail();
    return () => {
      observer.disconnect();
      turnSizeObserverRef.current = null;
      mutationObserver?.disconnect();
    };
  }, [
    maintainFollowedLiveTail, observeScrollLayout, restoreRetainedMeasurementBoundary,
    hasHistoryViewport, scrollScope, shouldRetainReadingBoundary, virtualizer,
  ]);

  const readingStepRef = useRef<symbol | null>(null);
  const pauseOutputFollow = useCallback(() => {
    readingStepRef.current = null;
    const el = scrollRef.current;
    const controller = controllerRef.current;
    if (!el || !controller) return;
    syncScrollState(controller.pause(readScrollMetrics(el)));
  }, [syncScrollState]);

  // Opening a process or inline step pauses following, without locking
  // the thread against scrolling, pagination or a jump to the latest turn.
  const readProcessStep = useCallback(() => {
    const el = scrollRef.current;
    const controller = controllerRef.current;
    if (!el || !controller?.isFollowing() || shouldRetainReadingBoundary()) return;
    const token = Symbol();
    const priorTop = el.scrollTop;
    readingStepRef.current = token;
    explicitLatestRef.current = null;
    readingPositionRef.current = null;
    syncScrollState(controller.pause(readScrollMetrics(el)));
    return (resume = true) => {
      if (readingStepRef.current !== token) return;
      readingStepRef.current = null;
      if (!resume || el !== scrollRef.current || controller !== controllerRef.current
          || renderedScrollScopeRef.current !== scrollScope || !visibleRef.current) return;
      // WebKit can deliver a scrollbar or accessibility scroll without a
      // preceding wheel/touch intent. Don't pull a reader back to the tail.
      if (el.scrollTop < priorTop - 1 && !isAtLatestEdge(readScrollMetrics(el))) return;
      syncScrollState(controller.resume(readScrollMetrics(el)));
      maintainFollowedLiveTail();
    };
  }, [maintainFollowedLiveTail, scrollScope, shouldRetainReadingBoundary, syncScrollState]);

  const publishTextSelection = useCallback((
    selection: TextSelectionRetention | null,
  ) => {
    if (!onTextSelectionGuardChange) return;
    if (!selection || selection.scope !== scrollScope || !sid) {
      onTextSelectionGuardChange(null);
      return;
    }
    onTextSelectionGuardChange({
      sid,
      revision: historyRevision,
      viewId: resolvedHistoryViewId,
      scopeKey: historyScopeKey,
      turnIds: [selection.anchorTurnId, selection.focusTurnId],
    });
  }, [
    historyRevision, historyScopeKey, onTextSelectionGuardChange,
    resolvedHistoryViewId, scrollScope, sid,
  ]);

  const commitTextSelection = useCallback((
    selection: TextSelectionRetention | null,
  ) => {
    textSelectionRef.current = selection;
    setTextSelection(selection);
    publishTextSelection(selection);
  }, [publishTextSelection]);

  const releaseTextSelectionInteraction = useCallback((
    pointerId?: number,
  ) => {
    const active = textSelectionRef.current;
    if (!active || !active.dragging
        || (pointerId != null && active.pointerId !== pointerId)) return;
    if (textSelectionReleaseFrameRef.current !== null) return;
    // Mouseup's native default action can finish one last auto-scroll / range
    // update. Keep ownership until that action has settled, then snapshot both
    // the selection and viewport together; its queued selectionchange is not
    // a new gesture and must not disable stationary resize protection.
    textSelectionReleaseFrameRef.current = window.requestAnimationFrame(() => {
      textSelectionReleaseFrameRef.current = null;
      const current = textSelectionRef.current;
      if (!current || current.interactionToken !== active.interactionToken) return;
      const releaseBoundary = captureHistoryBoundary();
      const native = window.getSelection();
      const valid = !!native && !native.isCollapsed && native.rangeCount > 0;
      nativeSelectionBoundaryRef.current = valid ? nativeSelectionBoundary(native) : null;
      if (current.interactionToken !== null) {
        // Finishing a text drag must never replay a bottom command queued while
        // the browser owned native selection auto-scroll.
        scrollCoordinatorRef.current.endInteraction(
          current.interactionToken, false,
        );
        setScrollPolicyEpoch((value) => value + 1);
      }
      commitTextSelection(valid ? {
        ...current,
        dragging: false,
        interactionToken: null,
        releaseAnchorTurnId: releaseBoundary?.anchorTurnId ?? null,
        releaseAnchorOffset: releaseBoundary?.anchorOffset ?? null,
      } : null);
    });
  }, [captureHistoryBoundary, commitTextSelection]);

  const releaseTextSelectionViewportAnchor = useCallback(() => {
    const active = textSelectionRef.current;
    if (!active || active.dragging
        || (active.releaseAnchorTurnId == null
          && active.releaseAnchorOffset == null)) return;
    // The release boundary only protects the viewport from late measurements
    // while the reader is stationary. Once a new scroll gesture starts, keep
    // the selected turns mounted but stop correcting back to the old viewport.
    commitTextSelection({
      ...active,
      releaseAnchorTurnId: null,
      releaseAnchorOffset: null,
    });
  }, [commitTextSelection]);

  const clearTextSelection = useCallback(() => {
    if (textSelectionReleaseFrameRef.current !== null) {
      window.cancelAnimationFrame(textSelectionReleaseFrameRef.current);
      textSelectionReleaseFrameRef.current = null;
    }
    textSelectionCandidateRef.current = null;
    nativeSelectionBoundaryRef.current = null;
    const active = textSelectionRef.current;
    if (active?.interactionToken != null) {
      scrollCoordinatorRef.current.endInteraction(
        active.interactionToken, false,
      );
      setScrollPolicyEpoch((value) => value + 1);
    }
    if (active) {
      commitTextSelection(null);
    } else {
      publishTextSelection(null);
    }
  }, [commitTextSelection, publishTextSelection]);

  const disposeTextSelection = useCallback(() => {
    if (textSelectionReleaseFrameRef.current !== null) {
      window.cancelAnimationFrame(textSelectionReleaseFrameRef.current);
      textSelectionReleaseFrameRef.current = null;
    }
    const selection = textSelectionRef.current;
    if (selection?.interactionToken != null) {
      scrollCoordinatorRef.current.endInteraction(
        selection.interactionToken, false,
      );
    }
    textSelectionRef.current = null;
    textSelectionCandidateRef.current = null;
    nativeSelectionBoundaryRef.current = null;
    onTextSelectionGuardChange?.(null);
  }, [onTextSelectionGuardChange]);

  const observeNativeTextSelection = useCallback(() => {
    const nativeSelection = window.getSelection();
    const candidate = textSelectionCandidateRef.current;
    const active = textSelectionRef.current;
    if (!nativeSelection || nativeSelection.isCollapsed
        || nativeSelection.rangeCount === 0) {
      // Native edge selection can transiently expose an empty range while
      // the mouse remains held. Release on the real pointer boundary instead.
      if (active && !active.dragging) clearTextSelection();
      return;
    }
    const expectedScope = active?.scope ?? candidate?.scope ?? scrollScope;
    if (expectedScope !== scrollScope) {
      clearTextSelection();
      return;
    }
    const root = scrollRef.current;
    const anchorTurnId = selectionTurnId(root, nativeSelection.anchorNode);
    const focusTurnId = selectionTurnId(root, nativeSelection.focusNode);
    if (!anchorTurnId || !focusTurnId) {
      // While the mouse is held just outside the scrollport Chromium may put
      // the focus in the surrounding document for one selectionchange. Keep
      // the last valid in-thread boundary until the next in-thread move.
      if (!active || !active.dragging) clearTextSelection();
      return;
    }
    const previous = nativeSelectionBoundaryRef.current;
    const boundary = nativeSelectionBoundary(nativeSelection);
    nativeSelectionBoundaryRef.current = boundary;
    if (active) {
      if (previous && previous.anchor === boundary.anchor
          && previous.anchorOffset === boundary.anchorOffset
          && previous.focus === boundary.focus
          && previous.focusOffset === boundary.focusOffset) return;
      // Native selection handles and keyboard extension can move without a
      // pointerdown/wheel reaching this element, including within ONE turn.
      // Yield the old stationary viewport anchor before native auto-scroll.
      if (!active.dragging) selectionScrollIntentFnRef.current?.();
      if (active.anchorTurnId === anchorTurnId && active.focusTurnId === focusTurnId) return;
      commitTextSelection({
        ...textSelectionRef.current!,
        anchorTurnId,
        focusTurnId,
      });
      return;
    }
    if (!sid) return;
    cancelDetailAnchorFnRef.current?.();
    setMeasurementBoundary(null);
    pauseOutputFollow();
    // Touch handles / a selectionchange delivered after mouseup have no
    // pressed mouse candidate. Retain their DOM without a never-ending lock.
    const interactionToken = candidate
      ? scrollCoordinatorRef.current.beginInteraction(false) : null;
    if (!candidate) selectionScrollIntentFnRef.current?.();
    const selection: TextSelectionRetention = {
      scope: scrollScope,
      anchorTurnId,
      focusTurnId,
      pointerId: candidate?.pointerId ?? null,
      interactionToken,
      dragging: !!candidate,
      releaseAnchorTurnId: null,
      releaseAnchorOffset: null,
    };
    commitTextSelection(selection);
    setScrollPolicyEpoch((value) => value + 1);
  }, [
    clearTextSelection, commitTextSelection, pauseOutputFollow, scrollScope,
    sid,
  ]);

  useEffect(() => {
    if (!visible) return;
    const handlePointerEnd = (event: globalThis.PointerEvent) => {
      if (scrollbarDragIntentRef.current?.pointerId === event.pointerId) {
        scrollbarDragIntentRef.current = null;
      }
      const candidate = textSelectionCandidateRef.current;
      if (candidate?.pointerId === event.pointerId) {
        textSelectionCandidateRef.current = null;
      }
      releaseTextSelectionInteraction(event.pointerId);
    };
    const handleDocumentPointerDown = (event: globalThis.PointerEvent) => {
      const active = textSelectionRef.current;
      if (!active || active.dragging || event.button !== 0) return;
      const target = event.target;
      if (target instanceof Element && target.closest(".selection-actions")) return;
      if (target instanceof Node && !scrollRef.current?.contains(target)) {
        clearTextSelection();
      }
    };
    const handleCopy = () => {
      if (!textSelectionRef.current) return;
      window.requestAnimationFrame(() => clearTextSelection());
    };
    document.addEventListener("selectionchange", observeNativeTextSelection);
    document.addEventListener("pointerup", handlePointerEnd);
    document.addEventListener("pointercancel", handlePointerEnd);
    document.addEventListener("pointerdown", handleDocumentPointerDown, true);
    document.addEventListener("copy", handleCopy);
    return () => {
      document.removeEventListener(
        "selectionchange", observeNativeTextSelection,
      );
      document.removeEventListener("pointerup", handlePointerEnd);
      document.removeEventListener("pointercancel", handlePointerEnd);
      document.removeEventListener(
        "pointerdown", handleDocumentPointerDown, true,
      );
      document.removeEventListener("copy", handleCopy);
    };
  }, [
    clearTextSelection, observeNativeTextSelection,
    releaseTextSelectionInteraction, visible,
  ]);

  const completeHistoryLoadGates = useCallback(() => {
    historyLoadGateRef.current.complete();
    wheelHistoryLoadGateRef.current.complete();
  }, []);

  const scheduleHistoryAnchorRelease = useCallback((generation: number) => {
    if (userScrollIntentRef.current
        || touchYRef.current !== null
        || wheelGestureActiveRef.current
        || scrollCoordinatorRef.current.isInteractionLocked()) return;
    if (historyReleaseFrameRef.current !== null) {
      window.cancelAnimationFrame(historyReleaseFrameRef.current);
    }
    const releaseAfterLayout = () => {
      historyReleaseFrameRef.current = null;
      const anchor = historyAnchorRef.current.current();
      if (!anchor || anchor.generation !== generation) return;
      if (userScrollIntentRef.current
          || touchYRef.current !== null
          || wheelGestureActiveRef.current
          || scrollCoordinatorRef.current.isInteractionLocked()) {
        // The matching gesture/interaction release schedules this again.
        return;
      }
      const reveal = historyRevealRef.current;
      const target = reveal?.target;
      const viewport = scrollRef.current;
      if (reveal?.generation === generation && target && viewport && visibleRef.current
          && target.scope === activeScrollScopeRef.current
          && reveal.authorityScope === latestHistoryPresentationRef.current.authorityScope
          && !textSelectionRef.current) {
        // Compensate the prepend before revealing anything. Subsequent frames
        // move the retained row by a bounded amount using the same anchor,
        // so a delayed measurement cannot expose an intermediate jump.
        restoreRetainedMeasurementBoundary();
        const offset = measureTurnOffset(target.turnId);
        if (offset != null) {
          if (!reveal.position && offset < target.anchorOffset - 0.5) {
            target.anchorOffset = Math.min(target.anchorOffset,
              offset + Math.min(HISTORY_REVEAL_MAX_PX, viewport.clientHeight * 0.8));
            reveal.position = { ...target, anchorOffset: offset };
            retainedMeasurementBoundaryRef.current = reveal.position;
            historyReleaseFrameRef.current = window.requestAnimationFrame(releaseAfterLayout);
            return;
          }
          const remaining = target.anchorOffset - offset;
          if (remaining > 0.5) {
            const step = Math.min(remaining, HISTORY_REVEAL_STEP_PX,
              reveal.step + HISTORY_REVEAL_ACCELERATION_PX, Math.max(3, remaining * 0.22));
            reveal.step = step;
            reveal.position = { ...target, anchorOffset: offset + step };
            retainedMeasurementBoundaryRef.current = reveal.position;
            if (restoreRetainedMeasurementBoundary() && remaining - step > 0.5) {
              historyReleaseFrameRef.current = window.requestAnimationFrame(releaseAfterLayout);
              return;
            }
          }
          if (reveal.position) {
            reveal.position = { ...target, anchorOffset: measureTurnOffset(target.turnId) ?? offset };
          }
        }
      }
      const position = reveal?.position;
      if (reveal?.generation === generation && position?.scope === activeScrollScopeRef.current) {
        retainedMeasurementBoundaryRef.current = position;
        setMeasurementBoundary(position);
      }
      cancelHistoryAnchor(generation);
      completeHistoryLoadGates();
    };
    historyReleaseFrameRef.current =
      window.requestAnimationFrame(releaseAfterLayout);
  }, [cancelHistoryAnchor, completeHistoryLoadGates, measureTurnOffset, restoreRetainedMeasurementBoundary]);

  // Freeze one retained row before either asynchronous window mutation.
  // Cached-newer paging may append at the tail and evict rows at the head, so
  // it deliberately uses the same keyed measurement transaction as prepend.
  const doLoadPage = (
    direction: HistoryPageDirection, trigger?: "button" | "automatic",
  ): boolean => {
    if (!visibleRef.current) return false;
    if (historyAnchorRef.current.current() || historyRequestRef.current) {
      return false;
    }
    if (trigger === "button" && userScrollDirectionRef.current === "unknown"
        && touchYRef.current === null && !wheelGestureActiveRef.current
        && !scrollbarDragIntentRef.current) {
      // Pointerdown on this button records a potential scroll. Its completed
      // click confirms a tap, so the prepend can be anchored on the first paint.
      userScrollIntentRef.current = false;
      userScrollDirectionRef.current = null;
      touchMomentumActiveRef.current = false;
      if (userScrollIntentTimerRef.current !== null) {
        window.clearTimeout(userScrollIntentTimerRef.current);
        userScrollIntentTimerRef.current = null;
      }
      if (historyViewportLeaseRef.current) flushHistoryViewportLease();
    }
    const el = scrollRef.current;
    const point = el ? captureHistoryBoundary() : null;
    const sourcePresentation = scopedPresentedHistory;
    if (el) pauseOutputFollow();
    const loadResult = direction === "older"
      ? onLoadMore?.(point?.anchorTurnId)
      : onLoadNewer?.(point?.anchorTurnId);
    const accepted = loadResult === true
      || (typeof loadResult === "object" && loadResult.accepted);
    const acceptance = typeof loadResult === "object" ? loadResult : null;
    const requestViewId = acceptance
      ? acceptance.viewId ?? resolvedHistoryViewId
      : resolvedHistoryViewId;
    if (!accepted) {
      clearHistoryRequestTimeout();
      completeHistoryLoadGates();
      return false;
    }
    if (direction === "older") setFailedOlderPage(null);
    const requestGeneration = acceptance
        && Object.prototype.hasOwnProperty.call(acceptance, "generation")
      ? acceptance.generation ?? null
      : historyGeneration;
    const requestScopeKey = acceptance?.scopeKey ?? historyScopeKey ?? "";
    const requestAuthorityScope = [
      requestScopeKey,
      sid ?? "",
      historyRevision ?? "",
      requestGeneration ?? "",
    ].join("\u0000");
    const requestScrollScope = acceptance?.viewId != null
      ? [
          requestScopeKey,
          sid ?? "",
          historyViewRevision ?? historyRevision ?? "",
          requestViewId,
        ].join("\u0000")
      : scrollScope;
    const activity = beginHistoryPageActivity({
      direction,
    });
    const request: HistoryPageRequestTransaction = {
      sid,
      revision: historyRevision,
      authorityScope: requestAuthorityScope,
      viewId: requestViewId,
      direction,
      before: direction === "older" ? historyCursor : null,
      windowEpoch: historyWindowEpoch,
      activityKey: activity.key,
      automatic: trigger === "automatic",
    };
    historyRequestRef.current = request;
    if (historyViewportLeaseRef.current
        && direction === "older"
        && acceptance?.viewId != null
        && requestScrollScope !== scrollScope
        && sourcePresentation.scope === scrollScope
        && sourcePresentation.authorityScope
          === incomingHistoryPresentation.authorityScope
        && sourcePresentation.cursor === historyCursor
        && sourcePresentation.windowEpoch === historyWindowEpoch) {
      historyViewportTransitionRef.current = {
        source: sourcePresentation,
        request,
        presentation: {
          ...sourcePresentation,
          scope: requestScrollScope,
          authorityScope: requestAuthorityScope,
          generation: requestGeneration,
          browseMode: true,
          hasNewer: false,
        },
      };
    } else {
      historyViewportTransitionRef.current = null;
    }
    let generation: number | null = null;
    if (point) {
      setMeasurementBoundary({
        scope: requestScrollScope,
        sid,
        revision: historyRevision,
        viewId: requestViewId,
        turnId: point.anchorTurnId,
        anchorOffset: point.anchorOffset,
      });
      generation = beginHistoryAnchor(request, point);
      historyRevealRef.current = trigger === "button"
        && !window.matchMedia("(prefers-reduced-motion: reduce)").matches
        ? { generation, authorityScope: requestAuthorityScope, target: null, position: null, step: 0 }
        : null;
    }
    clearHistoryRequestTimeout();
    const timer = window.setTimeout(() => {
      const pending = historyRequestTimeoutRef.current;
      if (!pending || pending.timer !== timer
          || pending.activityKey !== activity.key) return;
      historyRequestTimeoutRef.current = null;
      historyRequestRef.current = null;
      if (request.direction === "older") {
        setFailedOlderPage({ scope: request.authorityScope, before: request.before });
      }
      if (pending.generation != null) cancelHistoryAnchor(pending.generation);
      completeHistoryPageActivity(activity.key);
      completeHistoryLoadGates();
    }, HISTORY_PAGE_REQUEST_TIMEOUT_MS);
    historyRequestTimeoutRef.current = {
      generation,
      activityKey: activity.key,
      timer,
    };
    return true;
  };
  const doLoadMore = (): boolean => doLoadPage("older");
  const doLoadNewer = (): boolean => doLoadPage("newer");
  const doLoadMoreRef = useRef(doLoadMore);
  doLoadMoreRef.current = doLoadMore;

  const stageDeferredOlderIntent = useCallback((
    source: "touch" | "wheel" | "other",
  ): boolean => {
    const gestureGate = source === "touch"
      ? historyLoadGateRef.current
      : source === "wheel" ? wheelHistoryLoadGateRef.current : null;
    if (gestureGate && !gestureGate.acquire()) return false;
    deferredOlderIntentRef.current = {
      authorityScope: incomingHistoryPresentation.authorityScope,
      viewId: resolvedHistoryViewId,
      cursor: incomingHistoryPresentation.cursor,
    };
    return true;
  }, [
    incomingHistoryPresentation.authorityScope,
    incomingHistoryPresentation.cursor,
    resolvedHistoryViewId,
  ]);

  useLayoutEffect(() => {
    if (!visible) return;
    const pending = deferredOlderIntentRef.current;
    const currentAuthority = incomingHistoryPresentation.authorityScope;
    if (pending && (pending.authorityScope !== currentAuthority
        || pending.viewId !== resolvedHistoryViewId)) {
      deferredOlderIntentRef.current = null;
      completeHistoryLoadGates();
    }
    if (olderHistoryAvailability === "unavailable") {
      if (deferredOlderIntentRef.current) {
        deferredOlderIntentRef.current = null;
        completeHistoryLoadGates();
      }
      return;
    }
    if (pending && pending.cursor !== incomingHistoryPresentation.cursor) {
      pending.cursor = incomingHistoryPresentation.cursor;
    }
    const el = scrollRef.current;
    const source = touchYRef.current !== null
      ? "touch" : wheelGestureActiveRef.current ? "wheel" : null;
    if (olderHistoryAvailability === "pending"
        && !deferredOlderIntentRef.current
        && source
        && userScrollIntentRef.current
        && userScrollDirectionRef.current === "history"
        && el && isAtHistoryEdge(readScrollMetrics(el))) {
      stageDeferredOlderIntent(source);
      return;
    }
    const intent = deferredOlderIntentRef.current;
    if (olderHistoryAvailability !== "ready" || !intent
        || intent.authorityScope !== currentAuthority
        || intent.viewId !== resolvedHistoryViewId
        || intent.cursor !== historyCursor) return;
    deferredOlderIntentRef.current = null;
    if (!doLoadMoreRef.current()) completeHistoryLoadGates();
  }, [
    completeHistoryLoadGates, historyCursor,
    incomingHistoryPresentation.authorityScope,
    incomingHistoryPresentation.cursor,
    olderHistoryAvailability, resolvedHistoryViewId,
    stageDeferredOlderIntent, visible,
  ]);

  // Each accepted cursor can advance once. Legacy views that load at the very
  // top still gate repeated requests by gesture.
  const maybeAutoLoadOlder = (
    movingTowardHistory: boolean,
    source: "touch" | "wheel" | "other",
  ) => {
    const el = scrollRef.current;
    if (!el || !movingTowardHistory) return;
    const metrics = readScrollMetrics(el);
    if (isAtHistoryEdge(metrics) && olderHistoryAvailability === "pending") {
      stageDeferredOlderIntent(source);
      return;
    }
    const early = !!onPrefetchOlder;
    const inRange = early ? shouldPrefetchOlderHistory(metrics, true, canLoadOlder)
      : canLoadOlder && isAtHistoryEdge(metrics);
    if (!inRange || historyRequestRef.current) return;
    const anchor = historyAnchorRef.current.current();
    if (anchor && (!early || anchor.phase !== "applied"
        || anchor.generation !== automaticHistoryGeneration.current)) return;
    const boundary = [
      "older", incomingHistoryPresentation.authorityScope,
      sid ?? "", resolvedHistoryViewId, turns[0]?.id ?? "",
      turns.length, historyRevision ?? "", historyCursor ?? "", hasMore ? 1 : 0,
    ].join("\u0000");
    if (autoLoadedBoundaryRef.current === boundary) return;
    const gate = early || source === "other" ? null
      : source === "touch" ? historyLoadGateRef.current : wheelHistoryLoadGateRef.current;
    if (gate && !gate.acquire()) return;
    if (anchor) cancelHistoryAnchor(anchor.generation);
    if (doLoadPage("older", early ? "automatic" : undefined)) {
      autoLoadedBoundaryRef.current = boundary;
    } else {
      gate?.complete();
    }
  };

  const maybeAutoLoadNewer = (
    movingTowardLatest: boolean,
    source: "touch" | "wheel" | "other",
  ) => {
    const el = scrollRef.current;
    if (!el || !shouldAutoLoadNewerHistory(
      readScrollMetrics(el), movingTowardLatest, canLoadNewer,
    )) return;
    const boundary = [
      "newer", incomingHistoryPresentation.authorityScope,
      sid ?? "", resolvedHistoryViewId,
      turns.at(-1)?.id ?? "", turns.length,
      historyRevision ?? "", historyWindowEpoch, hasNewer ? 1 : 0,
    ].join("\u0000");
    if (source === "other" && autoLoadedBoundaryRef.current === boundary) return;
    const gestureGate = source === "touch"
      ? historyLoadGateRef.current
      : source === "wheel" ? wheelHistoryLoadGateRef.current : null;
    if (gestureGate && !gestureGate.acquire()) return;
    if (doLoadNewer()) {
      autoLoadedBoundaryRef.current = boundary;
    } else {
      gestureGate?.complete();
    }
  };

  // WebKit does not reliably implement CSS scroll anchoring for a virtualized
  // prepend. Restore the keyed reading row synchronously in the same layout
  // commit, before the browser can paint the inserted page. This is a bounded
  // residual correction, not a frame loop: later renders write only when a
  // real row measurement changed the retained offset.
  useLayoutEffect(() => {
    restoreRetainedMeasurementBoundary(true);
  });

  useLayoutEffect(() => {
    const request = historyRequestRef.current;
    const requestScopeChanged = request && (
      request.sid !== sid
      || request.revision !== historyRevision
      || request.authorityScope
        !== incomingHistoryPresentation.authorityScope
      || request.viewId !== resolvedHistoryViewId
    );
    const requestCompleted = request && (
      request.direction === "older"
        ? request.before !== historyCursor || !hasMore
        : request.windowEpoch !== historyWindowEpoch || !canLoadNewer
    );
    const olderRequestFailed = !requestScopeChanged && request?.direction === "older"
      && !requestCompleted && request.windowEpoch !== historyWindowEpoch;
    if (requestScopeChanged || requestCompleted || olderRequestFailed) {
      historyRequestRef.current = null;
      clearHistoryRequestTimeout();
      completeHistoryPageActivity(request?.activityKey);
    }
    if (scopedPresentedHistory.completeArchive && readingRestore?.source === "archive"
        && readingRestore.scope === scrollScope) {
      // A final native scroll can arrive after the page anchor was captured.
      // Retire the superseded page offset before restoring the newer bookmark.
      cancelHistoryAnchor();
      completeHistoryLoadGates();
      setMeasurementBoundary(null);
      return;
    }
    const anchor = historyAnchorRef.current.current();
    if (olderRequestFailed) {
      setFailedOlderPage({ scope: request.authorityScope, before: request.before });
      cancelHistoryAnchor(anchor?.generation);
      completeHistoryLoadGates();
      return;
    }
    if (!anchor) {
      if (requestScopeChanged || requestCompleted) completeHistoryLoadGates();
      return;
    }
    if (requestScopeChanged) {
      // Authority/generation are not fields on the physical row anchor. Once
      // the accepted request loses that authority, its timeout and activity
      // are already gone above, so retaining the anchor would block every
      // subsequent page forever with no self-healing path.
      cancelHistoryAnchor(anchor.generation);
      completeHistoryLoadGates();
      return;
    }
    if (anchor.sid !== sid || anchor.revision !== historyRevision
        || (anchor.viewId ?? null) !== resolvedHistoryViewId) {
      cancelHistoryAnchor(anchor.generation);
      completeHistoryLoadGates();
      return;
    }
    if (anchor.phase === "applied") {
      scheduleHistoryAnchorRelease(anchor.generation);
      return;
    }
    if (anchor.phase !== "pending") return;
    const pageStatus = historyPageStatus(anchor, {
      sid, revision: historyRevision, cursor: historyCursor,
      viewId: resolvedHistoryViewId, hasMore: !!hasMore,
      windowEpoch: historyWindowEpoch, hasNewer: canLoadNewer,
    });
    if (pageStatus === "pending") return;
    if (pageStatus === "stale") {
      const activityKey = historyRequestRef.current?.activityKey;
      historyRequestRef.current = null;
      clearHistoryRequestTimeout();
      completeHistoryPageActivity(activityKey);
      cancelHistoryAnchor(anchor.generation);
      completeHistoryLoadGates();
      return;
    }

    if (!turns.some((turn) => turn.id === anchor.anchorTurnId)) {
      // The bounded projection no longer contains the reading row. Never
      // manufacture a viewport movement from cursor metadata alone.
      const activityKey = historyRequestRef.current?.activityKey;
      historyRequestRef.current = null;
      clearHistoryRequestTimeout();
      completeHistoryPageActivity(activityKey);
      cancelHistoryAnchor(anchor.generation);
      completeHistoryLoadGates();
      return;
    }
    if (historyAnchorRef.current.markRendering(anchor.generation)) {
      historyAnchorRef.current.markApplied(anchor.generation);
      const reveal = historyRevealRef.current;
      if (precedingTurnId && reveal?.generation === anchor.generation && !textSelectionRef.current) {
        readingPositionRef.current = null;
        reveal.target = {
          scope: scrollScope, sid, revision: historyRevision, viewId: resolvedHistoryViewId,
          turnId: precedingTurnId, anchorOffset: contentTopInset,
        };
      }
      if (touchHistoryGenerationRef.current === anchor.generation
          && touchYRef.current !== null
          && touchTransactionBoundaryRef.current?.generation
            !== anchor.generation) {
        const clockOffset = touchEventClockOffsetRef.current;
        touchTransactionBoundaryRef.current = {
          generation: anchor.generation,
          captureEventTimestamp: clockOffset == null
            ? Number.POSITIVE_INFINITY
            : window.performance.now() - clockOffset,
          baselineY: touchYRef.current,
          movedAfterCapture: false,
        };
      }
      scheduleHistoryAnchorRelease(anchor.generation);
    }
  }, [
    cancelHistoryAnchor, canLoadNewer, clearHistoryRequestTimeout,
    completeHistoryLoadGates, completeHistoryPageActivity, hasMore,
    historyCursor, historyRevision, historyWindowEpoch,
    incomingHistoryPresentation.authorityScope, resolvedHistoryViewId,
    contentTopInset, precedingTurnId, readingRestore, scheduleHistoryAnchorRelease,
    scopedPresentedHistory.completeArchive, scrollScope, sid, turns,
  ]);

  useLayoutEffect(() => {
    const el = scrollRef.current;
    const controller = controllerRef.current;
    if (!visible || !el || !controller) return;

    // Initial mount, session switches, and authoritative revision replacements
    // are anchored synchronously before paint. Commit the scope only once the
    // replacement thread exists; an intermediate empty projection has no
    // viewport on which the reset command can be consumed.
    if (renderedScrollScopeRef.current !== scrollScope) {
      renderedScrollScopeRef.current = scrollScope;
      textSelectionCandidateRef.current = null;
      if (textSelectionRef.current) clearTextSelection();
      const request = historyRequestRef.current;
      const requestActivityKey = request?.activityKey;
      const anchor = historyAnchorRef.current.current();
      const enteringBrowse = browseMode
        && request?.direction === "older"
        && request.sid === sid
        && request.revision === historyRevision
        && request.viewId === resolvedHistoryViewId
        && anchor?.generation === activeHistoryGeneration
        && anchor.sid === sid
        && anchor.revision === historyRevision
        && anchor.viewId === resolvedHistoryViewId;
      if (enteringBrowse) {
        syncScrollState(controller.pause(readScrollMetrics(el)));
        return;
      }
      cancelHistoryAnchor();
      clearHistoryRequestTimeout();
      clearScrollGesture();
      scrollbarDragIntentRef.current = null;
      manualLatestIntentRef.current = null;
      historyRequestRef.current = null;
      completeHistoryPageActivity(requestActivityKey);
      autoLoadedBoundaryRef.current = null;
      historyLoadGateRef.current.complete();
      wheelHistoryLoadGateRef.current.complete();
      setMeasurementBoundary(null);
      readingPositionRef.current = null;
      cancelDetailAnchorFnRef.current?.(false);
      const resetCommand = scrollCoordinatorRef.current.reset();
      if (!pendingReadingRestoreRef.current) applyScrollCommand(resetCommand);
      syncScrollState(browseMode || pendingReadingRestoreRef.current
        ? controller.pause(readScrollMetrics(el))
        : controller.reset(readScrollMetrics(el)));
      return;
    }

    if (browseMode && controller.isFollowing()) {
      syncScrollState(controller.pause(readScrollMetrics(el)));
      return;
    }
    if (!controller.isFollowing()) {
      syncScrollState(controller.observeLayout(readScrollMetrics(el)));
    }
  }, [
    activeHistoryGeneration, applyScrollCommand, browseMode, cancelHistoryAnchor,
    clearHistoryRequestTimeout, clearScrollGesture, clearTextSelection,
    completeHistoryPageActivity, historyRevision,
    resolvedHistoryViewId,
    scrollScope, sid, syncScrollState, turns, visible,
  ]);

  const viewport = followArchiveTail || clearArchiveOffsetRef.current ? scrollRef.current : null;
  const priorArchiveTop = followArchiveTail ? viewport?.scrollTop : undefined;
  if (viewport?.clientHeight) {
    // Rekeying the rows can emit a transient scroll to zero on WebKit.
    // Keep rendering the tail until the requested end scroll lands.
    virtualizer.scrollOffset = Math.max(0, virtualizer.getTotalSize() - viewport.clientHeight);
  }
  const measuredVirtualItems = virtualizer.getVirtualItems();

  useLayoutEffect(() => {
    // presentHistory can queue a bookmark in an earlier layout effect of
    // this commit. Only consume it once its target rows have been rendered.
    const saved = readingRestore;
    const el = scrollRef.current;
    if (!visible || !saved || saved !== pendingReadingRestoreRef.current || !el) return;
    if (saved.source !== "navigation") {
      if (saved.scope !== scrollScope) {
        pendingReadingRestoreRef.current = undefined;
        return;
      }
      if (saved.source === "archive" && !scopedPresentedHistory.completeArchive) return;
    } else {
      if (!initialReadingState) {
        pendingReadingRestoreRef.current = undefined;
        return;
      }
      // The fallback mounts the last four turns without their leading spacer.
      // Even a matching node has the wrong offset until the virtual range mounts.
      if (readingRestoreIndex >= 0 && !measuredVirtualItems.length) return;
      // A cached archive can already be staged for the next render. Keep the
      // original bookmark through that handoff, but don't wait for a fetch.
      if (!scopedPresentedHistory.completeArchive
          && (completeArchive || (saved.browsing && !browseMode))) return;
    }
    const { position } = saved;
    const turn = turnNodeRefs.current.get(position.turnId);
    if (!turn) {
      if (loading || readingRestoreIndex >= 0) return;
      pendingReadingRestoreRef.current = undefined;
      if (!browseMode) {
        applyScrollCommand(scrollCoordinatorRef.current.reset());
        syncScrollState(controllerRef.current!.reset(readScrollMetrics(el)));
      }
      return;
    }
    const node = bookmarkedReadingNode(turn, position.blockIndex, position.answer);
    const offset = node === turn ? position.turnOffset : position.offset;
    const priorTop = el.scrollTop;
    const requested = priorTop + node.getBoundingClientRect().top - el.getBoundingClientRect().top - offset;
    if (saved.source !== "initial" || Math.abs(requested - priorTop) > 0.5) {
      applyScrollCommand({ kind: "offset", offset: requested });
    }
    virtualizer.scrollOffset = el.scrollTop;
    pendingReadingRestoreRef.current = undefined;
    if (saved.source === "archive" || (saved.source !== "navigation" && isIOS())) {
      // Keep the bookmark in the new virtual range even when the browser still
      // reports the old scrollTop. Measure its boundary only after shifting
      // the rows by the portion of the write that has not landed yet.
      const target = Math.max(0, Math.min(el.scrollHeight - el.clientHeight, requested));
      const archive = rememberArchiveScroll(priorTop, target);
      if (Math.abs(target - el.scrollTop) > 1) {
        deferredScrollRef.current = { target, priorTop: null };
        setMomentumOffset(el, target - el.scrollTop);
        // Transfer a dropped write or a residual measurement once. A new
        // touch takes ownership of that transfer until its own quiet frame.
        window.setTimeout(() => {
          if (recentArchiveScrollRef.current !== archive || userScrollIntentRef.current
              || !momentumRef.current.offset) return;
          settleMomentumOffset();
        }, USER_SCROLL_INTENT_IDLE_MS);
      }
      readingPositionRef.current = null;
      setMeasurementBoundary({
        scope: scrollScope, sid, revision: historyRevision, viewId: resolvedHistoryViewId,
        turnId: position.turnId, anchorOffset: turn.getBoundingClientRect().top - el.getBoundingClientRect().top,
      });
    } else {
      readingPositionRef.current = captureReadingPosition(el, scrollScope);
    }
    syncScrollState(controllerRef.current!.pause(readScrollMetrics(el)));
  }, [
    applyScrollCommand, browseMode, completeArchive, historyRevision, initialReadingState, loading,
    measuredVirtualItems, readingRestore, readingRestoreIndex, rememberArchiveScroll, resolvedHistoryViewId,
    scopedPresentedHistory.completeArchive, scrollScope, setMomentumOffset, settleMomentumOffset,
    sid, syncScrollState, turns, virtualizer, visible,
  ]);

  // A retained panel can finish a reply while hidden. Recheck a followed
  // tail on reveal, before paint, even if no further streaming frame arrives.
  useLayoutEffect(() => {
    const previous = committedTailRef.current;
    const completeArchive = scopedPresentedHistory.completeArchive;
    committedTailRef.current = { scope: scrollScope, newest: newestTurn, open: hasOpenTail, visible,
      topInset: historyTopInset, completeArchive };
    const needsCorrection = previous?.scope === scrollScope
      && (!previous.visible || previous.open || previous.newest !== newestTurn
        || previous.topInset !== historyTopInset || previous.completeArchive !== completeArchive);
    if (hasOpenTail || needsCorrection) maintainFollowedLiveTail();
    const el = scrollRef.current;
    const content = contentSizerRef.current;
    if (!followArchiveTail || !el || !content || !canFollowLiveTail()) return;
    clearArchiveOffsetRef.current?.();
    // WebKit may defer the end scroll across paints after an archive prepend.
    // Reading back the old offset here would unmount the new tail. Keep
    // its virtual range and offset the in-flow content only for the part
    // of the requested scroll the browser has not yet applied.
    const target = Math.max(0, el.scrollHeight - el.clientHeight);
    virtualizer.scrollOffset = target;
    if (priorArchiveTop != null) rememberArchiveScroll(priorArchiveTop, target);
    if (target - el.scrollTop <= 1) return;
    const deadline = performance.now() + USER_SCROLL_INTENT_IDLE_MS;
    let frame = 0;
    let previousGap = 0;
    const clear = () => {
      el.removeEventListener("scroll", align);
      window.cancelAnimationFrame(frame);
      content.style.translate = "";
      clearArchiveOffsetRef.current = null;
    };
    const align = () => {
      const gap = el.scrollHeight - el.clientHeight - el.scrollTop;
      if (gap <= 1 || !canFollowLiveTail()) {
        clear();
        return;
      }
      // A dropped initial end write uses the same handoff as an interrupted
      // archive. Don't reveal the old window while waiting for acknowledgement.
      if (performance.now() >= deadline) {
        clear();
        setMomentumOffset(el, gap, isIOS());
        settleMomentumOffset();
        return;
      }
      if (gap !== previousGap) {
        content.style.translate = `0 ${-gap}px`;
        previousGap = gap;
      }
    };
    const tick = () => {
      frame = window.requestAnimationFrame(tick);
      align();
    };
    // Native momentum can advance part of the gap before the next frame.
    // Account for it on delivery as well as when scroll events are batched.
    el.addEventListener("scroll", align, { passive: true });
    clearArchiveOffsetRef.current = clear;
    tick();
    observeScrollLayout();
  });

  useEffect(() => {
    return () => {
      cancelHistoryAnchor();
      clearHistoryRequestTimeout();
      clearTouchEndListener();
      if (wheelGestureTimerRef.current !== null) {
        window.clearTimeout(wheelGestureTimerRef.current);
      }
      if (userScrollIntentTimerRef.current !== null) {
        window.clearTimeout(userScrollIntentTimerRef.current);
        userScrollIntentTimerRef.current = null;
      }
      disposeTextSelection();
      cancelDetailAnchorFnRef.current?.(false);
    };
  }, [
    cancelHistoryAnchor, clearHistoryRequestTimeout, clearTouchEndListener, disposeTextSelection,
  ]);

  useEffect(() => { if (!visible) setZoom(null); }, [visible]);
  useEffect(() => setZoom(null), [sid]);

  const settleUserScrollIntent = () => {
    if (!visibleRef.current) {
      userScrollIntentRef.current = false;
      userScrollDirectionRef.current = null;
      return;
    }
    if (touchYRef.current !== null || wheelGestureActiveRef.current
        || scrollbarDragIntentRef.current?.scope === scrollScope) {
      scheduleViewportSettle();
      return;
    }
    const settlingTouch = touchMomentumActiveRef.current;
    touchMomentumActiveRef.current = false;
    const el = scrollRef.current;
    // Retire the old native scroll layer before reopening a distant range.
    // Only an interrupted origin change needs this, after the bounce is quiet.
    const shift = momentumRef.current;
    if (settlingTouch && el && shift.limited && shift.offset > el.clientHeight
        && measureBottom(readScrollMetrics(el)).atBottom) pauseNativeScroll(el);
    settleMomentumOffset();
    if (userScrollIntentTimerRef.current !== null) {
      window.clearTimeout(userScrollIntentTimerRef.current);
      userScrollIntentTimerRef.current = null;
    }
    const reachedLatestIntentionally = userScrollIntentRef.current
      && userScrollDirectionRef.current === "latest";
    userScrollIntentRef.current = false;
    userScrollDirectionRef.current = null;
    const controller = controllerRef.current;
    const explicitlyReachedBottom = reachedLatestIntentionally
      && !scrollCoordinatorRef.current.isInteractionLocked()
      && !textSelectionRef.current?.dragging && el != null
      && measureBottom(readScrollMetrics(el)).atBottom;
    // A downward gesture at a clamped browse edge emits no native scroll.
    // Remember the same explicit intent as onScroll, including while the last
    // cached-newer page/anchor is settling. Layout alone never leaves browse.
    if (explicitlyReachedBottom && browseMode) {
      manualLatestIntentRef.current = scrollScope;
      // A second swipe can reach the live edge before its scroll event.
      // Retiring an automatic prepend must not replay the previous swipe's
      // reading row. A cached-newer page still owns its intermediate edge.
      const request = historyRequestRef.current;
      const anchor = historyAnchorRef.current.current();
      if (!hasNewer && (!request || (request.automatic && request.direction === "older"))
          && (!anchor || (anchor.direction === "older"
            && anchor.generation === automaticHistoryGeneration.current))
          && leaveHistoryBrowse()) return;
    }
    // Only install the staged archive if the reader stayed in this view.
    // Otherwise its bookmark would suppress the live scope's bottom reset.
    flushHistoryViewportLease();
    // A page transaction owns an older exact row until its keyed correction
    // settles. Capturing the temporarily shifted DOM here would replace that
    // authority with the very jump we are trying to undo. Explicit movement
    // after attachment rebases the transaction in onScroll instead.
    const activeAnchor = historyAnchorRef.current.current();
    if (activeAnchor) {
      if (activeAnchor.phase === "applied") {
        if (historyRevealRef.current?.generation === activeAnchor.generation) {
          restoreRetainedMeasurementBoundary();
        }
        scheduleHistoryAnchorRelease(activeAnchor.generation);
      }
      return;
    }
    // At the physical edge, a final downward gesture may produce no scroll
    // event (clamping, coalescing, or short content). Settle that explicit
    // intent here; layout alone must never resume a paused history reader.
    if (explicitlyReachedBottom && !browseMode && !historyRequestRef.current
        && el && controller) {
      // A manual iOS return can receive the same late offsets as a tap on
      // Latest. Bound corrections for unchanged geometry in both cases.
      if (settlingTouch && hasOpenTail && isIOS()) rememberLatestTarget(el, "touch");
      syncScrollState(controller.resume(readScrollMetrics(el)));
      setMeasurementBoundary(null);
    }
    // A tap or a pull beyond the latest edge can leave follow enabled while
    // suppressing a queued resize correction. Catch up only after the native
    // gesture has settled; a history reader keeps their paused state.
    if (!shouldRetainReadingBoundary()) {
      setMeasurementBoundary(null);
      rememberReadingPosition();
      maintainFollowedLiveTail();
      return;
    }
    restoreRetainedMeasurementBoundary();
    rememberReadingPosition();
    const point = captureHistoryBoundary();
    const request = historyRequestRef.current;
    if (point && (!controller?.isFollowing()
        || (request?.sid === sid
          && request.revision === historyRevision
          && request.viewId === resolvedHistoryViewId))) {
      setMeasurementBoundary({
        scope: scrollScope,
        sid,
        revision: historyRevision,
        viewId: resolvedHistoryViewId,
        turnId: point.anchorTurnId,
        anchorOffset: point.anchorOffset,
      });
    }
  };

  const [questionTarget, setQuestionTarget] = useState<{ turnId: string; key: string }>();
  const revealQuestion = (row: HTMLElement) => {
    setQuestionTarget(undefined);
    // First reveal the virtualized turn, then position the actual question
    // after its disclosure/detail has mounted. Never scroll an outer document.
    const el = scrollRef.current;
    if (!el || !el.contains(row)) return;
    pauseOutputFollow();
    navigationBoundaryRef.current = null;
    readingPositionRef.current = null;
    const bounds = row.getBoundingClientRect();
    const inset = Math.max(contentTopInset, (el.clientHeight - bounds.height) / 2);
    el.scrollTop += bounds.top - el.getBoundingClientRect().top - inset;
    virtualizer.scrollOffset = el.scrollTop;
    lastScrollTopRef.current = el.scrollTop;
    const turnId = row.closest<HTMLElement>("[data-turn-id]")?.dataset.turnId;
    const anchorOffset = turnId ? measureTurnOffset(turnId) : null;
    if (turnId && anchorOffset != null) {
      setMeasurementBoundary({ scope: scrollScope, sid, revision: historyRevision,
        viewId: resolvedHistoryViewId, turnId, anchorOffset });
    }
    if (controllerRef.current) syncScrollState(controllerRef.current.recordProgrammaticScroll(readScrollMetrics(el)));
    rememberReadingPosition();
    row.querySelector("summary")?.focus({ preventScroll: true });
  };
  useImperativeHandle(ref, () => ({
    prepareLayoutChange: () => {
      // An explicit dock/expand action ends a completed wheel gesture. Capture
      // the reading row before its width changes; otherwise the gesture's idle
      // timer can capture the reflowed DOM and replace the original anchor.
      // Active touch/selection/scrollbar interactions still own their viewport.
      if (touchYRef.current !== null || scrollbarDragIntentRef.current
          || scrollCoordinatorRef.current.isInteractionLocked()) return;
      if (wheelGestureTimerRef.current !== null) {
        window.clearTimeout(wheelGestureTimerRef.current);
        wheelGestureTimerRef.current = null;
      }
      wheelGestureActiveRef.current = false;
      wheelHistoryLoadGateRef.current.endGesture();
      settleUserScrollIntent();
    },
    revealTurn: (turnId, questionKey) => {
      const index = turns.findIndex(turn => turn.id === turnId);
      const el = scrollRef.current;
      if (index < 0 || !el || !controllerRef.current) return false;
      navigationVerticalTouchRef.current = false;
      touchMomentumActiveRef.current = false;
      discardMomentumOffset(el);
      markUserScrollIntent("history");
      cancelHistoryAnchor();
      readingPositionRef.current = null;
      const boundary = {
        scope: scrollScope, sid, revision: historyRevision, viewId: resolvedHistoryViewId,
        turnId, anchorOffset: contentTopInset,
      };
      navigationBoundaryRef.current = boundary;
      setMeasurementBoundary(boundary);
      pauseOutputFollow();
      applyingScrollCommandRef.current = true;
      try {
        virtualizer.scrollToIndex(index, { align: "start", behavior: "auto" });
      } finally {
        applyingScrollCommandRef.current = false;
      }
      // The browser can deliver the scroll event after React's paint. Render
      // the target range using the native offset written by this click.
      virtualizer.scrollOffset = el.scrollTop;
      lastScrollTopRef.current = el.scrollTop;
      syncScrollState(controllerRef.current.recordProgrammaticScroll(readScrollMetrics(el)));
      setQuestionTarget(questionKey ? { turnId, key: questionKey } : undefined);
      setPinnedTurnHighlight({ scope: scrollScope, id: turnId });
      return true;
    },
  }));
  // Mount the touch controller even before its marks arrive. Its normal
  // hint timer remembers a recent swipe without rendering a placeholder.
  // Touch overlays can appear immediately. Desktop reserves the gutter
  // early but waits for the destination rows before showing its markers.
  const navigationRowsReady = scopedPresentedHistory.completeArchive || turnNavigator?.retained;
  const presentedNavigator = turnNavigator
    // Keep the track and open preview mounted during the one-render handoff
    // between a verified alias revision and the rows already on screen.
    && (stageFirstHistory || scopedPresentedHistory.authorityScope === incomingHistoryPresentation.authorityScope
      || scopedPresentedHistory.navigationScope === turnNavigator.scopeKey)
    && (navigationRowsReady
      || (typeof window !== "undefined" && window.matchMedia(TOUCH_RAIL).matches)) ? turnNavigator : undefined;

  useLayoutEffect(() => {
    const pending = pendingRailJumpRef.current;
    if (!pending) return;
    if (pending.key !== presentedNavigator?.scopeKey) {
      pendingRailJumpRef.current = null;
    } else if (navigationRowsReady) {
      const mark = presentedNavigator.marks.find(mark => mark.id === pending.id);
      if (mark && !turnIndexes.has(mark.id) && presentedNavigator.retained) return;
      pendingRailJumpRef.current = null;
      if (mark && turnIndexes.has(mark.id)) presentedNavigator.onJump(mark);
    }
  }, [presentedNavigator, navigationRowsReady, turnIndexes]);

  const [pinnedTurnHighlight, setPinnedTurnHighlight] = useState<{ scope: string; id: string } | null>(null);
  useEffect(() => {
    if (!pinnedTurnHighlight) return;
    // An old callback may already be queued as another jump commits,
    // including when the reader jumps back to the very same turn.
    const timer = window.setTimeout(() => {
      setPinnedTurnHighlight(current => current === pinnedTurnHighlight ? null : current);
    }, 1800);
    return () => window.clearTimeout(timer);
  }, [pinnedTurnHighlight]);

  const archiveWaiting = () => pendingHistoryPresentationRef.current?.completeArchive
    && !presentedHistoryRef.current.completeArchive;
  const scheduleViewportSettle = () => {
    if (userScrollIntentTimerRef.current !== null) {
      window.clearTimeout(userScrollIntentTimerRef.current);
    }
    const timer = window.setTimeout(() => {
      const installingArchive = archiveWaiting();
      if (!installingArchive && !(touchMomentumActiveRef.current && momentumRef.current.offset)) {
        settleUserScrollIntent();
        return;
      }
      // The rail can already be visible. Keep the existing rows through a
      // full quiet paint before switching their native coordinate system.
      const top = scrollRef.current?.scrollTop;
      let frames = installingArchive ? 2 : 1;
      const confirm = () => {
        if (userScrollIntentTimerRef.current !== timer) return;
        if (scrollRef.current?.scrollTop !== top) scheduleViewportSettle();
        else if (--frames) window.requestAnimationFrame(confirm);
        else settleUserScrollIntent();
      };
      window.requestAnimationFrame(confirm);
    }, USER_SCROLL_INTENT_IDLE_MS);
    userScrollIntentTimerRef.current = timer;
  };

  const markUserScrollIntent = (direction: UserScrollDirection) => {
    pendingRailJumpRef.current = null;
    // Hand off the still-visible tail before releasing its translation.
    // Wheel, keyboard and touch all continue in the same coordinate space.
    const el = scrollRef.current;
    if (el && clearArchiveOffsetRef.current) {
      const target = el.scrollHeight - el.clientHeight;
      clearArchiveOffsetRef.current();
      if (target > el.scrollTop + 1) {
        deferredScrollRef.current = { target, priorTop: null };
        lastScrollTopRef.current = el.scrollTop;
        setMomentumOffset(el, target - el.scrollTop);
      }
    }
    imeTailUntilRef.current = 0;
    restoreNativeScrollRef.current?.();
    explicitLatestRef.current = null;
    pendingReadingRestoreRef.current = undefined;
    if (navigationBoundaryRef.current !== null) {
      navigationBoundaryRef.current = null;
      setMeasurementBoundary(null);
    }
    const reveal = historyRevealRef.current;
    if (reveal) {
      historyRevealRef.current = null;
      if (reveal.position) setMeasurementBoundary(reveal.position);
    }
    // A real wheel/touch/key/pointer action transfers ownership back to the
    // reader. Late detail responses and ResizeObserver callbacks must not pull
    // the viewport back to the edge captured before that gesture. Keep the
    // prior measurement boundary until the first real scroll replaces it:
    // clearing it here leaves a gap in which a delayed row measurement can
    // move a viewport that the reader has already stopped.
    releaseTextSelectionViewportAnchor();
    cancelDetailAnchorFnRef.current?.();
    userScrollIntentRef.current = true;
    userScrollDirectionRef.current = direction;
    if (el && direction === "latest" && momentumRef.current.offset > 0
        && !momentumRef.current.limited && isIOS()) {
      setMomentumOffset(el, momentumRef.current.offset, true);
    }
    scheduleViewportSettle();
  };
  selectionScrollIntentFnRef.current = () => markUserScrollIntent("unknown");

  const leaveHistoryBrowse = useCallback((): boolean => {
    if (!browseMode || !onReturnLatest) return false;
    const requestActivityKey = historyRequestRef.current?.activityKey;
    scrollbarDragIntentRef.current = null;
    manualLatestIntentRef.current = null;
    cancelDetailAnchorFnRef.current?.();
    cancelHistoryAnchor();
    historyRequestRef.current = null;
    clearHistoryRequestTimeout();
    completeHistoryPageActivity(requestActivityKey);
    completeHistoryLoadGates();
    setMeasurementBoundary(null);
    onReturnLatest();
    return true;
  }, [
    browseMode, cancelHistoryAnchor, clearHistoryRequestTimeout,
    completeHistoryLoadGates, completeHistoryPageActivity, onReturnLatest,
  ]);

  const inProcessViewport = (target: EventTarget | null) =>
    grouped && target instanceof Element && target.closest(".claude-process-viewport:not([data-full])");

  const onThreadPointerDown = (event: PointerEvent<HTMLDivElement>) => {
    if (event.pointerType !== "touch") recentArchiveScrollRef.current = null;
    // Touchstart takes over the uncommitted archive shift. Pointerdown can
    // precede it and must not clear the only visible tail first.
    if (event.pointerType === "touch" && clearArchiveOffsetRef.current) return;
    // Pointer events run before touchstart. Let the process gesture decide
    // whether the thread will actually scroll before suspending follow.
    if (event.pointerType !== "touch" || !inProcessViewport(event.target)) markUserScrollIntent("unknown");
    scrollbarDragIntentRef.current = null;
    if (event.pointerType !== "mouse" || event.button !== 0
        || !event.isPrimary) {
      textSelectionCandidateRef.current = null;
      return;
    }
    const thread = event.currentTarget;
    const rect = thread.getBoundingClientRect();
    const paintedScrollbarWidth = Math.max(
      thread.offsetWidth - thread.clientWidth,
      SCROLLBAR_POINTER_GUTTER_PX,
    );
    const ownsVerticalScrollbar = event.target === thread
      && thread.scrollHeight > thread.clientHeight + 0.5
      && event.clientX >= rect.right - paintedScrollbarWidth
      && event.clientX <= rect.right;
    if (ownsVerticalScrollbar) {
      scrollbarDragIntentRef.current = {
        scope: scrollScope,
        pointerId: event.pointerId,
      };
      textSelectionCandidateRef.current = null;
      return;
    }
    if (textSelectionRef.current) clearTextSelection();
    const target = event.target instanceof Element ? event.target : null;
    const turn = target?.closest<HTMLElement>("[data-turn-id]");
    if (!target || !turn || target.closest(TEXT_SELECTION_EXCLUDED_SELECTOR)) {
      textSelectionCandidateRef.current = null;
      return;
    }
    textSelectionCandidateRef.current = {
      scope: scrollScope,
      pointerId: event.pointerId,
    };
  };

  // Resolve the coordinate system in capture, before the virtualizer's
  // native scroll listener can replace the visible rows with a distant range.
  const onScrollCapture = (event: UIEvent<HTMLDivElement>) => {
    const el = event.currentTarget;
    const controller = controllerRef.current;
    if (event.target !== el || !visibleRef.current || !controller) return;
    let deferred = deferredScrollRef.current;
    let shift = momentumRef.current.offset;
    const archive = recentArchiveScrollRef.current;
    // Resolve a change of origin before considering an ordinary rebound.
    // The size of an archive prepend isn't distance travelled by the finger.
    if (archive && !deferred && !shift && !clearArchiveOffsetRef.current) {
      const now = performance.now();
      if (now >= archive.expires) recentArchiveScrollRef.current = null;
      else deferred = pendingArchiveScroll(archive, lastScrollTopRef.current, el.scrollTop, el.clientHeight, now);
      if (deferred && !userScrollIntentRef.current) {
        // The previous fling resumed without a new touchstart. Keep its
        // residual offset in layout until the same idle transfer as a pan.
        touchMomentumActiveRef.current = true;
        markUserScrollIntent("unknown");
      }
    }
    const rebound = !deferred && touchReboundDistance(el);
    if (rebound) {
      // Keep the old offset out of the virtualizer before it swaps rows.
      setMomentumOffset(el, rebound);
      return;
    }
    if (deferred) {
      const previous = lastScrollTopRef.current;
      const { baseline, pending } = reconcileScrollWrite(deferred, previous, el.scrollTop, userScrollIntentRef.current);
      deferredScrollRef.current = pending;
      if (baseline !== previous) {
        shift += previous - baseline;
        lastScrollTopRef.current = baseline;
        controller.recordProgrammaticScroll({ ...readScrollMetrics(el), scrollTop: baseline });
      }
    }
    if (shift !== momentumRef.current.offset || (shift > 0 && !momentumRef.current.limited)) {
      setMomentumOffset(el, shift, isIOS() && userScrollDirectionRef.current === "latest");
    }
  };

  const onScroll = () => {
    if (!visibleRef.current) return;
    const el = scrollRef.current;
    const controller = controllerRef.current;
    if (!el || !controller) return;
    if (imeTailUntilRef.current > performance.now() && !applyingScrollCommandRef.current
        && canFollowLiveTail() && !touchMomentumActiveRef.current && !deferredScrollRef.current
        && !momentumRef.current.offset && !pendingRailJumpRef.current
        && measureBottom(readScrollMetrics(el)).distance > 1) {
      // Only reset a displaced native layer, once. A real touch/wheel/key
      // clears this lease synchronously, including during these two paints.
      imeTailUntilRef.current = 0;
      pauseNativeScroll(el, () => maintainFollowedLiveTail("momentum"));
      maintainFollowedLiveTail("momentum");
      return;
    }
    const latest = explicitLatestRef.current;
    // This displacement has already been absorbed in capture. In particular
    // it must not reverse the fling's direction before touch settlement.
    if (latest?.source === "touch" && !momentumRef.current.limited && momentumRef.current.offset > 0
        && (touchMomentumActiveRef.current || !latest.pendingOffset)
        && Math.abs(latest.target - el.scrollTop - momentumRef.current.offset) < 0.5) return;
    if (latest && controller.isFollowing() && canFollowLiveTail() && !applyingScrollCommandRef.current) {
      const metrics = readScrollMetrics(el);
      const bottom = measureBottom(metrics);
      if (latest.pendingOffset && !bottom.atBottom) {
        // A batch of late offsets can arrive after native scrolling resumes.
        // Correct the first one immediately and settle once at gesture idle.
        // Neither subsequent scrolls nor our own writes may re-arm the timer.
        if (!restoreNativeScrollRef.current) {
          latest.pendingOffset = false;
          userScrollIntentTimerRef.current = window.setTimeout(() => {
            userScrollIntentTimerRef.current = null;
            if (explicitLatestRef.current === latest) maintainFollowedLiveTail("momentum");
          }, USER_SCROLL_INTENT_IDLE_MS);
        }
        maintainFollowedLiveTail("momentum");
        return;
      }
    }
    restoreRetainedMeasurementBoundary();
    const metrics = readScrollMetrics(el);
    const movingTowardHistory = metrics.scrollTop < lastScrollTopRef.current - 0.5;
    const movingTowardLatest = metrics.scrollTop > lastScrollTopRef.current + 0.5;
    const movementDirection: UserScrollDirection | null = movingTowardHistory
      ? "history" : movingTowardLatest ? "latest" : null;
    const intendedDirection = userScrollDirectionRef.current;
    const textSelectionDragging =
      textSelectionRef.current?.scope === scrollScope
      && textSelectionRef.current.dragging;
    const currentHistoryAnchor = historyAnchorRef.current.current();
    const touchOwnsHistoryAnchor = currentHistoryAnchor != null
      && touchHistoryGenerationRef.current === currentHistoryAnchor.generation;
    const postTouchMomentum = movementDirection !== null
      && userScrollIntentRef.current
      && touchYRef.current === null
      && touchMomentumActiveRef.current;
    // After an automatic prepend has landed, the anchor correction above
    // leaves the native scroll delta. A confirmed pan can continue scrolling
    // after virtualization removes its touch target and stops bubbling moves.
    const automaticTouchScroll = keyedPrependResponseReady
      && currentHistoryAnchor?.phase === "applied"
      && currentHistoryAnchor.generation === automaticHistoryGeneration.current
      && touchOriginRef.current?.intent === "vertical";
    const explicitTransactionMovement = keyedPrependResponseReady
      && currentHistoryAnchor?.phase === "applied"
      && intendedDirection !== null
      && intendedDirection !== "unknown"
      // Mobile WebKit can deliver the scroll that reached the paging edge
      // only after the response has already rendered. For a touch-owned page,
      // only a touchmove observed after the request captured its transaction
      // boundary may replace the original retained row. clearTouch
      // synchronously captures that explicit move before clearing this marker.
      && (!touchOwnsHistoryAnchor
        || (touchTransactionBoundaryRef.current?.generation
            === currentHistoryAnchor.generation
          && touchTransactionBoundaryRef.current.movedAfterCapture));
    const verifiedTouchMovement = !touchOwnsHistoryAnchor
      || currentHistoryAnchor?.phase === "applied"
      || touchTransactionBoundaryRef.current?.movedAfterCapture === true;
    // A shrinking scroll range can move scrollTop backward during a touch
    // while the viewport is still at the physical bottom.
    // A closing inline detail can shrink the range before its animation-frame
    // callback resumes follow. A clamp at the physical tail is not a pan.
    const clampedAtBottom = movingTowardHistory && !textSelectionDragging
      && ((controller.isFollowing() && measureBottom(metrics).atBottom)
        || (readingStepRef.current !== null && isAtLatestEdge(metrics)));
    // A returning rubber band is still moving even though it isn't a pan
    // toward history. Don't change the native range under that animation.
    if (clampedAtBottom && postTouchMomentum && momentumRef.current.limited) scheduleViewportSettle();
    const userDrivenScroll = movementDirection !== null && !clampedAtBottom && (
      textSelectionDragging
      || postTouchMomentum
      || automaticTouchScroll
      || (userScrollIntentRef.current
        && (intendedDirection === "unknown"
          || intendedDirection === movementDirection)
        && verifiedTouchMovement
        && (!keyedPrependResponseReady || explicitTransactionMovement))
    );
    if (userDrivenScroll && !textSelectionDragging && !applyingScrollCommandRef.current
        && (wheelGestureActiveRef.current || (navigationVerticalTouchRef.current
          && (touchOriginRef.current?.intent === "vertical" || postTouchMomentum)))) {
      turnNavigatorRef.current?.showScrollHint();
    }
    const userBoundary = userDrivenScroll ? captureHistoryBoundary() : null;
    if (userDrivenScroll && (postTouchMomentum || automaticTouchScroll || intendedDirection)) {
      markUserScrollIntent(postTouchMomentum || automaticTouchScroll
        ? movementDirection! : intendedDirection!);
    }
    if (userDrivenScroll && currentHistoryAnchor) {
      if (currentHistoryAnchor.phase === "applied") {
        if (userBoundary) historyAnchorRef.current.rebase(
          currentHistoryAnchor.generation,
          userBoundary,
        );
      } else if (historyRequestRef.current?.automatic || postTouchMomentum) {
        if (userBoundary) historyAnchorRef.current.rebasePending(
          currentHistoryAnchor.generation,
          userBoundary,
        );
      } else if (touchOwnsHistoryAnchor
          && touchTransactionBoundaryRef.current?.movedAfterCapture) {
        if (userBoundary) historyAnchorRef.current.rebasePending(
          currentHistoryAnchor.generation,
          userBoundary,
        );
      } else {
        const stillAtRequestedEdge = currentHistoryAnchor.direction === "newer"
          ? isAtLatestEdge(metrics) : isAtHistoryEdge(metrics);
        historyAnchorRef.current.observeUserScroll(stillAtRequestedEdge);
        if (!historyAnchorRef.current.current()) {
          setActiveHistoryGeneration(null);
          completeHistoryLoadGates();
        }
      }
    }
    if (userDrivenScroll && movingTowardHistory) {
      if (touchYRef.current !== null) {
        touchTailDistanceRef.current = Math.max(touchTailDistanceRef.current,
          visibleBottom(metrics, momentumRef.current).distance);
      }
      readingStepRef.current = null;
      manualLatestIntentRef.current = null;
    }
    const scrollbarReachedBrowseTail = browseMode
      && !!onReturnLatest
      && scrollbarDragIntentRef.current?.scope === scrollScope
      && movingTowardLatest
      && isAtLatestEdge(metrics);
    if (scrollbarReachedBrowseTail) {
      lastScrollTopRef.current = metrics.scrollTop;
      leaveHistoryBrowse();
      return;
    }
    const reachedBrowseTail = browseMode
      && !!onReturnLatest
      && movingTowardLatest
      && !textSelectionDragging
      && isAtLatestEdge(metrics)
      && userDrivenScroll;
    if (reachedBrowseTail) {
      if (userDrivenScroll) manualLatestIntentRef.current = scrollScope;
      if (!hasNewer
          && !historyRequestRef.current
          && !historyAnchorRef.current.current()) {
        lastScrollTopRef.current = metrics.scrollTop;
        leaveHistoryBrowse();
        return;
      }
    }
    lastScrollTopRef.current = metrics.scrollTop;
    const nextScrollState = userDrivenScroll
      ? controller.observeScroll(
        metrics, !browseMode && !textSelectionDragging,
      )
      : controller.recordProgrammaticScroll(metrics);
    // Momentum can reach the physical edge before the quiet timer fires.
    if (postTouchMomentum && movingTowardLatest && nextScrollState.atBottom
        && hasOpenTail && isIOS() && canFollowLiveTail("touch")) {
      rememberLatestTarget(el, "touch");
    }
    if (!shouldRetainReadingBoundary()) {
      setMeasurementBoundary(null);
    } else if (userBoundary && !textSelectionDragging) {
      setMeasurementBoundary({
        scope: scrollScope,
        sid,
        revision: historyRevision,
        viewId: resolvedHistoryViewId,
        turnId: userBoundary.anchorTurnId,
        anchorOffset: userBoundary.anchorOffset,
      });
    }
    syncScrollState(nextScrollState);
    rememberReadingPosition();
    if (!textSelectionDragging) {
      maybeAutoLoadOlder(
        movingTowardHistory && userDrivenScroll,
        touchYRef.current != null ? "touch"
          : wheelGestureActiveRef.current ? "wheel" : "other",
      );
      maybeAutoLoadNewer(
        movingTowardLatest && userDrivenScroll,
        touchYRef.current != null ? "touch"
          : wheelGestureActiveRef.current ? "wheel" : "other",
      );
    }
  };

  useEffect(() => {
    const intentScope = manualLatestIntentRef.current;
    if (!visible) return;
    if (!browseMode || intentScope !== scrollScope) {
      manualLatestIntentRef.current = null;
      return;
    }
    // The final cached-newer response clears its keyed request/anchor in the
    // preceding layout effects. If the user's gesture already left the DOM at
    // the real bottom, complete the same action as the explicit button.
    if (hasNewer || historyRequestRef.current
        || historyAnchorRef.current.current()) return;
    const el = scrollRef.current;
    if (!el || !isAtLatestEdge(readScrollMetrics(el))
        || textSelectionRef.current?.dragging) return;
    leaveHistoryBrowse();
  }, [
    activeHistoryGeneration, browseMode, hasNewer, historyWindowEpoch,
    leaveHistoryBrowse, scrollScope, turns, visible,
  ]);

  // Restore the full range at a constrained edge before native input picks
  // its starting point. Elsewhere a pending archive write still owns the pan.
  const settleBeforeInput = (el: HTMLDivElement, touch = false) => {
    const shift = momentumRef.current;
    const pending = deferredScrollRef.current;
    if ((shift.limited && measureBottom(readScrollMetrics(el)).atBottom)
        || (touch ? pending?.priorTop !== null
          : explicitLatestRef.current?.source === "touch" && shift.offset && !pending)) {
      settleMomentumOffset();
    }
  };

  const onWheel = (event: WheelEvent<HTMLDivElement>) => {
    if (Math.abs(event.deltaY) <= 0.5) return;
    if (grouped && scrollsWithinActivity(event.target, event.deltaY)) return;
    settleBeforeInput(event.currentTarget);
    // A wheel gesture can select the browser's native scroll target while
    // keyboard events still go to body. Establish the same explicit target,
    // but never steal focus from the composer or another active control.
    const ownerDocument = event.currentTarget.ownerDocument;
    if (ownerDocument.activeElement === ownerDocument.body
        || ownerDocument.activeElement === ownerDocument.documentElement) {
      event.currentTarget.focus({ preventScroll: true });
    }
    beginHistoryViewportLease();
    const direction: HistoryPageDirection =
      event.deltaY < 0 ? "older" : "newer";
    markUserScrollIntent(direction === "older" ? "history" : "latest");
    const anchor = historyAnchorRef.current.current();
    if (anchor?.direction && anchor.direction !== direction
        && (anchor.phase === "pending" || anchor.phase === "rendering")) {
      cancelHistoryAnchor(anchor.generation);
      completeHistoryLoadGates();
    }
    if (event.deltaY < 0 || browseMode) {
      pauseOutputFollow();
    }
    restoreRetainedMeasurementBoundary();
    rememberReadingPosition();
    if (!wheelGestureActiveRef.current) {
      wheelGestureActiveRef.current = true;
      wheelHistoryLoadGateRef.current.beginGesture();
    }
    if (wheelGestureTimerRef.current !== null) {
      window.clearTimeout(wheelGestureTimerRef.current);
    }
    wheelGestureTimerRef.current = window.setTimeout(() => {
      wheelGestureTimerRef.current = null;
      wheelGestureActiveRef.current = false;
      wheelHistoryLoadGateRef.current.endGesture();
      // A trackpad can still send native offsets after its last wheel event.
      // Leave the pending archive to the scroll-idle and quiet-frame check.
      if (archiveWaiting() && userScrollIntentTimerRef.current !== null) return;
      // Wheel-idle is a stronger terminal signal than the generic intent
      // debounce. Publish the final resting row now so late measurements do
      // not fall into the remaining debounce window.
      settleUserScrollIntent();
      const current = historyAnchorRef.current.current();
      if (current?.phase === "applied") {
        scheduleHistoryAnchorRelease(current.generation);
      }
    }, WHEEL_GESTURE_IDLE_MS);
    const el = scrollRef.current;
    if (el) {
      const metrics = readScrollMetrics(el);
      if (direction === "older" && isAtHistoryEdge(metrics)) {
        maybeAutoLoadOlder(true, "wheel");
      } else if (direction === "newer" && isAtLatestEdge(metrics)) {
        maybeAutoLoadNewer(true, "wheel");
      }
    }
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.defaultPrevented) return;
    const target = event.target instanceof HTMLElement ? event.target : null;
    if (target?.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])')) return;
    // Space activates controls inside the transcript; it only scrolls when
    // focus belongs to the reading surface itself.
    if (event.key === " " && target?.closest("button, a, summary, [role=button]")) return;
    const towardHistory = ["ArrowUp", "PageUp", "Home"].includes(event.key)
      || (event.key === " " && event.shiftKey);
    const towardLatest = ["ArrowDown", "PageDown", "End", " "].includes(event.key);
    if (!towardHistory && !towardLatest) return;
    if (grouped && scrollsWithinActivity(target, towardHistory ? -1 : 1)) return;
    settleBeforeInput(event.currentTarget);
    recentArchiveScrollRef.current = null;
    // As with wheel/touch, keep incoming rows pending until native scrolling
    // settles. Otherwise End/ArrowDown can chase a bottom that moves each delta.
    beginHistoryViewportLease();
    // Native keyboard scrolling can update scrollTop before React receives the
    // preceding scroll event (and browsers may coalesce that event with the
    // next key's movement). Use the physical position at this input boundary
    // as the baseline so End -> Home still registers as historyward movement.
    const el = scrollRef.current;
    if (el) lastScrollTopRef.current = el.scrollTop;
    if (towardHistory) {
      markUserScrollIntent("history");
      pauseOutputFollow();
    } else {
      markUserScrollIntent("latest");
      if (event.key === "End" && target === el && !event.shiftKey && !browseMode) {
        // End explicitly selects the live tail. Native smooth scrolling may
        // retain an obsolete target if a queued delta commits in this frame.
        event.preventDefault();
        returnToLatest();
      }
    }
  };

  const beginThreadTouch = (event: TouchEvent<HTMLDivElement>, touch = event.touches[0]) => {
    clearTouchEndListener();
    navigationVerticalTouchRef.current = false;
    const interruptedPage = touchMomentumActiveRef.current && isIOS()
      ? pendingHistoryPresentationRef.current : null;
    touchMomentumActiveRef.current = false;
    settleBeforeInput(event.currentTarget, true);
    beginHistoryViewportLease();
    markUserScrollIntent("unknown");
    touchTailDistanceRef.current = visibleBottom(readScrollMetrics(event.currentTarget), momentumRef.current).distance;
    if (interruptedPage) presentAutomaticPrepend(interruptedPage);
    historyLoadGateRef.current.beginGesture();
    // The retained page may outlive the finger that requested it. Its
    // capture marker must not filter scroll events from the next gesture.
    touchHistoryGenerationRef.current = null;
    touchTransactionBoundaryRef.current = null;
    touchEventClockOffsetRef.current =
      window.performance.now() - event.timeStamp;
    touchYRef.current = touch?.clientY ?? null;
    touchOriginRef.current = touch
      ? { x: touch.clientX, y: touch.clientY, intent: "pending" } : null;
    const target = touch?.target;
    const viewport = event.currentTarget;
    if (target instanceof Node && target !== viewport) {
      // A touch still ends on its original DOM target after a row unmounts,
      // so the delegated handler on the thread may never release the lease.
      const listener = new AbortController();
      const finishDetachedTouch = (nativeEvent: Event) => {
        if (nativeEvent instanceof globalThis.TouchEvent && !viewport.contains(target)
            && Array.from(nativeEvent.changedTouches).some(end => end.identifier === touch.identifier)) {
          detachedTouchEndRef.current?.(nativeEvent);
        }
      };
      touchEndListenerRef.current = listener;
      target.addEventListener("touchend", finishDetachedTouch, { passive: true, signal: listener.signal });
      target.addEventListener("touchcancel", finishDetachedTouch, { passive: true, signal: listener.signal });
    }
  };

  const onTouchStart = (event: TouchEvent<HTMLDivElement>) => {
    processTouchRef.current = null;
    if (event.touches.length === 1 && inProcessViewport(event.target)) {
      // Even a short process may already sit at the very end of the chat.
      // Wait for the direction before taking ownership of the outer scroll.
      processTouchRef.current = event.touches[0];
      return;
    }
    if (grouped && scrollsWithinActivity(event.target, 0)) return;
    beginThreadTouch(event);
  };

  const onTouchMove = (event: TouchEvent<HTMLDivElement>) => {
    const start = processTouchRef.current;
    if (start) {
      const touch = event.touches[0];
      const intent = event.touches.length === 1 && !event.defaultPrevented
        ? sidebarDragIntent(touch.clientX - start.clientX, touch.clientY - start.clientY) : null;
      if (intent === "pending") return;
      processTouchRef.current = null;
      if (intent !== "vertical") return;
      const delta = start.clientY - touch.clientY;
      if (scrollsWithinActivity(event.target, delta)) return;
      // Pushing past both tails has nowhere to scroll. A thread touch here
      // would freeze live measurements and snap back on momentum settle.
      // A previous fling may already be at the edge but still awaiting idle.
      if (delta > 0 && !hasNewer && canFollowLiveTail("touch")
          && isAtLatestEdge(readScrollMetrics(event.currentTarget))) {
        processTouchRef.current = touch; // A reversal can still scroll back.
        return;
      }
      beginThreadTouch(event, start);
    }
    const origin = touchOriginRef.current;
    if (event.touches.length !== 1 || origin?.intent === "sidebar") return;
    const touch = event.touches[0];
    const intent = origin?.intent === "pending"
      ? sidebarDragIntent(touch.clientX - origin.x, touch.clientY - origin.y) : "vertical";
    if (origin && intent === "horizontal" && historyViewportLeaseRef.current
        && sidebarShellRef.current?.dataset.sidebarMotion === "dragging"
        && !wheelGestureActiveRef.current && !scrollbarDragIntentRef.current
        && !historyRequestRef.current && !historyAnchorRef.current.current()
        && sameLiveHistoryWindow(presentedHistoryRef.current, latestHistoryPresentationRef.current)) {
      // Hand the provisional touch lease to the drawer's bounded batching
      // once it claims the gesture. Its batches can now keep the tail pinned.
      origin.intent = "sidebar";
      touchYRef.current = null;
      userScrollIntentRef.current = false;
      userScrollDirectionRef.current = null;
      if (userScrollIntentTimerRef.current !== null) {
        window.clearTimeout(userScrollIntentTimerRef.current);
        userScrollIntentTimerRef.current = null;
      }
      flushHistoryViewportLease();
      return;
    }
    // The shell's native listener claims sidebar navigation before React's
    // delegated listener runs. Do not read layout after it writes transforms,
    // cancel history transactions, or pause output for a horizontal swipe.
    if (event.defaultPrevented || intent !== "vertical") return;
    // Once a vertical pan wins, retain its history semantics on reversals.
    if (origin) origin.intent = "vertical";
    const currentY = event.touches[0]?.clientY;
    const previousY = touchYRef.current;
    if (currentY == null || previousY == null) return;
    if (currentY !== previousY) navigationVerticalTouchRef.current = true;
    // Publish the newest finger position before a paging request can
    // synchronously capture its transaction boundary.
    touchYRef.current = currentY;
    if (grouped && scrollsWithinActivity(event.target, previousY - currentY)) return;
    // Movement after the request captured its boundary means the reader has
    // left that row, in EITHER direction. Continuing toward history is the
    // ordinary way a reader walks back through a long conversation; testing
    // this only on the toward-latest reversal left that gesture restoring the
    // pre-page row on release and pinning the viewport for the whole settle
    // window. The event-order and displacement checks distinguish new movement
    // from delayed delivery of a touchmove that caused the request.
    const transactionBoundary = touchTransactionBoundaryRef.current;
    const transactionAnchor = historyAnchorRef.current.current();
    if (transactionAnchor
        && transactionBoundary?.generation === transactionAnchor.generation
        && event.timeStamp > transactionBoundary.captureEventTimestamp
        && Math.abs(currentY - transactionBoundary.baselineY) > 0.5) {
      transactionBoundary.movedAfterCapture = true;
    }
    // A finger moving down scrolls the viewport toward earlier messages.
    if (currentY > previousY) {
      markUserScrollIntent("history");
      pauseOutputFollow();
      const anchor = historyAnchorRef.current.current();
      if (anchor?.direction === "newer"
          && (anchor.phase === "pending" || anchor.phase === "rendering")
          && touchHistoryGenerationRef.current !== anchor.generation) {
        cancelHistoryAnchor(anchor.generation);
        completeHistoryLoadGates();
      }
      const el = scrollRef.current;
      if (el && isAtHistoryEdge(readScrollMetrics(el))) {
        maybeAutoLoadOlder(true, "touch");
      }
    } else if (currentY < previousY) {
      markUserScrollIntent("latest");
      const anchor = historyAnchorRef.current.current();
      if (anchor?.direction !== "newer"
          && (anchor?.phase === "pending" || anchor?.phase === "rendering")
          && touchHistoryGenerationRef.current !== anchor.generation) {
        cancelHistoryAnchor(anchor.generation);
        completeHistoryLoadGates();
      }
      const el = scrollRef.current;
      if (el && isAtLatestEdge(readScrollMetrics(el))) {
        maybeAutoLoadNewer(true, "touch");
      }
    }
  };

  const rebaseTouchHistoryAnchor = () => {
    const anchor = historyAnchorRef.current.current();
    const point = anchor ? captureHistoryBoundary() : null;
    if (!anchor || !point) return;
    const rebased = anchor.phase === "applied"
      ? historyAnchorRef.current.rebase(anchor.generation, point)
      : anchor.phase === "pending"
        ? historyAnchorRef.current.rebasePending(anchor.generation, point)
        : false;
    if (!rebased) return;
    setMeasurementBoundary({
      scope: scrollScope,
      sid,
      revision: historyRevision,
      viewId: resolvedHistoryViewId,
      turnId: point.anchorTurnId,
      anchorOffset: point.anchorOffset,
    });
  };

  const clearTouch = (event: {
    changedTouches: ArrayLike<Pick<globalThis.Touch, "clientX" | "clientY">>;
    defaultPrevented: boolean;
  }) => {
    processTouchRef.current = null;
    clearTouchEndListener();
    const origin = touchOriginRef.current;
    if (!origin && touchYRef.current === null) return;
    const touch = event.changedTouches[0];
    // Chrome may make touchend non-cancelable after a pending first movement,
    // even for a CSS-reserved horizontal gesture. It still must not rebuild
    // history on the first release-animation frame.
    const navigationTouch = origin?.intent === "sidebar" || (origin?.intent === "pending" && (
      event.defaultPrevented || (touch
        && sidebarDragIntent(touch.clientX - origin.x, touch.clientY - origin.y) === "horizontal")
    ));
    // Mobile WebKit may defer React's scroll event until touchend. Capture the
    // DOM's already-moved reading row before clearing the touch lock, otherwise
    // the residual prepend correction can restore the pre-gesture row first.
    if (touchTransactionBoundaryRef.current?.movedAfterCapture) {
      rebaseTouchHistoryAnchor();
    }
    touchTransactionBoundaryRef.current = null;
    touchEventClockOffsetRef.current = null;
    touchYRef.current = null;
    touchOriginRef.current = null;
    historyLoadGateRef.current.endGesture();
    if (navigationTouch) {
      navigationVerticalTouchRef.current = false;
      touchMomentumActiveRef.current = false;
      userScrollIntentRef.current = false;
      userScrollDirectionRef.current = null;
      // Keep the staged presentation through the first release frame without
      // treating unrelated layout changes as vertical momentum.
      scheduleViewportSettle();
      return;
    }
    // touchend only releases the finger. Mobile WebKit can keep scrolling for
    // several native frames afterwards, so restart the complete idle window
    // here instead of inheriting a timer armed by the last touchmove. Every
    // subsequent momentum scroll extends this same lease in onScroll.
    touchMomentumActiveRef.current = true;
    markUserScrollIntent(userScrollDirectionRef.current ?? "unknown");
    const el = scrollRef.current;
    if (el && hasOpenTail && isIOS() && canFollowLiveTail("touch")
        && measureBottom(readScrollMetrics(el)).atBottom) {
      rememberLatestTarget(el, "touch");
    }
    // A page can finish while the finger is still down. Re-render after the
    // native touch ends so the retained history transaction can correct and
    // release its exact reading boundary without fighting the gesture.
    setScrollPolicyEpoch((value) => value + 1);
    const anchor = historyAnchorRef.current.current();
    if (anchor?.phase === "applied") {
      scheduleHistoryAnchorRelease(anchor.generation);
    }
  };
  detachedTouchEndRef.current = clearTouch;

  const returnToLatest = () => {
    const el = scrollRef.current;
    const controller = controllerRef.current;
    if (!el || !controller) return;
    discardMomentumOffset(el);
    restoreNativeScrollRef.current?.();
    if (touchMomentumActiveRef.current || touchOriginRef.current?.intent === "vertical") {
      pauseNativeScroll(el, () => maintainFollowedLiveTail("momentum"));
    }
    rememberLatestTarget(el, "jump");
    readingStepRef.current = null;
    pendingRailJumpRef.current = null;
    clearScrollGesture();
    scrollbarDragIntentRef.current = null;
    manualLatestIntentRef.current = null;
    deferredOlderIntentRef.current = null;
    pendingReadingRestoreRef.current = undefined;
    readingPositionRef.current = null;
    navigationBoundaryRef.current = null;
    retainedMeasurementBoundaryRef.current = null;
    clearTextSelection();
    if (leaveHistoryBrowse()) return;
    const requestActivityKey = historyRequestRef.current?.activityKey;
    cancelDetailAnchorFnRef.current?.();
    cancelHistoryAnchor();
    historyRequestRef.current = null;
    clearHistoryRequestTimeout();
    completeHistoryPageActivity(requestActivityKey);
    completeHistoryLoadGates();
    setMeasurementBoundary(null);
    syncScrollState(controller.resume(readScrollMetrics(el)));
    if (scopedPresentedHistory.completeArchive) onReturnLatest?.();
    flushHistoryViewportLease();
    applyScrollCommand(scrollCoordinatorRef.current.reset());
    virtualizer.scrollOffset = el.scrollTop;
  };

  const beginProcessInteraction = useCallback((): number => {
    readingPositionRef.current = null;
    const el = scrollRef.current;
    const resumeAtBottom = !!el
      && (controllerRef.current?.isFollowing() ?? false)
      && measureBottom(readScrollMetrics(el)).atBottom;
    const token = scrollCoordinatorRef.current.beginInteraction(resumeAtBottom);
    setScrollPolicyEpoch((value) => value + 1);
    return token;
  }, []);

  const endProcessInteraction = useCallback((
    token: number,
    followOutput?: boolean,
  ): void => {
    const command = scrollCoordinatorRef.current.endInteraction(
      token,
      followOutput ?? (controllerRef.current?.isFollowing() ?? false),
    );
    setScrollPolicyEpoch((value) => value + 1);
    if (command) {
      window.requestAnimationFrame(() => {
        if (canFollowLiveTail()) applyScrollCommand(command);
      });
    }
  }, [applyScrollCommand, canFollowLiveTail]);

  const disposeDetailResources = useCallback((
    transaction: DetailAnchorTransaction,
  ): void => {
    if (transaction.requestTimer !== null) {
      window.clearTimeout(transaction.requestTimer);
      transaction.requestTimer = null;
    }
    if (transaction.quietTimer !== null) {
      window.clearTimeout(transaction.quietTimer);
      transaction.quietTimer = null;
    }
    if (transaction.maxSettleTimer !== null) {
      window.clearTimeout(transaction.maxSettleTimer);
      transaction.maxSettleTimer = null;
    }
    if (transaction.firstFrame !== null) {
      window.cancelAnimationFrame(transaction.firstFrame);
      transaction.firstFrame = null;
    }
    if (transaction.secondFrame !== null) {
      window.cancelAnimationFrame(transaction.secondFrame);
      transaction.secondFrame = null;
    }
    transaction.observer?.disconnect();
    transaction.observer = null;
    transaction.observedNode = null;
  }, []);

  const releaseDetailAnchor = useCallback((
    releaseInteraction = true,
  ): void => {
    const transaction = detailAnchorRef.current;
    if (!transaction) return;
    detailAnchorRef.current = null;
    disposeDetailResources(transaction);
    if (releaseInteraction) {
      endProcessInteraction(transaction.token);
    }
  }, [disposeDetailResources, endProcessInteraction]);
  cancelDetailAnchorFnRef.current = releaseDetailAnchor;

  const scheduleDetailCorrection = useCallback((
    transaction: DetailAnchorTransaction,
  ): void => {
    if (detailAnchorRef.current !== transaction) return;
    if (transaction.quietTimer !== null) {
      window.clearTimeout(transaction.quietTimer);
      transaction.quietTimer = null;
    }
    if (transaction.firstFrame !== null
        || transaction.secondFrame !== null) return;
    transaction.firstFrame = window.requestAnimationFrame(() => {
      transaction.firstFrame = null;
      if (detailAnchorRef.current !== transaction) return;
      transaction.secondFrame = window.requestAnimationFrame(() => {
        transaction.secondFrame = null;
        if (detailAnchorRef.current !== transaction) return;
        if (userScrollIntentRef.current || touchYRef.current !== null) {
          releaseDetailAnchor();
          return;
        }
        const el = scrollRef.current;
        const currentOffset = measureDetailEdge(
          transaction.turnId, transaction.edge, transaction.processKey,
        );
        if (el && currentOffset != null) {
          const delta = currentOffset - transaction.anchorOffset;
          if (Math.abs(delta) > 0.5) {
            applyScrollCommand(
              scrollCoordinatorRef.current.requestInteractionOffset(
                transaction.token,
                el.scrollTop + delta,
              ),
            );
          }
        }
        if (transaction.responseSettled) {
          transaction.quietTimer = window.setTimeout(() => {
            transaction.quietTimer = null;
            if (detailAnchorRef.current === transaction) {
              releaseDetailAnchor();
            }
          }, DETAIL_ANCHOR_QUIET_MS);
        }
      });
    });
  }, [applyScrollCommand, measureDetailEdge, releaseDetailAnchor]);

  const requestProcessDetail = useCallback((
    turnId: string,
    before: string | null | undefined,
    direction: DetailPageDirection,
    autoLoad = false,
    processKey?: string,
  ): boolean => {
    if (!onLoadDetail) return false;
    const edge: DetailAnchorEdge = direction === "newer" ? "end" : "start";
    const anchorOffset = measureDetailEdge(turnId, edge, processKey);
    const turn = turns.find((candidate) => candidate.id === turnId);
    if (anchorOffset == null || !turn
        || !onLoadDetail(turnId, before, autoLoad)) {
      return false;
    }

    // The request has been accepted, so this is now an explicit reading
    // action. Freeze the exact process edge only after acceptance; rejected
    // clicks leave the previous follow intent untouched.
    pauseOutputFollow();
    const token = scrollCoordinatorRef.current.beginInteraction(false);
    const previous = detailAnchorRef.current;
    if (previous) {
      detailAnchorRef.current = null;
      disposeDetailResources(previous);
      // The new token already holds the viewport, so releasing the old token
      // cannot replay a pending bottom command between transactions.
      endProcessInteraction(previous.token);
    }
    const transaction: DetailAnchorTransaction = {
      scope: scrollScope,
      turnId,
      processKey,
      edge,
      anchorOffset,
      token,
      initialFingerprint: detailTurnFingerprint(turn),
      sawLoading: false,
      responseSettled: false,
      requestTimer: null,
      quietTimer: null,
      maxSettleTimer: null,
      firstFrame: null,
      secondFrame: null,
      observer: null,
      observedNode: null,
    };
    transaction.requestTimer = window.setTimeout(() => {
      if (detailAnchorRef.current === transaction) releaseDetailAnchor();
    }, HISTORY_DETAIL_REQUEST_TIMEOUT_MS + 1_000);
    detailAnchorRef.current = transaction;
    setScrollPolicyEpoch((value) => value + 1);
    return true;
  }, [
    disposeDetailResources, endProcessInteraction, measureDetailEdge,
    onLoadDetail, pauseOutputFollow, releaseDetailAnchor, scrollScope, turns,
  ]);

  useLayoutEffect(() => {
    const transaction = detailAnchorRef.current;
    if (!transaction || transaction.scope !== scrollScope) return;
    const turn = turns.find((candidate) => candidate.id === transaction.turnId);
    if (!turn) {
      releaseDetailAnchor();
      return;
    }
    if (turn.detailLoading) {
      transaction.sawLoading = true;
      transaction.responseSettled = false;
      if (transaction.quietTimer !== null) {
        window.clearTimeout(transaction.quietTimer);
        transaction.quietTimer = null;
      }
      if (transaction.maxSettleTimer !== null) {
        window.clearTimeout(transaction.maxSettleTimer);
        transaction.maxSettleTimer = null;
      }
      if (transaction.requestTimer !== null) {
        window.clearTimeout(transaction.requestTimer);
      }
      // Automatic "load the whole process" may span many bounded responses.
      // Each accepted next page refreshes this inactivity timeout.
      transaction.requestTimer = window.setTimeout(() => {
        if (detailAnchorRef.current === transaction) releaseDetailAnchor();
      }, HISTORY_DETAIL_REQUEST_TIMEOUT_MS + 1_000);
      return;
    }
    const fingerprint = detailTurnFingerprint(turn);
    if (!transaction.sawLoading
        && fingerprint === transaction.initialFingerprint) return;
    if (fingerprint === transaction.initialFingerprint) {
      // The correlated request ended without replacing the detail page.
      releaseDetailAnchor();
      return;
    }
    const followingOlderPage = !!turn.detailAutoLoad
      && !!turn.detailHasMore && !!turn.detailOldestCursor;
    if (!followingOlderPage && !transaction.responseSettled) {
      transaction.responseSettled = true;
      if (transaction.requestTimer !== null) {
        window.clearTimeout(transaction.requestTimer);
        transaction.requestTimer = null;
      }
      transaction.maxSettleTimer = window.setTimeout(() => {
        transaction.maxSettleTimer = null;
        if (detailAnchorRef.current === transaction) releaseDetailAnchor();
      }, DETAIL_ANCHOR_MAX_SETTLE_MS);
    }
    const turnNode = turnNodeRefs.current.get(transaction.turnId);
    const processNode = turnNode
      ? detailProcessNode(turnNode, transaction.processKey) : null;
    if (processNode && transaction.observedNode !== processNode) {
      transaction.observer?.disconnect();
      transaction.observedNode = processNode;
      if (typeof ResizeObserver !== "undefined") {
        transaction.observer = new ResizeObserver(() => {
          scheduleDetailCorrection(transaction);
        });
        transaction.observer.observe(processNode);
      }
    }
    // Run after both React layout and TanStack's animation-frame ResizeObserver
    // measurement. ResizeObserver refreshes a short quiet window for delayed
    // image/Markdown growth; a hard deadline guarantees eventual unpin.
    scheduleDetailCorrection(transaction);
  }, [
    releaseDetailAnchor, scheduleDetailCorrection, scrollScope, turns,
  ]);

  const [copiedId, setCopiedId] = useState<string | null>(null);
  const copyText = (id: string, text: string) => {
    navigator.clipboard?.writeText(text);
    setCopiedId(id);
    setTimeout(() => setCopiedId(null), 1500);
  };

  const renderTurnChanges = (t: Turn) => {
    const key = `${disclosureScope}\u0000changes:${t.clientMsgId ?? t.id}`;
    return <TurnChangesPanel key={key} turn={t} open={processDisclosure(key) ?? false}
      onToggle={() => {
        pauseOutputFollow();
        rememberProcessDisclosure(key, !(processDisclosure(key) ?? false));
      }} onOpenDiff={onOpenArchivedDiff} onOpenLegacyDiff={onOpenTurnDiff}
      onLoadFilePage={onLoadFilePage} onBeforeLoad={pauseOutputFollow}
      onPreviewMarkdown={onPreviewMarkdown} work={surface === "work"}
      onOpenFile={onOpenFile} onOpenArtifacts={onOpenArtifacts} />;
  };

  const virtualLeadingPad = measuredVirtualItems[0]?.start ?? 0;
  const virtualLastItem = measuredVirtualItems[measuredVirtualItems.length - 1];
  const virtualTrailingPad = virtualLastItem
    ? Math.max(0, virtualizer.getTotalSize()
      - (virtualLastItem.start + virtualLastItem.size) - HISTORY_TURN_GAP_PX)
    : virtualizer.getTotalSize();
  const renderedVirtualItems = measuredVirtualItems.length > 0
    ? measuredVirtualItems
    : turns.slice(-4).map((_, offset) => {
      const index = Math.max(0, turns.length - 4) + offset;
      return {
        index,
        key: turnKeySnapshot.getItemKey(index),
        start: historyTopInset
          + index * (HISTORY_VIRTUAL_ESTIMATE_PX + HISTORY_TURN_GAP_PX),
      };
    });
  // A shared native Codex task can make two steer segments match the same
  // history alias. App passes those exact active candidates separately so an
  // idle, browsed, missing, or stale owner can never revive an arbitrary row.
  const ambiguousActiveTurnIdSet = new Set(ambiguousActiveTurnIds);
  const activeTurnIndex = activeTurnId == null ? -1
    : turns.findIndex((turn) => turn.id === activeTurnId);
  const fallbackWorkingTurnId = activeTurnId == null
      && ambiguousActiveTurnIdSet.size > 1
    ? [...turns].reverse().find((turn) => {
        if (!ambiguousActiveTurnIdSet.has(turn.id)) return false;
        if (turn.done && (turn.interrupted || turn.error)) return false;
        const archived = mergeDetailWithLiveTail(
          turn.detailProjection?.blocks ?? [],
          turn.liveSpillBlocks ?? [],
          turn.done && !turn.detailRestorePending
            && !turn.detailRestoreIncomplete,
        );
        const timeline = mergeDetailWithLiveTail(
          archived,
          turn.blocks,
          turn.done && !turn.detailRestorePending
            && !turn.detailRestoreIncomplete,
        );
        const processItems = presentableProcessBlocks(timeline, engine);
        const foreground = turn.done
          ? processItems.filter((block) => !(
              block.kind === "process" && block.background === true
            ))
          : processItems;
        return !turn.done || hasActiveProcess(foreground)
          || foreground.some((block) => !block.done);
      })?.id ?? null
    : null;
  // Keep session progress at the live tail while replay restores its exact row.
  const showSessionWorking = sessionRunning && !browseMode
    && activeTurnIndex < 0 && fallbackWorkingTurnId == null;
  const activityRequest = historyRequestRef.current;
  const visibleHistoryPageActivity = historyPageActivity && (
    activityRequest?.activityKey === historyPageActivity.key
      && activityRequest.sid === sid)
    ? historyPageActivity : null;

  if (!hasHistoryViewport) {
    if (loading) {
      return (
        <div className={surface === "work"
          ? "thread-shell work-thread-shell" : "thread-shell"}>
          <div className="empty">
            <div className="spinner" aria-label="加载中" />
            <p className="loading-tx">加载会话历史…</p>
          </div>
        </div>
      );
    }
    return (
      <div className={surface === "work"
        ? "thread-shell work-thread-shell" : "thread-shell"}>
        <div className="empty">
          <div className="glyph">{engine === "antigravity"
            ? <EngineIcon engine={engine} size={30} /> : <ClaudeMark size={30} />}</div>
          <h2>{surface === "work" ? "工作区已就绪" : "已连接"}</h2>
          <p>{surface === "work"
            ? "添加资料并描述成果，我会把生成的文档和文件留在这项工作的私有目录。"
            : engine === "antigravity" ? <>发一条消息开始，或用 <code>/</code> 查看 Gemini 命令。</>
              : <>发一条消息开始，或用 <code>/</code> 唤起命令面板（Plan mode、review、技能…）。</>}</p>
        </div>
      </div>
    );
  }

  const hasNavigation = !!presentedNavigator?.marks.length;
  // A narrow desktop needs the gutter from the first page. Otherwise
  // mounting the rail can rewrap the very paragraph being read.
  const navigationGutter = !!turnNavigator?.marks.length
    || (turnNavigator?.loadingArchive && (hasMore || turns.length > 1));
  const navigationTurn = !hasNavigation ? undefined
    : pinnedTurnHighlight?.scope === scrollScope
      ? turns.find(turn => turn.id === pinnedTurnHighlight.id)
      : scrollState.atBottom && !browseMode ? turns.at(-1)
        : turns[measuredVirtualItems.find(item =>
          item.end > (virtualizer.scrollOffset ?? 0) + 8)?.index ?? -1];
  return (
    <div className={surface === "work" ? "thread-shell work-thread-shell" : "thread-shell"}>
      {visibleHistoryPageActivity?.direction === "newer" && (
        <div className="history-page-activity"
          data-testid="history-page-activity" role="status" aria-live="polite">
          <span className="history-page-activity-spinner" aria-hidden="true" />
          <span>正在加载更新历史…</span>
        </div>
      )}
      <div className={hasNavigation ? "thread-frame has-turn-navigation" : "thread-frame"}
        data-navigation-gutter={navigationGutter || undefined}>
        {/* Native keyboard scrolling must target this surface, not document.body. */}
        <div className="thread" ref={scrollRef} tabIndex={0}
        role="region" aria-label="对话记录"
        data-ios={isIOS() || undefined}
        data-partial-tail={historyInsetRef.current.enabled && !hasNewer || undefined}
        data-following-tail={grouped && scrollState.followOutput && !browseMode && !hasNewer || undefined}
        data-detail-anchor-active={activeDetailAnchor ? "true" : "false"}
        data-text-selection-dragging={
          activeTextSelection?.dragging ? "true" : "false"
        }
        data-text-selection-retained={activeTextSelection ? "true" : "false"}
        onScrollCapture={onScrollCapture} onScroll={onScroll} onWheel={onWheel}
        onKeyDown={onKeyDown}
        onPointerDown={onThreadPointerDown}
        onTouchStart={onTouchStart} onTouchMove={onTouchMove}
        onTouchEnd={clearTouch} onTouchCancel={clearTouch}>
        <div ref={contentSizerRef} className="thread-in virtual-thread-in"
          style={{ position: "relative" }}
          data-lead={virtualLeadingPad} data-trail={virtualTrailingPad}
          data-total={virtualizer.getTotalSize()}
          data-count={measuredVirtualItems.length}>
          <div aria-hidden="true" style={{
            height: `${virtualLeadingPad}px`,
            overflowAnchor: "none",
          }} />
          {visibleHistoryPageActivity?.direction === "older" && (
            <div className="load-more-wrap virtual-history-loader history-older-gap"
              data-testid="history-page-activity" role="status" aria-label="正在加载更早历史">
              <span className="history-page-activity-spinner" aria-hidden="true" />
            </div>
          )}
          {showOlderHistory
              && visibleHistoryPageActivity?.direction !== "older" && (
            <div className="load-more-wrap virtual-history-loader">
              {olderHistoryAvailability === "ready"
                ? (
                    <button className="load-more-btn"
                      data-testid="load-older-history"
                      onClick={() => doLoadPage("older", "button")}>
                      {failedOlderPage?.scope === scopedPresentedHistory.authorityScope
                        && failedOlderPage?.before === historyCursor
                        ? "重试加载更早的历史" : "加载更早的历史"}
                    </button>
                  )
                : (
                    <span className="load-more-status" role="status">
                      正在恢复历史…
                    </span>
                  )}
            </div>
          )}
          {canLoadNewer
              && visibleHistoryPageActivity?.direction !== "newer" && (
            <div className="load-more-wrap virtual-history-loader"
              style={{ top: "auto", bottom: 0 }}>
              <button className="load-more-btn" onClick={doLoadNewer}>
                加载更新的历史
              </button>
            </div>
          )}
          {renderedVirtualItems.map((virtualItem) => {
            const t = turns[virtualItem.index];
            if (!t) return null;
            const ti = virtualItem.index;
            const completedDetail = t.done && t.id !== activeTurnId
              && !t.detailRestorePending && !t.detailRestoreIncomplete;
            const timelineWithArchive = mergeDetailWithLiveTail(
              t.detailProjection?.blocks ?? [],
              t.liveSpillBlocks ?? [],
              completedDetail,
            );
            const mergedBlocks = mergeDetailWithLiveTail(
              timelineWithArchive,
              t.blocks,
              completedDetail,
            );
            const rawAnswers = finalTextBlocks(t.blocks);
            const compactGemini = engine === "antigravity" && grouped
              ? compactGeminiNarrative(mergedBlocks, rawAnswers, t.processDetailState === "present")
              : undefined;
            const timelineBlocks = compactGemini?.blocks ?? mergedBlocks;
            const answers = compactGemini?.answers ?? rawAnswers;
            const aiText = () => answers.map(block => block.text).join("\n\n");
            const processItems = presentableProcessBlocks(
              timelineBlocks, engine);
            const foregroundProcessItems = t.done
              ? processItems.filter((block) => !(
                  block.background === true
                    && (engine === "claude" || block.kind === "process")
                ))
              : processItems;
            const activeProcess = hasActiveProcess(foregroundProcessItems);
            const activeTimeline = activeProcess
              || foregroundProcessItems.some((block) => !block.done);
            const finalBlocks = answers.filter(block =>
              block.delivery !== "async" || !block.questions?.length);
            const generatedImages = generatedOutputImages(timelineBlocks);
            const geminiRows = engine === "antigravity" && !grouped
              ? geminiNarrative(timelineBlocks, finalBlocks, processItems) : undefined;
            // Gemini continuation turns have their own native owner. A tool's
            // later background status must not move its already-painted row.
            const narrative = engine === "antigravity"
              ? { original: timelineBlocks, answers: finalBlocks, continuations: [] }
              : assistantContinuations(timelineBlocks, finalBlocks, engine, t);
            const taskContinuation = engine === "dsh" && timelineBlocks.some(block =>
              isReturnReceipt(block) && block.kind === "process" && block.processKind === "task");
            continuationRenderKeysRef.current.apply(t.id, narrative.continuations);
            const renderAgentReturn = (receipt: ProcessBlock) => {
              const runId = returnRunId(receipt);
              return runId && onOpenAgent ? <button key={receipt.item_id} type="button" className="agent-return-link"
                onClick={() => onOpenAgent(runId, receipt.summary || receipt.title)}>
                <span>代理返回 · {receipt.summary || receipt.title}</span><Icon name="chev" size={13} />
              </button> : null;
            };
            const renderContinuationBoundary = (receipts: ProcessBlock[], startedTs?: number, standalone = false) => (
              <div className={`background-followup-boundary${standalone ? " turn-continuation" : ""}`}>
                {receipts.map(renderAgentReturn)}
                <span>{engine === "codex" ? "Codex 收到后台消息，继续处理"
                  : `${engine === "dsh" ? "DeepSeek" : ENGINE_LABELS[engine]} 继续处理`}</span>
                {startedTs != null && <time>{formatTime(startedTs)}</time>}
              </div>
            );
            const lastContinuation = narrative.continuations.at(-1);
            const questionGroups = supportsQuestionHistory(engine) && lastContinuation && t.claudeQuestions?.length
              ? questionsByResponse(t, narrative.original, narrative.continuations) : undefined;
            const compact = grouped && supportsProcessStyle(engine);
            const terminalContinuation = engine === "claude"
              ? continuationTerminalOwner(t, narrative.continuations)
              : compact && engine === "codex" ? lastContinuation : undefined;
            // The compact timeline owns the interruption, even if the
            // user stopped before the first process event arrived.
            const interrupted = t.done && t.interrupted && !t.error;
            const compactInterrupted = interrupted && compact;
            const originalProcessItems = presentableProcessBlocks(
              narrative.original, engine);
            const enclosingTaskActive = activeTurnId === t.id;
            const processDetailState = processItems.length > 0
              ? "present"
              : t.processDetailState
                ?? ((t.detailEventCount ?? 0) > 0 ? "unknown" : "none");
            const hasDeferredContent = t.detailReasons?.some(
              reason => reason === "prompt_truncated" || reason === "answer_truncated") ?? false;
            const showDeferredImages = t.done && !t.detailLoaded && !hasDeferredContent
              && t.detailReasons?.includes("image_deferred");
            // A failed/interrupted enclosing terminal is authoritative. A
            // successful answer may still own genuine background agent work,
            // but a stale child flag must never animate beside "已打断".
            const laterClaudeContinuation = engine === "claude" && lastContinuation
              && lastContinuation.startedTs != null && t.doneTs != null
              && lastContinuation.startedTs > t.doneTs;
            const foregroundWaiting = waitingForSubagents && enclosingTaskActive;
            const terminalProblem = t.done && (!!t.interrupted || !!t.error)
              && !laterClaudeContinuation;
            const working = !terminalProblem && !foregroundWaiting && (
              enclosingTaskActive || !t.done || activeTimeline);
            // A source can positively report process presence while an
            // incomplete detail response contains only the final answer. Do
            // not turn that contradiction into an endless loading row: keep
            // the disclosure and expose a retryable error instead.
            const missingLoadedProcess = t.done && !!t.detailLoaded
              && !t.detailLoading
              && !t.detailHasMore && !t.detailHasNewer
              && processItems.length === 0
              && processDetailState === "present";
            const processDetailError = t.detailError
              ?? (missingLoadedProcess
                ? "详细过程未完整返回，请重试" : undefined);
            const hasProcessTimeline = processItems.length > 0
              || processDetailState === "present";
            const activePhase = !working
              ? "complete"
              : lastContinuation
                ? lastContinuation.answers.length > 0 ? "answering" : "process"
                : hasProcessTimeline
                  && (activeTimeline
                    || (enclosingTaskActive
                      && (finalBlocks.length === 0 || t.done)))
                ? "process"
                : finalBlocks.length > 0 ? "answering" : "waiting";
            const originalProcessSummary = engine === "claude"
              ? t.responseProcesses?.find(row => !row.background) : undefined;
            // A background callback can ask a new question in the same turn.
            // Use the same message boundaries as its visible answer.
            const originalAsync = engine === "codex" ? asyncQuestionRows(t, supplemental, narrative.original) : undefined;
            const hasOriginalQuestions = !!originalAsync?.size || !!(questionGroups
              ? questionGroups.get(undefined)?.length : t.claudeQuestions?.length);
            const showProcessTimeline = originalProcessItems.length > 0 || hasOriginalQuestions
              || (originalProcessSummary ? originalProcessSummary.itemCount > 0
                : processDetailState === "present");
            // Unknown native summaries don't prove that there is anything to
            // expand. Keep that uncertainty in the projection, not as a button
            // which disappears after an empty read. Real deferred content,
            // unread detail pages and explicit failures retain their controls.
            const canReadOlderDetail = !!t.detailHasMore && !!t.detailOldestCursor;
            const canReadNewerDetail = !!t.detailHasNewer && !!t.detailNewerCursor;
            const hasUnreadDetailPages = canReadOlderDetail || canReadNewerDetail;
            // The process disclosure already owns its paging controls. A second
            // entry below the answer would load invisible, collapsed process
            // rows. Keep a separate entry only for genuinely deferred content
            // or pages which don't yet have a process disclosure.
            const showStandaloneDetail = t.done && !t.detailLoaded
              && (hasDeferredContent || (!showProcessTimeline && hasUnreadDetailPages));
            const standaloneDetailLabel = hasDeferredContent
              ? "查看完整内容" : hasUnreadDetailPages ? "查看更多内容" : "重试加载详情";
            // Keep the live affordance at the physical tail of the turn. The
            // process disclosure can be far above the viewport once a long
            // tool stream grows, so it must not be the only place which tells
            // the reader that the turn is still active.
            // A steered Codex task can span several visible narrative rows.
            // Once the runtime has an exact owner, only that row may render
            // the session-level working affordance. Older rows can still keep
            // their own background/process lifecycle inside the disclosure,
            // but a delayed child update must not create a second top-level
            // spark beside the current steer row.
            const showWorking = working && (
              enclosingTaskActive
              || (ambiguousActiveTurnIdSet.has(t.id)
                && fallbackWorkingTurnId === t.id)
            );
            // Compact can close a display segment before the enclosing native
            // task reaches its terminal boundary. Completion time, copy and
            // fork belong to that real boundary, never to the segment bit.
            const showCompletionFooter = t.done && !working;
            const workingLabel = t.progress
              ?? (activePhase === "answering"
                ? "回答中"
                : activePhase === "process" ? "处理中" : "思考中");
            const processDisclosureId =
              t.clientMsgId ?? t.historyTurnId ?? t.id;
            const processOpenKey =
              `${disclosureScope}\u0000turn:${processDisclosureId}`;
            const geminiDisclosureKey = (group: GeminiProcessGroup) =>
              `${processOpenKey}\u0000gemini:${group.id}`;
            const geminiGroups = geminiRows?.filter(row => row.kind === "process") ?? [];
            const openGeminiGroups = geminiGroups.filter(group =>
              processDisclosure(`${geminiDisclosureKey(group)}\u0000outer`));
            const earlierGeminiGroup = openGeminiGroups[0] ?? geminiGroups[0];
            const newerGeminiGroup = openGeminiGroups.at(-1) ?? geminiGroups.at(-1);
            const historyTurnId = t.historyTurnId ?? t.id;
            const pinned = isTurnPinned?.(t) === true;
            const pinAction = onToggleTurnPin && (t.prompt || t.images?.length || t.imageRefs?.length || t.files?.length)
              ? <button type="button" className="ubub-act turn-pin-action"
                  title={pinned ? "取消置顶问答" : "置顶这轮问答"}
                  aria-label={pinned ? "取消置顶问答" : "置顶这轮问答"}
                  aria-pressed={pinned} onClick={() => onToggleTurnPin(t)}>
                  <Icon name="pin" size={13} />
                </button>
              : null;
            const externalPlanItemId = externalPlanProgress
              && externalPlanProgress.itemId
              && [t.id, historyTurnId, t.clientMsgId].includes(
                externalPlanProgress.turnId)
                ? externalPlanProgress.itemId : null;
            const detailRetryBefore = t.detailRetryBefore;
            const detailRetryDirection = t.detailRetryDirection;
            const standaloneDetailPage = detailRetryDirection
              ? [detailRetryBefore, detailRetryDirection] as const
              : !hasDeferredContent && canReadOlderDetail
                ? [t.detailOldestCursor, "older"] as const
                : !hasDeferredContent && canReadNewerDetail
                  ? [t.detailNewerCursor, "newer"] as const
                  : [undefined, "initial"] as const;
            // A bounded detail read keeps detailLoaded false until the oldest
            // page arrives. Reopening/remounting must use its cursor instead of
            // requesting page one again. Cached previews have no segments.
            const usesDetailRevision = compact || engine === "codex" || engine === "claude";
            const hasProcessPage = t.detailLoaded || (usesDetailRevision && t.done
              && t.detailRestoreIncomplete && !t.detailRestorePending
              && canReadOlderDetail && !!t.detailProjection?.segments.length);
            const deferredProcessCount = (!hasProcessPage || !!t.detailLoading)
                && processDetailState === "present"
              ? processItems.length === 0
                ? Math.max(1, t.detailEventCount ?? 0)
                : t.detailEventCount ?? 0
              : 0;
            const renderProcess = (segment?: AssistantContinuation, group?: GeminiProcessGroup) => {
              if (!segment && engine === "codex" && lastContinuation
                  && originalProcessItems.length === 0 && !hasOriginalQuestions) return null;
              // Deferred counts describe the whole native turn. A continuation
              // containing only an answer has no process disclosure of its own;
              // borrowing the parent's count creates an empty "1 item" row.
              const processSummary = segment?.processSummary ?? (!segment ? originalProcessSummary : undefined);
              const blocks = group?.blocks ?? segment?.blocks ?? narrative.original;
              const segmentProcessItems = presentableProcessBlocks(blocks, engine);
              const asyncCalls = segment && engine === "codex" ? asyncQuestionRows(t, supplemental, blocks) : originalAsync;
              const summaries = questionGroups ? questionGroups.get(segment) : t.claudeQuestions;
              const ownsTerminal = group ? group === geminiGroups.at(-1)
                : (engine !== "claude" && !compact) || segment === terminalContinuation;
              if (segment && segmentProcessItems.length === 0 && !processSummary?.itemCount
                  && !asyncCalls?.size && !summaries?.length && !(compactInterrupted && ownsTerminal)) {
                return null;
              }
              const segmentDetailError = processDetailError ?? (
                processSummary?.itemCount && t.detailLoaded && !t.detailLoading
                  && !hasUnreadDetailPages && segmentProcessItems.length === 0
                  ? "详细过程未完整返回，请重试" : undefined);
              const continuing = !!segment && segment === lastContinuation
                && enclosingTaskActive && !terminalProblem;
              const disclosureKey = group ? geminiDisclosureKey(group) : segment
                ? `${processOpenKey}\u0000continuation:${segment.renderKey}` : processOpenKey;
              // A completed Gemini turn shows its turn timing once, on the last process group.
              const useGroupTiming = group != null && (!ownsTerminal || !t.done);
              const groupDoneTs = useGroupTiming ? blocks.reduce<number | undefined>((latest, block) => {
                const stamp = block.kind === "process" ? block.terminalTs : block.doneTs;
                return stamp == null ? latest : Math.max(latest ?? 0, stamp);
              }, undefined) : undefined;
              const allowsPagination = !segment || engine === "codex" || !!processSummary;
              const anchorKey = group?.id ?? (compact ? processSummary?.id : undefined);
              const hasWindow = !t.detailRestorePending && !!t.detailProjection?.segments.length;
              const pages = compact && allowsPagination && (hasProcessPage || hasWindow) && onLoadDetail
                ? claudeProcessPages(t, processSummary, segmentProcessItems) : undefined;
              const completeResponse = pages && hasUnreadDetailPages && !pages.older && !pages.newer;
              const processDone = segment ? !continuing : t.done || !!lastContinuation;
              // A live choice survives virtualization, but never pins the completed process.
              const liveDisclosure = grouped && !processDone;
              const outerKey = disclosureKey + (liveDisclosure ? "\u0000live-outer" : "\u0000outer");
              // A visible reply can become progress again on the next tool.
              // Use the same live owner as the spark until its turn ends.
              const processing = activePhase === "process"
                || (liveDisclosure && showWorking && activePhase === "answering");
              return (
              <ProcessTimeline blocks={blocks}
                hasAnswer={segment ? segment.answers.length > 0 : narrative.answers.length > 0 || generatedImages.length > 0}
                lastCommentary={!segment ? t.claudeLastCommentary : undefined}
                asyncCalls={asyncCalls}
                questionSummaries={summaries}
                questionTarget={questionTarget?.turnId === t.id ? questionTarget : undefined}
                onQuestionReveal={revealQuestion}
                sessionMessages={t.sessionMessages} sessionLink={sessionLink}
                onOpenSession={onOpenSession ? (id) => { pauseOutputFollow(); onOpenSession(id); } : undefined}
                done={processDone}
                foregroundPaused={foregroundWaiting}
                active={processing && (group
                  ? geminiRows?.at(-1) === group || hasActiveProcess(blocks)
                  : segment ? continuing : !lastContinuation)} engine={engine}
                autoCollapseOnDone={!group || foregroundWaiting || showCompletionFooter}
                detailAnchorKey={anchorKey}
                outcome={ownsTerminal ? t.error ? "failed" : t.interrupted ? "interrupted" : undefined : undefined}
                problem={ownsTerminal ? t.error : undefined}
                durationMs={useGroupTiming || processSummary || segment || engine === "codex" || (lastContinuation
                  && t.doneTs != null && lastContinuation.startedTs != null
                  && t.doneTs > lastContinuation.startedTs) ? undefined : t.durationMs}
                startTs={useGroupTiming ? blocks[0]?.startedTs
                  : processSummary?.startedTs ?? segment?.startedTs ?? (engine === "codex" ? t.processStartedTs : t.ts)}
                doneTs={useGroupTiming ? groupDoneTs
                  : processSummary ? processSummary.doneTs ?? undefined : segment ? segment.doneTs : engine === "codex" ? t.processDoneTs
                  : lastContinuation && t.doneTs != null
                    && lastContinuation.startedTs != null
                    && t.doneTs > lastContinuation.startedTs ? undefined : t.doneTs}
                totalCount={processSummary?.itemCount}
                deferredCount={pages ? 0 : group ? deferredProcessCount > 0 ? blocks.length : 0 : processSummary
                  ? !hasProcessPage || t.detailLoading ? processSummary.itemCount : 0
                  : segment ? 0 : deferredProcessCount}
                detailPending={!!segment && engine === "codex" && deferredProcessCount > 0}
                detailLoading={!completeResponse && t.detailLoading}
                detailRevision={usesDetailRevision ? historyRevision : undefined}
                quietDetailLoading={activeDetailAnchor?.turnId !== t.id
                  || activeDetailAnchor?.processKey !== anchorKey}
                detailError={completeResponse && detailRetryBefore ? undefined : segmentDetailError}
                externalPlanItemId={externalPlanItemId}
                onLoadDetail={onLoadDetail
                  ? (automatic) => automatic
                    ? onLoadDetail(t.id)
                    : requestProcessDetail(t.id, undefined, "initial", false, anchorKey)
                  : undefined}
                onRetryDetail={onLoadDetail && detailRetryDirection
                  ? () => requestProcessDetail(
                      t.id,
                      detailRetryBefore,
                      detailRetryDirection,
                      false,
                      anchorKey)
                  : undefined}
                pages={processDone ? pages : pages && { ...pages, automatic: undefined }}
                onReadPage={pages && onLoadDetail ? cursor => onLoadDetail(t.id, cursor, false) : undefined}
                canLoadEarlier={allowsPagination && canReadOlderDetail && (!group || group === earlierGeminiGroup)}
                canLoadNewer={allowsPagination && canReadNewerDetail && (!group || group === newerGeminiGroup)}
                onLoadEarlier={onLoadDetail && canReadOlderDetail
                  ? () => requestProcessDetail(
                      t.id, t.detailOldestCursor, "older", false, group?.id)
                  : undefined}
                onLoadNewer={onLoadDetail && canReadNewerDetail
                  ? () => requestProcessDetail(
                      t.id, t.detailNewerCursor, "newer", false, group?.id)
                  : undefined}
                onOpenFile={onOpenFile} imageAssets={imageAssets}
                onLoadImage={onLoadImage}
                onAuthorizeImage={onAuthorizeImage}
                historyTurnId={historyTurnId}
                historyImageAssets={historyImageAssets}
                onLoadHistoryImage={onLoadHistoryImage}
                onPreviewHistoryImage={(turnId, imageId) => previewImage({
                  kind: "history",
                  turnId,
                  imageId,
                  alt: "查看过的图片",
                })}
                onOpenAgent={onOpenAgent}
                onInteractionStart={beginProcessInteraction}
                onInteractionEnd={endProcessInteraction}
                onReadStep={readProcessStep}
                onProcessRestore={(section) => {
                  // The process snapshot has already aligned the reader.
                  // Rebase before the virtual list compensates the same resize.
                  const el = scrollRef.current;
                  if (!el) return;
                  lastScrollTopRef.current = el.scrollTop;
                  if (readingPositionRef.current) rememberReadingPosition();
                  if (!section) return;
                  virtualizer.scrollOffset = el.scrollTop + momentumRef.current.offset;
                  // A press temporarily clears the paragraph anchor. Rebase
                  // the fallback too, or gesture idle restores the pre-fold
                  // turn offset. Don't supersede a page or selection anchor.
                  const boundary = retainedMeasurementBoundaryRef.current;
                  if (!boundary || boundary !== measurementBoundary) return;
                  const row = section.closest("[data-turn-id]");
                  if (!row) return;
                  const anchorOffset = row.getBoundingClientRect().top - el.getBoundingClientRect().top;
                  const next = { ...boundary, turnId: t.id, anchorOffset };
                  retainedMeasurementBoundaryRef.current = next;
                  setMeasurementBoundary(next);
                }}
                openOverride={
                  processDisclosure(outerKey)
                  ?? (!segment && (!group || group === earlierGeminiGroup)
                    && t.detailRestoreOpen ? true : undefined)
                  // A native wait pauses the same compact timeline. Don't save
                  // the temporary fold as a user choice when work resumes.
                  ?? (compactGemini && !processDone ? !foregroundWaiting : undefined)
                }
                onOpenChange={(open) => rememberProcessDisclosure(outerKey, open)}
                itemOpen={(key) =>
                  processDisclosure(`${disclosureKey}\u0000${key}`)}
                onItemOpenChange={(key, open) => rememberProcessDisclosure(
                  `${disclosureKey}\u0000${key}`, open,
                )}
                onPreviewImage={previewInlineImage} />
              );
            };
            const renderAnswer = (block: TextBlock) => (
              <div key={block.stream_message_id ?? block.message_id} className="assistant-answer-segment"
                data-message-id={block.message_id} data-stream-message-id={block.stream_message_id}>
                <MessageBlock text={block.text}
                  formatReplySections={engine === "claude"}
                  done={block.done} onOpenFile={onOpenFile}
                  imageAssets={imageAssets} onLoadImage={onLoadImage}
                  onAuthorizeImage={onAuthorizeImage}
                  onPreviewImage={previewInlineImage} />
              </div>
            );
            const historyImagesReady = !!t.imageRefs?.length
              && t.imageRefs.every((image) => (
                historyImageAssets?.[historyImageAssetKey(
                  historyTurnId, image.image_id, "thumbnail")
                ]?.status === "ready"
              ));
            if (historyImagesReady) {
              turnImagePreviewCacheRef.current.release(t.id);
            }
            const imageSizes = t.images?.length
              ? t.images.map((img) => queryImageDimensions(img) ?? [180, 180])
              : t.imageRefs?.map((img) => [img.width, img.height]) ?? [];
            const imageHeight = Math.max(96, Math.min(180,
              ...imageSizes.map(([width, height]) =>
                width > 0 && height > 0 ? 240 * height / width : 180)));
            return (
            <div className={"turn" + (pinnedTurnHighlight?.scope === scrollScope
                && pinnedTurnHighlight.id === t.id ? " pinned-turn-highlight" : "")} key={virtualItem.key}
              data-index={virtualItem.index} data-turn-id={t.id}
              style={{
                marginBottom: `${HISTORY_TURN_GAP_PX}px`,
                overflowAnchor: "none",
              }}
              ref={(node) => {
                const previous = turnNodeRefs.current.get(t.id);
                if (previous) turnSizeObserverRef.current?.unobserve(previous);
                if (node) {
                  turnNodeRefs.current.set(t.id, node);
                  // This ref also runs when a retained panel switches to
                  // display:none. Keep its measured rows until it is visible.
                  if (visible) {
                    virtualizer.resizeItem(virtualItem.index, node.getBoundingClientRect().height);
                  }
                  turnSizeObserverRef.current?.observe(node);
                } else {
                  turnNodeRefs.current.delete(t.id);
                }
              }}>
            {(t.continuation || taskContinuation) && !t.prompt
              && renderContinuationBoundary(returnedAgents(timelineBlocks), t.ts, true)}
            {(t.prompt || (t.images && t.images.length) || (t.imageRefs && t.imageRefs.length)
                || (t.files && t.files.length) || showDeferredImages) && (
              <div className="ubub-wrap">
                {t.prompt && <div className="ubub">
                  {t.sourceThreadId && <Suspense fallback={null}>
                    <SessionMessageLinks turn={t} resolve={sessionLink}
                      onOpen={onOpenSession ? (id) => { pauseOutputFollow(); onOpenSession(id); } : undefined} />
                  </Suspense>}
                  {t.timedTask && <TimedMessageTag task={t.timedTask} />}
                  {supplemental.replies.has(t.id)
                  ? <div className="supplemental-answer">
                      <details className="supplemental-answer-context">
                        <summary><Icon name="message" size={13} />查看问题<Icon name="chev" size={12} /></summary>
                        <div>{supplemental.replies.get(t.id)!.map((answer, index) =>
                          <p key={index}>{answer.question}</p>)}</div>
                      </details>
                      {supplemental.replies.get(t.id)!.map((answer, index) =>
                        <p key={index}>{answer.answer}</p>)}
                    </div>
                  : renderPrompt(t.prompt)}</div>}
                {t.images && t.images.length > 0 && (
                  <div className="ubub-imgs">
                    {t.images.map((img, i) => {
                      const src = `data:${img.media_type};base64,${img.data}`;
                      const [width, height] = queryImageDimensions(img)
                        ?? [180, 180];
                      return <UserImageButton key={i} width={width} height={height}
                        src={src} maxHeight={imageHeight}
                        onClick={() => previewGallery(`${t.id}:upload:${i}`)} />;
                    })}
                  </div>
                )}
                {(!t.images || t.images.length === 0)
                  && t.imageRefs && t.imageRefs.length > 0 && (
                  <div className="ubub-imgs">
                    {t.imageRefs.map((image, imageIndex) => {
                      const thumbnail = historyImageAssets?.[
                        historyImageAssetKey(
                          historyTurnId, image.image_id, "thumbnail")
                      ];
                      const fallback = turnImagePreviewCacheRef.current.get(
                        t.id, imageIndex);
                      return <HistoryUserImage key={image.image_id}
                        turnId={historyTurnId} imageId={image.image_id}
                        width={image.width} height={image.height}
                        maxHeight={imageHeight}
                        asset={thumbnail} fallback={fallback}
                        onLoad={onLoadHistoryImage}
                        onPreview={() => previewGallery(`${t.id}:upload:${imageIndex}`)} />;
                    })}
                  </div>
                )}
                {t.files && t.files.length > 0 && (
                  <div className="ubub-files">
                    {t.files.map((f, i) => (
                      <ChatMediaAttachment key={f.media_id ?? i} file={f} machineId={machineId} />
                    ))}
                  </div>
                )}
                {showDeferredImages && (
                  <div className="ubub-files">
                    <button type="button" className="turn-detail-entry-btn"
                      disabled={!onLoadDetail || !!t.detailLoading}
                      aria-busy={!!t.detailLoading}
                      onClick={() => requestProcessDetail(t.id, undefined, "initial", false)}>
                      {t.detailLoading ? "正在加载图片…" : "加载图片"}
                    </button>
                    {t.detailError && !showProcessTimeline &&
                      <span className="turn-detail-entry-error">{t.detailError}</span>}
                  </div>
                )}
                <div className="ubub-meta">
                  {t.ts && <span className="ubub-time">{formatTime(t.ts)}</span>}
                  {t.prompt && onEdit && <button className="ubub-act" onClick={() => onEdit(t.prompt!)} aria-label="编辑"><Icon name="edit" size={13} /></button>}
                  {t.prompt && <button className={"ubub-act" + (copiedId === t.id ? " copied" : "")} onClick={() => copyText(t.id, t.prompt!)} aria-label="复制"><Icon name="copy" size={13} /></button>}
                  {pinAction}
                  {t.done && t.checkpointId && onRewind && <button className="ubub-act rewind-entry"
                    onClick={() => onRewind(t)} aria-label="回退到这条消息之前"><Icon name="history" size={13} />回退</button>}
                </div>
              </div>
            )}
            {geminiGroups.length === 0 && (showProcessTimeline
              || (compactInterrupted && !terminalContinuation)) && renderProcess()}
            {generatedImages.length > 0 && <div className="generated-image-gallery">
              {generatedImages.map((block) => <GeneratedImagePreview key={generatedImageIdentity(block)}
                block={block} imageAssets={imageAssets} onLoadImage={onLoadImage}
                onAuthorizeImage={onAuthorizeImage}
                historyTurnId={historyTurnId} historyImageAssets={historyImageAssets}
                onLoadHistoryImage={onLoadHistoryImage}
                onPreviewImage={(src, alt) => previewGallery(`${t.id}:generated:${generatedImageIdentity(block)}`, { kind: "data", src, alt })}
                onPreviewHistoryImage={() => previewGallery(`${t.id}:generated:${generatedImageIdentity(block)}`)} />)}
            </div>}
            {(t.blocks.length > 0 || t.error) && (
              <>
                {geminiRows ? geminiRows.map(row => row.kind === "answer"
                  ? renderAnswer(row.block)
                  : <Fragment key={`process:${row.id}`}>{renderProcess(undefined, row)}</Fragment>)
                  : narrative.answers.map(renderAnswer)}
                {narrative.continuations.map((segment) => (
                  <div key={segment.renderKey} className="background-followup">
                    {renderContinuationBoundary(segment.returns, segment.startedTs)}
                    {renderProcess(segment)}
                    {segment.answers.map(renderAnswer)}
                  </div>
                ))}
                {engine === "dsh" && onOpenFile && <Suspense fallback={null}><DshProducedFiles turn={t} onOpen={onOpenFile} /></Suspense>}
                {engine === "dsh" && dshApi && sid && onDshPlugin && recommendations.items.filter(item => recommendationTurn(item, t)).map(item =>
                  <DshRecommendation key={item.id} item={item} sid={sid} api={dshApi} onOpen={onDshPlugin} onRefresh={recommendations.refresh} />)}
                {t.error && <TurnProblem message={t.error} continuing={activeTurnIndex > ti}
                  hasVisibleContent={showProcessTimeline || finalBlocks.length > 0 || generatedImages.length > 0} />}
                {/* Final metadata already has a stable row. While running,
                    page discovery shares the existing working indicator below
                    instead of reserving an empty 22px metadata row. */}
                {showCompletionFooter && <div className="ubub-meta ai-meta">
                  {showCompletionFooter && t.doneTs && <span className="ubub-time">{formatTime(t.doneTs)}</span>}
                  {showCompletionFooter && finalBlocks.length > 0 && <button
                    className={"ubub-act" + (copiedId === t.id + "-ai" ? " copied" : "")}
                    onClick={() => copyText(t.id + "-ai", aiText())}
                    aria-label="复制">
                    <Icon name="copy" size={13} />
                  </button>}
                  {onQuoteMain && t.done && finalBlocks.length > 0 && <button
                    className="ubub-act" aria-label="引用到主对话" data-tooltip="引用到主对话"
                    onClick={() => onQuoteMain(aiText())}>
                    <Icon name="message" size={13} />
                  </button>}
                  {pinAction}
                  {showCompletionFooter && onFork && canForkTurn(engine, t) && (
                    <button className="ubub-act" aria-label="派生"
                      data-tooltip="从此回复派生新会话"
                      aria-busy={forkingPointId === t.forkPointId}
                      disabled={!!forkingPointId}
                      onClick={() => onFork(t.forkPointId)}>
                      <Icon name="branch" size={13} />
                    </button>
                  )}
                  {voiceSpeech && t.done && finalBlocks.length > 0 && typeof AudioContext !== "undefined" && (
                    <button type="button"
                      className={"ubub-act" + (voicePlayback.playing === t.id ? " voice-playing" : "")}
                      aria-label={voicePlayback.playing === t.id ? "停止朗读" : "朗读回复"}
                      title={voicePlayback.playing === t.id ? "停止朗读" : "朗读回复"}
                      aria-pressed={voicePlayback.playing === t.id}
                      onClick={() => voicePlayback.toggle(t.id, aiText())}>
                      <Icon name={voicePlayback.playing === t.id ? "stop" : "volume"} size={13} />
                    </button>
                  )}
                  {voicePlayback.failed === t.id && <span className="voice-playback-error" role="status">朗读暂不可用</span>}
                  <Suspense fallback={null}><PagePreviewLinks turn={t} sid={sid} /></Suspense>
                </div>}
                {showCompletionFooter && !terminalProblem && ti === turns.length - 1
                      && <div className="turn-done-mark"><EngineDone engine={engine} size={22} /></div>}
              </>
            )}
              {(showStandaloneDetail
                  || (!!t.detailError && !showProcessTimeline && !showDeferredImages)) && (
                <div className="turn-detail-entry">
                  <button type="button" className="turn-detail-entry-btn"
                    disabled={!onLoadDetail || !!t.detailLoading}
                    aria-busy={!!t.detailLoading}
                    onClick={() => requestProcessDetail(
                      t.id,
                      ...standaloneDetailPage,
                      false,
                    )}>
                    {t.detailLoading
                      ? <span className="process-spin" aria-hidden="true" />
                      : <Icon name="chev" size={14} />}
                    <span>{t.detailLoading
                      ? "正在加载详情…" : standaloneDetailLabel}</span>
                  </button>
                  {t.detailError && (
                    <span className="turn-detail-entry-error">
                      {t.detailError}
                    </span>
                  )}
                </div>
              )}
              {showWorking && (
                <div className="turn-working" role="status" aria-live="polite">
                  <EngineWorking engine={engine} size={24} />
                  <span className="turn-working-tx">{t.progress
                    ?? <WorkingWord engine={engine} scope={`${engine}:${processOpenKey}`} label={workingLabel} />}</span>
                  {!showCompletionFooter && <Suspense fallback={null}>
                    <PagePreviewLinks turn={t} sid={sid} />
                  </Suspense>}
                </div>
              )}
              {renderTurnChanges(t)}
              {interrupted && !compactInterrupted
                && <div className="note interrupted">— 已打断 —</div>}
            </div>
            );
          })}
          <div aria-hidden="true" style={{
            height: `${virtualTrailingPad}px`,
            overflowAnchor: "none",
          }} />
          {showSessionWorking && (
            <div className="turn-working" role="status" aria-live="polite">
              <EngineWorking engine={engine} size={24} />
              <span className="turn-working-tx"><WorkingWord engine={engine}
                scope={`${engine}:${sid ?? ""}:session`} label="处理中" /></span>
            </div>
          )}
        </div>
        </div>
        {presentedNavigator && <TurnNavigator key={presentedNavigator.scopeKey} ref={turnNavigatorRef} {...presentedNavigator}
          onJump={mark => {
            if (navigationRowsReady && turnIndexes.has(mark.id)) {
              return presentedNavigator.onJump(mark);
            }
            // An explicit jump supersedes the gesture. Reveal only after
            // the new virtualizer has the archive's row indexes.
            clearScrollGesture();
            pendingRailJumpRef.current = { key: presentedNavigator.scopeKey, id: mark.id };
            flushHistoryViewportLease();
          }}
          activeId={navigationTurn ? canonicalTurnId(navigationTurn) : undefined} />}
        {(browseMode || (!scrollState.atBottom
          && (!scrollState.followOutput || !scrollState.nearBottom))) && (
          <div className="scroll-bottom-wrap">
            <button className="scroll-bottom-btn" onClick={returnToLatest}
              aria-label={browseMode ? "回到最新" : "滚动到底部"}
              data-tooltip={browseMode ? "回到最新" : undefined}>
              <Icon name="chev" size={20} />
            </button>
          </div>
        )}
      </div>
      {visible && activeTextSelection && !activeTextSelection.dragging && (onQuote || onQuoteBtw) && (
        <SelectionActions thread={scrollRef} onQuote={onQuote} onQuoteBtw={onQuoteBtw} />
      )}
      {visible && zoom && <ChatImageLightbox key={sid ?? ""} selection={zoom}
        imageAssets={imageAssets} historyImageAssets={historyImageAssets}
        onLoadImage={onLoadImage} onLoadHistoryImage={onLoadHistoryImage}
        onAuthorizeImage={onAuthorizeImage}
        onSelect={(index) => setZoom((current) => current ? { ...current, index } : null)}
        onClose={() => setZoom(null)} />}
    </div>
  );
}
