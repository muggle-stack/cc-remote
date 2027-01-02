import { ENGINE_LABELS, isCodeOnlyEngine } from "../protocol";
import { lazy, Suspense, useCallback, useEffect, useId, useImperativeHandle, type Ref, useMemo, useRef, useState, type MouseEvent as ReactMouseEvent, type TouchEvent } from "react";
import type { AntigravityProfileInfo, ClaudeProfileInfo, CodexProfileInfo, Engine, SessionInfo, Space, State } from "../protocol";
import type { CompletionBadgeKind } from "../completion-badges";
import type { SessionLayout } from "../appearance";
import type { DshApiClient, DshRead } from "../dsh-api";
import type { Turn } from "../domain/conversation";
import { useDshActivity } from "../use-dsh-activity";
const DshRecovery = lazy(() => import("./DshRecovery"));
import type { Bookmark, SearchRead, SearchReaders, SearchTarget } from "../use-session-search";
import { SearchToolbar } from "./SearchControls";
const SessionSearch = lazy(() => import("./SessionSearch"));
import { Icon } from "../icons";
const NO_ACCOUNT_PROFILES: never[] = [];
import {
  compareSessionsByActivity,
  orderCodeDirectoryGroups,
  sessionActivityTime,
  visibleDirectorySessions,
} from "../session-order";
import {
  canDeleteSidebarSession,
  isSessionArchiveBlockedByState,
  isSessionDeleteBlockedByState,
  isSessionMigrationBlockedByState,
  isWorktreeForkBlockedByState,
  sessionMenuCapabilities,
} from "../session-worktree";
import { useImeSubmit } from "../use-ime-submit";
import { codexProfilePresentation, geminiProfileIdForSession } from "../codex-profile-presentation";
import { newWorkProfileForSidebarFilter } from "../work-profile-selection";
import { manualUnreadKey } from "../manual-unread";
import { useManualUnread } from "../use-manual-unread";
import { useMobileSidebar } from "../use-mobile-sidebar";
import { PanelResizer } from "./PanelResizer";
import { SessionPathTitle } from "./SessionPathTitle";
import { SessionCardMenu } from "./SessionCardMenu";
const TimedTaskIndicator = lazy(() => import("./TimedTaskIndicator").then(module => ({ default: module.TimedTaskIndicator })));

interface Props {
  maintenance?: boolean;
  readDsh?: DshRead;
  readSearch?: SearchRead;
  searchMode?: SearchReaders["searchMode"] | "loading";
  requestSearchMode?: () => void;
  dshApi?: DshApiClient;
  dshTurns?: Turn[];
  onDshSearch?: (sid: string, term: string, query: string, match?: string) => boolean;
  selectRef?: Ref<(session: SessionInfo, target?: SearchTarget) => boolean>;
  open: boolean;
  engine: Engine;
  space: Space;
  sessionLayout?: SessionLayout;
  profileScopeKey: string;
  machineId?: string;
  antigravityProfiles?: AntigravityProfileInfo[];
  claudeProfiles?: ClaudeProfileInfo[];
  defaultClaudeProfileId?: string | null;
  codexProfiles?: CodexProfileInfo[];
  defaultCodexProfileId?: string | null;
  onSpaceChange: (space: Space) => void;
  sessions: SessionInfo[];
  // Live state per resident session (from the client's runtimes), overriding the
  // list_sessions snapshot so a background session's dot updates in real time.
  liveStates?: Record<string, State>;
  backgroundCounts?: Record<string, number>;
  runningSideChats?: ReadonlySet<string>;
  completionBadges?: Record<string, CompletionBadgeKind>;
  activeSessionId: string | null;
  onSelect: (id: string, target?: SearchTarget) => void | boolean;
  onNew: (profileId?: string) => void;
  onNewInDir: (cwd: string, profileId?: string) => void;
  onDirectoryAction?: (cwd: string, action: "archive" | "delete", profileId?: string) => void;
  onClose: () => void;
  onOpenChange?: (open: boolean) => void;
  onRename: (id: string, title: string) => void;
  onArchive: (id: string, archived: boolean) => void;
  onPin: (session: SessionInfo, pinned: boolean) => void;
  onDelete: (id: string) => void;
  onForkWorktree: (session: SessionInfo) => void;
  onForkGemini?: (session: SessionInfo) => void;
  forkPending?: boolean;
  onMigrate: (session: SessionInfo) => void;
}

function basename(cwd?: string | null): string {
  if (!cwd) return "其他";
  const parts = cwd.replace(/\/+$/, "").split("/");
  return parts[parts.length - 1] || cwd;
}

function sessionDateGroup(value?: string | null): { key: string; label: string } {
  if (!value) return { key: "older", label: "更早" };
  const numeric = Number(value);
  const date = Number.isFinite(numeric)
    ? new Date(numeric > 10_000_000_000 ? numeric : numeric * 1000)
    : new Date(value);
  if (Number.isNaN(date.getTime())) return { key: "older", label: "更早" };
  const today = new Date();
  const start = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
  const day = new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
  if (day === start) return { key: "today", label: "今天" };
  if (day === start - 86_400_000) return { key: "yesterday", label: "昨天" };
  if (day >= start - 6 * 86_400_000) return { key: "week", label: "最近 7 天" };
  return { key: "older", label: "更早" };
}

const MINUTE_MS = 60_000;
const HOUR_MS = 60 * MINUTE_MS;
const DAY_MS = 24 * HOUR_MS;
const RECENT_WINDOW_MS = 7 * DAY_MS;
const recentTimeFormat = new Intl.RelativeTimeFormat("zh-CN", { numeric: "auto" });

function sessionTitle(session: SessionInfo): string {
  return session.summary || session.first_prompt?.slice(0, 40) || session.session_id.slice(0, 8);
}

function recentActivityLabel(activity: number, now: number): string {
  const age = now - activity;
  if (age < MINUTE_MS) return "刚刚";
  if (age < HOUR_MS) return recentTimeFormat.format(-Math.floor(age / MINUTE_MS), "minute");
  if (age < DAY_MS) return recentTimeFormat.format(-Math.floor(age / HOUR_MS), "hour");
  return recentTimeFormat.format(-Math.floor(age / DAY_MS), "day");
}

function RecentSessions({ sidebarOpen, scopeKey, sessions, activeSessionId, onSelect }: {
  sidebarOpen: boolean;
  scopeKey: string;
  sessions: SessionInfo[];
  activeSessionId: string | null;
  onSelect: (session: SessionInfo) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const [now, setNow] = useState(Date.now);
  const listId = useId();
  const recent = useMemo(() => sessions.filter((session) => session.tag !== "archived"
    && sessionActivityTime(session.last_modified) >= now - RECENT_WINDOW_MS)
    .sort(compareSessionsByActivity), [sessions, now]);

  useEffect(() => {
    if (!sidebarOpen) return;
    const refresh = () => setNow(Date.now());
    refresh();
    const timer = window.setInterval(refresh, MINUTE_MS);
    return () => window.clearInterval(timer);
  }, [sidebarOpen]);

  return <>
    <button type="button" className="s-recent-toggle" aria-label={`Recent，${recent.length} 个会话`}
      aria-expanded={expanded} aria-controls={expanded ? listId : undefined}
      onClick={() => { setNow(Date.now()); setExpanded((value) => !value); }}>
      <Icon name="clock" size={16} />
      Recent
      <span className="s-recent-count">{recent.length}</span>
      <Icon name="chev" size={15} />
    </button>
    {expanded && <ul key={scopeKey} id={listId} className="s-recent-list" role="list" aria-label="最近 7 天的会话">
      {recent.map((session) => (
        <li key={session.session_id}>
          <button type="button" className="s-recent-item" onClick={() => onSelect(session)}
            aria-current={session.session_id === activeSessionId ? "true" : undefined}>
            <span className="s-recent-title" title={session.summary || session.first_prompt || session.session_id}>
              {sessionTitle(session)}
            </span>
            <span className="scard-time">{recentActivityLabel(sessionActivityTime(session.last_modified), now)}</span>
          </button>
        </li>
      ))}
      {recent.length === 0 && <li className="s-recent-empty">最近 7 天暂无会话</li>}
    </ul>}
  </>;
}

export function SessionsSidebar({ maintenance = false, open, engine, space, sessionLayout = "compact", readDsh, readSearch, searchMode, requestSearchMode, dshApi, dshTurns, onDshSearch, selectRef,
  profileScopeKey, machineId, antigravityProfiles = NO_ACCOUNT_PROFILES, claudeProfiles = NO_ACCOUNT_PROFILES, defaultClaudeProfileId,
  codexProfiles = NO_ACCOUNT_PROFILES, defaultCodexProfileId,
  onSpaceChange, sessions, liveStates, backgroundCounts, runningSideChats,
  completionBadges, activeSessionId, onSelect, onNew, onNewInDir, onClose, onOpenChange,
  onRename, onArchive, onPin, onDelete, onForkWorktree, onForkGemini, forkPending, onMigrate, onDirectoryAction }: Props) {
  const sidebarRef = useMobileSidebar(open, onOpenChange);
  const comfortable = sessionLayout === "comfortable";
  const manualUnread = useManualUnread();
  const activity = useDshActivity(dshApi, profileScopeKey, sessions, activeSessionId, dshTurns);
  const [search, setSearch] = useState<{ scope: string; prior?: Bookmark } | null>(null);
  const bookmark = useRef<Bookmark | undefined>(undefined);
  const bookmarkTimer = useRef<number | undefined>(undefined);
  const [menuCardId, setMenuCardId] = useState<string | null>(null);
  const menuAnchor = useRef<HTMLButtonElement>(null);
  const directoryAnchor = useRef<HTMLButtonElement>(null);
  const [menuDirectory, setMenuDirectory] = useState<string | null>(null);
  const [lifting, setLifting] = useState(false);
  const [renaming, setRenaming] = useState<{ id: string; value: string } | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [profileFilters, setProfileFilters] =
    useState<Record<string, string>>({});
  // "archived" group starts collapsed; project groups start expanded.
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({ archived: true });
  const [expandedDirectories, setExpandedDirectories] = useState<Record<string, boolean>>({});
  const pressTimer = useRef<number | null>(null);
  const pressStart = useRef<{ x: number; y: number } | null>(null);
  const longPressSession = useRef<string | null>(null);
  const cancelPress = useCallback(() => {
    if (pressTimer.current !== null) window.clearTimeout(pressTimer.current);
    pressTimer.current = null;
    pressStart.current = null;
  }, []);

  const accountProfiles = engine === "antigravity" ? antigravityProfiles
    : engine === "dsh" ? NO_ACCOUNT_PROFILES : engine === "codex" ? codexProfiles : claudeProfiles;
  const defaultAccountProfileId = engine === "antigravity" ? "default" : engine === "codex"
    ? defaultCodexProfileId : defaultClaudeProfileId;
  const showProfileManagement = accountProfiles.length > 1;
  const profileFilter = profileFilters[profileScopeKey] ?? "all";
  const setProfileFilter = (profileId: string) => {
    setProfileFilters((current) => (
      current[profileScopeKey] === profileId
        ? current
        : { ...current, [profileScopeKey]: profileId }
    ));
  };

  const accountOf = useCallback((s: SessionInfo) => engine === "antigravity"
    ? geminiProfileIdForSession(s.session_id)
    : engine === "codex" ? s.codex_profile_id : s.claude_profile_id, [engine]);
  const profilePresentationFor = useCallback((session: SessionInfo) =>
    codexProfilePresentation(
      accountProfiles,
      defaultAccountProfileId,
      accountOf(session), engine === "antigravity",
    ), [accountProfiles, defaultAccountProfileId, accountOf, engine]);
  const searchScope = JSON.stringify([machineId, profileScopeKey, engine, space, profileFilter]);
  useEffect(() => {
    if (search && searchMode === undefined) requestSearchMode?.();
  }, [search, searchMode, requestSearchMode]);
  useEffect(() => {
    if (searchMode !== "low_memory") return;
    window.clearTimeout(bookmarkTimer.current);
    if (bookmark.current) bookmark.current = { ...bookmark.current, snapshot: undefined };
    setSearch(current => current?.prior?.snapshot
      ? { ...current, prior: { ...current.prior, snapshot: undefined } } : current);
  }, [searchMode]);
  const filtered = useMemo(() => sessions.filter(s =>
    !showProfileManagement || profileFilter === "all" || accountOf(s) === profileFilter
  ), [sessions, showProfileManagement, accountOf, profileFilter]);
  const accountName = useCallback((s: SessionInfo) =>
    profilePresentationFor(s)?.fullLabel ?? s.claude_profile_label ?? s.codex_profile_label
      ?? accountOf(s) ?? "default", [accountOf, profilePresentationFor]);
  useEffect(() => {
    bookmark.current = undefined;
    setSearch(null);
    const show = (event: Event) => setSearch({ scope: searchScope,
      prior: event.type === "cc-return-search" ? bookmark.current : undefined });
    const key = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() !== "f" || !(event.ctrlKey || event.metaKey) || event.altKey
          || event.shiftKey || event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
      const input = document.querySelector<HTMLInputElement>("#searchWindow #q");
      if (!input && [...document.querySelectorAll('[role="dialog"],[aria-modal="true"],dialog[open]')]
          .some(el => !el.closest("[inert]") && el.getClientRects().length)) return;
      event.preventDefault();
      if (input) { input.focus(); input.select(); }
      else if (!event.repeat) show(event);
    };
    window.addEventListener("keydown", key);
    window.addEventListener("cc-open-search", show);
    window.addEventListener("cc-return-search", show);
    return () => {
      window.removeEventListener("keydown", key);
      window.removeEventListener("cc-open-search", show);
      window.clearTimeout(bookmarkTimer.current);
      window.removeEventListener("cc-return-search", show);
    };
  }, [searchScope]);
  const archived = filtered.filter((s) => s.tag === "archived");
  const active = filtered.filter((s) => s.tag !== "archived");
  const pinned = active.filter((s) => s.pinned).sort(compareSessionsByActivity);
  const regular = active.filter((s) => !s.pinned);

  const groups: Record<string, SessionInfo[]> = {};
  for (const s of regular) {
    const key = space === "work" ? sessionDateGroup(s.last_modified).key : (s.cwd || "");
    (groups[key] = groups[key] || []).push(s);
  }
  for (const k of Object.keys(groups)) {
    groups[k].sort(compareSessionsByActivity);
  }
  const groupKeys = space === "work"
    ? ["today", "yesterday", "week", "older"].filter((key) => groups[key]?.length)
    : orderCodeDirectoryGroups(groups);

  const toggleGroup = (key: string) => setCollapsed((c) => ({ ...c, [key]: !c[key] }));
  const commitRename = (value = renaming?.value ?? "") => {
    if (renaming && value.trim()) onRename(renaming.id, value.trim());
    setRenaming(null);
  };
  const renameIme = useImeSubmit<HTMLInputElement>(commitRename);
  const startRename = (s: SessionInfo) => {
    setRenaming({ id: s.session_id, value: s.summary || s.first_prompt || "" });
    setMenuCardId(null); setLifting(false);
  };
  const doArchive = (s: SessionInfo, archived: boolean) => {
    onArchive(s.session_id, archived);
    setMenuCardId(null); setLifting(false);
  };
  const doPin = (s: SessionInfo) => {
    onPin(s, !s.pinned);
    setMenuCardId(null); setLifting(false);
  };
  const doForkWorktree = (s: SessionInfo) => {
    onForkWorktree(s);
    setMenuCardId(null); setLifting(false);
  };
  const doMigrate = (s: SessionInfo) => {
    onMigrate(s);
    setMenuCardId(null); setLifting(false);
  };
  const doCopyId = (s: SessionInfo) => {
    navigator.clipboard?.writeText(
      s.native_session_id ?? s.session_id).catch(() => {});
    setCopiedId(s.session_id);
    window.setTimeout(() => setCopiedId(null), 1200);
  };
  const doDelete = (s: SessionInfo) => {
    onDelete(s.session_id);
    setMenuCardId(null); setLifting(false);
  };
  const closeMenu = useCallback(() => { setMenuCardId(null); setMenuDirectory(null); setLifting(false); }, []);

  // reset menu/lift state when the sidebar closes (so it doesn't linger into the next open)
  useEffect(() => {
    if (!open) { cancelPress(); setMenuCardId(null); setMenuDirectory(null); setLifting(false); }
    return cancelPress;
  }, [open, cancelPress]);
  useEffect(() => { setMenuDirectory(null); }, [profileScopeKey, profileFilter]);

  useEffect(() => {
    if (!showProfileManagement
        || (profileFilter !== "all"
          && !accountProfiles.some(
            (profile) => profile.id === profileFilter))) {
      setProfileFilters((current) => {
        if ((current[profileScopeKey] ?? "all") === "all") return current;
        return { ...current, [profileScopeKey]: "all" };
      });
    }
  }, [
    accountProfiles,
    profileFilter,
    profileScopeKey,
    showProfileManagement,
  ]);

  // Dismiss the topmost surface before an outside click can select a session,
  // activate a header/footer action, or close the mobile drawer underneath it.
  useEffect(() => {
    if (menuCardId === null && menuDirectory === null) return;
    const onDocClick = (e: MouseEvent) => {
      const t = e.target as Element | null;
      if (t?.closest?.(".card-menu, .scard-act, .sgroup-add")) return;  // click inside menu / on ⋯
      // Let the card consume the compatibility click from releasing the hold.
      // A fresh touch clears this marker before its subsequent click.
      if (menuCardId !== null && longPressSession.current === menuCardId && e.detail !== 0
          && t?.closest?.(".scard.lifting")) return;
      e.preventDefault();
      e.stopPropagation();
      closeMenu();
    };
    document.addEventListener("click", onDocClick, true);
    return () => document.removeEventListener("click", onDocClick, true);
  }, [menuCardId, menuDirectory, closeMenu]);

  // long-press (500ms hold, no >10px move) => lift the card + dim the rest + show actions.
  // Browser scroll/zoom ownership can cancel a touch before a >10px move
  // reaches React. Clear on cancellation and scroll too, including momentum;
  // a timer left behind must not lift a card halfway through a native fling.
  const onCardTouchStart = (s: SessionInfo, e: TouchEvent) => {
    cancelPress();
    longPressSession.current = null;
    if (e.touches.length !== 1) return;
    if ((e.target as Element).closest("button, input")) return;
    pressStart.current = { x: e.touches[0].clientX, y: e.touches[0].clientY };
    pressTimer.current = window.setTimeout(() => {
      cancelPress();
      longPressSession.current = s.session_id;
      setMenuDirectory(null);
      setMenuCardId(s.session_id);
      setLifting(true);
      if (navigator.vibrate) navigator.vibrate(15);
    }, 500);
  };
  const onCardTouchMove = (e: TouchEvent) => {
    if (e.touches.length !== 1) { cancelPress(); return; }
    if (!pressStart.current) return;
    const dx = Math.abs(e.touches[0].clientX - pressStart.current.x);
    const dy = Math.abs(e.touches[0].clientY - pressStart.current.y);
    if (dx > 10 || dy > 10) cancelPress();
  };

  const selectSession = (session: SessionInfo, target?: SearchTarget) => {
    if (onSelect(session.session_id, target) === false) return false;
    if (machineId) {
      manualUnread.update({ machineId, engine: session.engine ?? engine, space: session.space ?? space }, session.session_id, false);
    }
    return true;
  };

  useImperativeHandle(selectRef, () => selectSession);

  const renderCard = (s: SessionInfo) => {
    const isActive = s.session_id === activeSessionId;
    const isArchived = s.tag === "archived";
    const isMenu = menuCardId === s.session_id;
    const capabilities = sessionMenuCapabilities(s);
    if (renaming && renaming.id === s.session_id) {
      return (
        <div key={s.session_id} className={"scard" + (engine === "dsh" ? " dsh-session-card" : "") + (isActive ? " active" : "")}>
          <div className="scard-top">
            <input
              ref={renameIme.inputRef}
              className="scard-rename"
              autoFocus
              value={renaming.value}
              onChange={(e) => setRenaming({ ...renaming, value: e.target.value })}
              onCompositionStart={renameIme.startComposition}
              onCompositionEnd={(e) => {
                renameIme.endComposition();
                setRenaming({ ...renaming, value: e.currentTarget.value });
              }}
              onKeyDown={(e) => {
                if (e.key === "Escape" && !e.nativeEvent.isComposing
                    && e.nativeEvent.keyCode !== 229) {
                  setRenaming(null);
                  return;
                }
                if (!renameIme.shouldSubmitKey({
                  key: e.key,
                  shiftKey: e.shiftKey,
                  isComposing: e.nativeEvent.isComposing,
                  keyCode: e.nativeEvent.keyCode,
                })) return;
                e.preventDefault();
                renameIme.requestSubmit();
              }}
              onBlur={(e) => commitRename(e.currentTarget.value)}
            />
          </div>
        </div>
      );
    }
    const onTitleClick = (event: ReactMouseEvent) => {
      // Ignore the compatibility click from releasing this long press. A fresh
      // touch resets the marker, so the next tap can dismiss/select normally.
      if (longPressSession.current === s.session_id && event.detail !== 0) {
        longPressSession.current = null;
        event.preventDefault();
        event.stopPropagation();
        return;
      }
      if (lifting) { closeMenu(); return; }
      selectSession(s);
    };
    // Prefer live runtime state (resident session) over the list snapshot.
    const st = liveStates?.[s.session_id] ?? s.state;
    const unreadScope = machineId ? { machineId, engine: s.engine ?? engine, space: s.space ?? space } : null;
    const native = activity.current?.reading ? activity.current.records.get(s.session_id) : undefined;
    const unread = native && (native.manualUnread || native.completedTurn > native.readTurn);
    const badge = completionBadges?.[s.session_id];
    const completion = native ? (unread ? "unread" : badge === "both" || badge === "btw" ? "btw" : undefined)
      : unreadScope && manualUnread.marks[manualUnreadKey(unreadScope, s.session_id)]
        ? "unread" : completionBadges?.[s.session_id];
    const background = !st || st === "idle" ? backgroundCounts?.[s.session_id] ?? 0 : 0;
    const sessionBusy = st === "running" || st === "interrupting" || background > 0;
    const btwRunning = !isArchived && runningSideChats?.has(s.session_id);
    // Parent activity hides its own completion, not an unread side-chat result.
    const visibleCompletion = sessionBusy && completion !== "unread"
      ? completion === "btw" || completion === "both" ? "btw" : undefined
      : completion;
    const completionLabel = visibleCompletion === "unread" ? "未读" : visibleCompletion === "btw" ? "BTW 完成"
      : visibleCompletion === "both" ? "2 项完成"
      : visibleCompletion ? "已完成" : null;
    const forkBlocked = isWorktreeForkBlockedByState(st);
    const migrationBlocked = isSessionMigrationBlockedByState(st);
    const hidesLocally = engine === "antigravity";
    const archiveBlocked = maintenance || (!isArchived && (engine === "codex" || engine === "dsh" || hidesLocally)
      && isSessionArchiveBlockedByState(st));
    const deleteBlocked = maintenance || isSessionDeleteBlockedByState(st);
    const profilePresentation = profilePresentationFor(s);
    const title = sessionTitle(s);
    return (
      <div
        key={s.session_id}
        aria-current={isActive ? "true" : undefined}
        className={"scard" + (engine === "dsh" ? " dsh-session-card" : "") + (isActive ? " active" : "") + (isArchived ? " archived" : "") + (isMenu ? " menu-open" : "") + (isMenu && lifting ? " lifting" : "")}
        onTouchStart={(e) => onCardTouchStart(s, e)}
        onTouchMove={onCardTouchMove}
        onTouchEnd={cancelPress}
        onTouchCancel={cancelPress}
        onPointerCancel={cancelPress}
        onClick={onTitleClick}
      >
        {profilePresentation && (
          <span
            className={`${comfortable ? "scard-profile-ribbon" : "scard-profile-dot"} tone-${profilePresentation.tone}`}
            role="img"
            title={`${ENGINE_LABELS[engine]} 账号：${profilePresentation.fullLabel}`}
            aria-label={`${ENGINE_LABELS[engine]} 账号：${profilePresentation.fullLabel}`}
          >{comfortable ? profilePresentation.name : null}</span>
        )}
        <div className={"scard-top" + ((sessionBusy && visibleCompletion === "btw") || (btwRunning && visibleCompletion) ? " has-btw-completion" : "")}>
          {open && space === "code" && !isMenu && s.cwd
            ? <SessionPathTitle key={`${profileScopeKey}:${s.cwd}`} path={s.cwd}>{title}</SessionPathTitle>
            : <span className="scard-title" title={s.summary || s.first_prompt || s.session_id}>{title}</span>}
          {!isArchived && !!s.timed_tasks?.length && <Suspense fallback={null}><TimedTaskIndicator tasks={s.timed_tasks} hidden={isMenu} /></Suspense>}
          {background > 0 ? (
            <span className="pill running background" aria-label={`后台运行，${background} 项`}>
              <span className="sd" />后台 · {background}
            </span>
          ) : sessionBusy && (
            <span className={"pill " + st}><span className="sd" />{st === "running" ? "运行" : "中断"}</span>
          )}
          {btwRunning && <span className="pill btw-running" aria-label="侧聊运行中" title="侧聊运行中">
            <span className="sd" aria-hidden="true" />btw
          </span>}
          {completionLabel && (
            <span className="pill completed"><span className="sd" />{completionLabel}</span>
          )}
        </div>
        {comfortable && (engine === "dsh" || s.pinned) && s.cwd && (
          <div className="scard-location" title={s.cwd}>
            <Icon name="folder" size={12} />
            <span>{basename(s.cwd)}</span>
          </div>
        )}
        {comfortable && s.first_prompt && !s.summary && <div className="scard-prev">{s.first_prompt}</div>}
        <div className="scard-actions">
          <button ref={isMenu ? menuAnchor : undefined} className="scard-act" aria-label="更多操作"
            aria-expanded={isMenu}
            onClick={(e) => { e.stopPropagation(); setMenuDirectory(null); setMenuCardId(isMenu ? null : s.session_id); setLifting(false); }}>
            <Icon name="dots" size={15} />
          </button>
        </div>
        {isMenu && (
          <SessionCardMenu anchor={menuAnchor} onClose={closeMenu}>
            {profilePresentation && <div className="card-menu-account">
              <i className={`profile-tone tone-${profilePresentation.tone}`} aria-hidden="true" />
              <span>{ENGINE_LABELS[engine]} 账号：{profilePresentation.fullLabel}</span>
            </div>}
            {capabilities.rename && (
              <button disabled={maintenance} onClick={() => startRename(s)}><Icon name="edit" size={15} />重命名</button>
            )}
            <button disabled={maintenance} onClick={() => doPin(s)}>
              <Icon name="pin" size={15} />{s.pinned ? "取消置顶" : "置顶"}
            </button>
            {unreadScope && <button disabled={!!activity.current?.reading && activity.pending} onClick={() => {
              if (activity.current?.reading) void activity.mark(s.session_id, unread ? "read" : "unread");
              else manualUnread.update(unreadScope, s.session_id, true);
              setMenuCardId(null); setLifting(false);
            }}><Icon name="message" size={15} />{unread ? "标记为已读" : "标记为未读"}</button>}
            {space === "code" && engine === "antigravity" && !isArchived && s.antigravity_can_fork && onForkGemini && (
              <button disabled={archiveBlocked || sessionBusy || forkPending} onClick={() => {
                setMenuCardId(null); setLifting(false); onForkGemini(s);
              }} title="在同一账号和目录下复制完整对话">
                <Icon name="branch" size={15} />派生新会话
              </button>
            )}
            {space === "code" && capabilities.forkWorktree && (
              <button onClick={() => doForkWorktree(s)} disabled={maintenance || forkBlocked}
                title={maintenance ? "设备正在更新" : forkBlocked ? "请等待当前任务结束" : "从当前 Git HEAD 创建新工作树"}>
                <Icon name="branch" size={15} />派生到新工作树…
              </button>
            )}
            {space === "code" && capabilities.migrate && (
              <button onClick={() => doMigrate(s)} disabled={maintenance || migrationBlocked}
                title={maintenance ? "设备正在更新" : migrationBlocked
                  ? "请等待当前任务结束"
                  : "保留对话历史并在另一目录继续"}>
                <Icon name="folder-open" size={15} />迁移到目录…
              </button>
            )}
            <button onClick={() => doCopyId(s)}><Icon name={copiedId === s.session_id ? "check" : "copy"} size={15} />{copiedId === s.session_id ? "已复制" : "复制 session ID"}</button>
            {capabilities.archive && (isArchived ? (
              <button disabled={maintenance} onClick={() => doArchive(s, false)}><Icon name="archive" size={15} />{hidesLocally ? "恢复显示" : "取消归档"}</button>
            ) : (
              <button onClick={() => doArchive(s, true)} disabled={archiveBlocked}
                title={maintenance ? "设备正在更新" : archiveBlocked
                  ? (hidesLocally ? "请停止当前任务并清空排队后再隐藏" : "请停止当前任务并清空排队后再归档")
                  : hidesLocally ? "从 CC Remote 侧栏隐藏" : "归档会话"}>
                <Icon name="archive" size={15} />{hidesLocally ? "隐藏会话" : "归档"}
              </button>
            ))}
            {capabilities.delete
                && canDeleteSidebarSession(engine, space, isArchived) && (
              <button disabled={deleteBlocked} className="danger" onClick={() => doDelete(s)}
                title={maintenance ? "设备正在更新" : deleteBlocked ? "会话空闲后可删除" : undefined}>
                <Icon name="trash" size={15} />{space === "work" ? "删除工作" : "删除会话"}
              </button>
            )}
          </SessionCardMenu>
        )}
      </div>
    );
  };

  const renderGroup = (key: string, items: SessionInfo[], label?: string) => {
    const isCollapsed = collapsed[key];
    const title = label || (space === "work"
      ? ({ today: "今天", yesterday: "昨天", week: "最近 7 天", older: "更早" }[key] ?? "更早")
      : basename(key));
    const isCodeDirectoryGroup = space === "code" && !label;
    const canAdd = isCodeDirectoryGroup && !!key;
    const showDirectoryPath = isCodeDirectoryGroup && !!key;
    const directoryExpanded = !!expandedDirectories[key];
    const visibleItems = isCodeDirectoryGroup
      ? visibleDirectorySessions(items, directoryExpanded, false)
      : items;
    const hiddenCount = items.length - visibleItems.length;
    return (
      <div key={key || "other"} className="sgroup-wrap">
        <div className="sgroup-head">
          <button className={"sgroup-toggle" + (isCollapsed ? " collapsed" : "")}
            aria-label={showDirectoryPath ? `${title}，${key}` : undefined}
            onClick={() => toggleGroup(key)}>
            <span className={"sgroup-icon " + (isCodeDirectoryGroup ? "folder-icon" : "chev")}>
              <Icon name={isCodeDirectoryGroup ? (isCollapsed ? "folder" : "folder-open") : "chev"}
                size={isCodeDirectoryGroup ? 15 : 13} />
            </span>
            <span className="label">{title}</span>
            <span className="count">{items.length}</span>
          </button>
          {canAdd && (
            <button className="sgroup-add" title={`${title} 目录操作`} aria-label={`${title} 目录操作`}
              aria-expanded={menuDirectory === key} aria-haspopup="menu"
              onClick={(event) => {
                event.stopPropagation(); directoryAnchor.current = event.currentTarget;
                setMenuCardId(null); setLifting(false);
                setMenuDirectory(current => current === key ? null : key);
              }}>
              <Icon name="dots" size={16} />
            </button>
          )}
          {menuDirectory === key && <SessionCardMenu anchor={directoryAnchor} onClose={closeMenu}>
            <div className="card-menu-account"><span>{profileFilter === "all" ? "全部账号" : accountProfiles.find(profile => profile.id === profileFilter)?.label ?? profileFilter}</span></div>
            <button disabled={maintenance} onClick={() => { closeMenu(); onNewInDir(key, profileFilter === "all" ? undefined : profileFilter); }}>
              <Icon name="plus" size={15} />新建会话
            </button>
            {!isCodeOnlyEngine(engine) && onDirectoryAction && <>
              <div className="directory-menu-divider" />
              <button disabled={maintenance} onClick={() => { closeMenu(); onDirectoryAction(key, "archive", profileFilter === "all" ? undefined : profileFilter); }}>
                <Icon name="archive" size={15} />归档目录会话…
              </button>
              <button disabled={maintenance} className="danger" onClick={() => { closeMenu(); onDirectoryAction(key, "delete", profileFilter === "all" ? undefined : profileFilter); }}>
                <Icon name="trash" size={15} />删除目录会话…
              </button>
            </>}
          </SessionCardMenu>}
          {showDirectoryPath && <span className="sgroup-path-tip" role="tooltip">{key}</span>}
        </div>
        {!isCollapsed && <div className="sgroup-items">
          {visibleItems.map(renderCard)}
          {isCodeDirectoryGroup && items.length > 5 && (
            <button className="sgroup-more" onClick={(event) => {
              event.stopPropagation();
              setExpandedDirectories((current) => ({
                ...current, [key]: !directoryExpanded,
              }));
            }}>
              {directoryExpanded ? "收起" : `展开其余 ${hiddenCount} 个会话`}
            </button>
          )}
        </div>}
      </div>
    );
  };

  return (
    <>
      <div className={"scrim-side" + (open ? " show" : "")} onClick={onClose} />
      <aside ref={sidebarRef} className={"sessions" + (open ? " show" : "")} data-layout={sessionLayout} inert={!open} aria-hidden={!open}>
        {/* Fade a sibling surface, never the native list scroller's ancestors. */}
        <div className="s-fade" aria-hidden="true" />
        {/* Keep the contents stable while the shell animates both surfaces. */}
        <div className="s-inner">
          <SearchToolbar onClose={onClose} space={space} onSpaceChange={onSpaceChange}
            open={open && !search} disabled={isCodeOnlyEngine(engine)}
            onSearch={() => { closeMenu(); setSearch({ scope: searchScope }); }} />
          {showProfileManagement && (
            <div className="codex-profile-filter" role="group"
              aria-label={`筛选 ${ENGINE_LABELS[engine]} 账号`}>
              <button className={profileFilter === "all" ? "active" : ""}
                onClick={() => setProfileFilter("all")}>全部</button>
              {accountProfiles.map((profile) => (
                (() => {
                  const presentation = codexProfilePresentation(
                    accountProfiles, defaultAccountProfileId, profile.id, engine === "antigravity");
                  return (
                    <button key={profile.id}
                      className={profileFilter === profile.id ? "active" : ""}
                      onClick={() => setProfileFilter(profile.id)}
                      title={profile.error ?? presentation?.fullLabel ?? profile.label}>
                      {presentation && (
                        <i className={`profile-tone tone-${presentation.tone}`} />
                      )}
                      {presentation?.fullLabel ?? profile.label}
                    </button>
                  );
                })()
              ))}
            </div>
          )}
          <div className="s-lists">
            <div className="s-scroll" onClick={closeMenu} onScrollCapture={cancelPress}>
              {!!activity.current?.recovery.length && <Suspense fallback={null}>
                <DshRecovery key={profileScopeKey + activity.current.generation} activity={activity} sessions={sessions} />
              </Suspense>}
              {activity.error && <p role="alert" className="s-group">{activity.error}</p>}
              {filtered.length === 0 && <div className="s-group">{sessions.length === 0 ? "暂无会话" : "无匹配"}</div>}
              {pinned.length > 0 && renderGroup("__pinned__", pinned, "置顶")}
              {groupKeys.map((k) => renderGroup(k, groups[k]))}
              {archived.length > 0 && renderGroup("archived", archived, engine === "antigravity" ? "已隐藏" : "已归档")}
              <div className={"s-lift-scrim" + (lifting ? " show" : "")} onClick={closeMenu} />
            </div>
            <RecentSessions sidebarOpen={open} scopeKey={JSON.stringify([profileScopeKey, profileFilter])}
              sessions={filtered} activeSessionId={activeSessionId} onSelect={selectSession} />
          </div>
          <div className="s-foot">
            <button disabled={maintenance} title={maintenance ? "设备正在更新" : undefined} className="newbtn" onClick={() => onNew(
              engine === "antigravity" && profileFilter !== "all" ? profileFilter : newWorkProfileForSidebarFilter(
                engine, space, profileFilter,
              ),
            )}><Icon name="plus" size={19} />{space === "work" ? "新对话" : "新会话"}</button>
          </div>
        </div>
        {open && <PanelResizer side="sidebar" ariaLabel="调整会话栏宽度" />}
      </aside>
      {search?.scope === searchScope && <Suspense fallback={null}>
        <SessionSearch engine={engine} space={space} machineId={machineId ?? "default"}
          prior={search.prior} sessions={filtered} account={accountName} title={sessionTitle}
          readSearch={readSearch} searchMode={searchMode === "loading" ? undefined : searchMode}
          requestSearchMode={requestSearchMode} readDsh={readDsh} dshSid={activeSessionId ?? sessions[0]?.session_id}
          onSelect={selectSession} onDshSearch={onDshSearch}
          close={next => {
            if (next) {
              window.clearTimeout(bookmarkTimer.current);
              bookmark.current = next;
              // The back link keeps a single short-lived result, never persisted.
              bookmarkTimer.current = window.setTimeout(() => {
                if (bookmark.current === next) bookmark.current = { ...next, snapshot: undefined };
              }, 60_000);
            }
            setSearch(null);
          }} />
      </Suspense>}
    </>
  );
}
