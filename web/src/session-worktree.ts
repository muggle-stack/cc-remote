import type { Engine, SessionInfo, Space, State } from "./protocol";

export const WORKTREE_FORK_NAME_MAX = 80;

export interface SessionMenuCapabilities {
  rename: boolean;
  archive: boolean;
  forkWorktree: boolean;
  migrate: boolean;
  delete: boolean;
}

export interface PendingWorktreeFork {
  requestId: string;
  parentSessionId: string;
}

export interface PendingSessionFork extends PendingWorktreeFork {
  forkPointId?: string;
  engine: Engine;
}

export interface PendingSessionMigration {
  requestId: string;
  sessionId: string;
}

export interface ForkFocusLease {
  requestId: string;
  parentSessionId: string;
  childSessionId: string;
  engine: Engine;
  space: "code";
  machineId: string;
  cwd: string;
  gitBranch?: string | null;
  claudeProfileId?: string | null;
  codexProfileId?: string | null;
  antigravityProfileId?: string | null;
  refreshAt: number;
}

export const FORK_FOCUS_REFRESH_MS = 15_000;

export function forkFocusLeaseSession(
  lease: ForkFocusLease | null,
  sessions: readonly SessionInfo[],
  machineId: string,
  engine: Engine,
  space: "code" | "work",
): SessionInfo | null {
  if (!lease || lease.machineId !== machineId || lease.engine !== engine
      || lease.space !== space
      || sessions.some((session) => (
        session.session_id === lease.childSessionId
      ))) return null;
  return {
    session_id: lease.childSessionId,
    summary: "派生会话",
    cwd: lease.cwd,
    git_branch: lease.gitBranch,
    engine: lease.engine,
    space: lease.space,
    forked_from_id: lease.parentSessionId,
    ...(lease.claudeProfileId
      ? { claude_profile_id: lease.claudeProfileId } : {}),
    ...(lease.antigravityProfileId
      ? { antigravity_profile_id: lease.antigravityProfileId } : {}),
    ...(lease.codexProfileId
      ? { codex_profile_id: lease.codexProfileId } : {}),
    state: "idle",
    provisional_fork: true,
  };
}

export function withoutForkFocusPlaceholder(
  sessions: readonly SessionInfo[],
  lease: ForkFocusLease | null,
): SessionInfo[] {
  if (!lease) return [...sessions];
  return sessions.filter((session) => !(
    session.provisional_fork
    &&
    session.session_id === lease.childSessionId
    && session.forked_from_id === lease.parentSessionId
    && session.engine === lease.engine
    && (session.space ?? "code") === lease.space
  ));
}

export function sessionMenuCapabilities(session: SessionInfo): SessionMenuCapabilities {
  return {
    rename: true,
    archive: true,
    forkWorktree: session.engine === "codex" && session.tag !== "archived",
    migrate: session.engine === "codex" && session.space !== "work"
      && session.tag !== "archived",
    delete: canDeleteSidebarSession(session.engine ?? "claude", session.space ?? "code", session.tag === "archived"),
  };
}

export function canDeleteSidebarSession(
  engine: Engine,
  space: Space,
  _archived: boolean,
): boolean {
  return engine !== "dsh" && (engine !== "antigravity" || space === "code");
}

export function isWorktreeForkBlockedByState(state?: State | null): boolean {
  return state === "running" || state === "interrupting";
}

export function isSessionMigrationBlockedByState(state?: State | null): boolean {
  return state === "running"
    || state === "interrupting"
    || state === "draining";
}

export function isSessionArchiveBlockedByState(state?: State | null): boolean {
  return state === "running"
    || state === "interrupting"
    || state === "draining";
}

export function isSessionDeleteBlockedByState(state?: State | null): boolean {
  return isWorktreeForkBlockedByState(state) || state === "draining";
}

export function normalizeWorktreeForkName(value: string): string {
  return value.trim();
}

export function isWorktreeForkNameValid(value: string): boolean {
  const normalized = normalizeWorktreeForkName(value);
  return normalized.length > 0 && normalized.length <= WORKTREE_FORK_NAME_MAX;
}

export function matchesWorktreeForkRequest(
  pending: PendingWorktreeFork | null,
  requestId: string | null | undefined,
  parentSessionId?: string | null,
): boolean {
  return pending !== null
    && requestId === pending.requestId
    && (parentSessionId == null || parentSessionId === pending.parentSessionId);
}

export function matchesSessionForkRequest(
  pending: PendingSessionFork | null,
  requestId: string | null | undefined,
  parentSessionId?: string | null,
  forkPointId?: string | null,
): boolean {
  return matchesWorktreeForkRequest(pending, requestId, parentSessionId)
    && (forkPointId == null || forkPointId === pending!.forkPointId);
}

export function matchesSessionMigrationRequest(
  pending: PendingSessionMigration | null,
  requestId: string | null | undefined,
  sessionId?: string | null,
): boolean {
  return pending !== null
    && requestId === pending.requestId
    && (sessionId == null || sessionId === pending.sessionId);
}

export function reconcileOpenMigrationSession(
  openSession: SessionInfo | null,
  sessions: SessionInfo[],
  requestPending: boolean,
): SessionInfo | null {
  if (openSession === null || requestPending) return openSession;
  const current = sessions.find(
    (session) => session.session_id === openSession.session_id,
  );
  if (!current || current.cwd === openSession.cwd) return openSession;
  return current;
}

export function isTerminalSessionMigrationError(code: string): boolean {
  return code !== "wrapper_offline";
}

export function canForkTurn<T extends { done: boolean; forkPointId?: string; forkAvailable?: boolean }>(
  engine: Engine,
  turn: T,
): turn is T & { done: true; forkPointId: string } {
  return (engine === "claude" || engine === "codex" || engine === "dsh"
      || (engine === "antigravity" && /^agy-point-[0-9a-f]{32}$/.test(turn.forkPointId ?? "")))
    && turn.done && !!turn.forkPointId && turn.forkAvailable !== false;
}

/** Provisional errors keep the reliable command and its UI ownership pending.
 * `fork_reconciling` means app-server may have committed the mutation, so the
 * same request id is being reconciled and the user must not launch a second. */
export function isTerminalWorktreeForkError(code: string): boolean {
  return code !== "wrapper_offline" && code !== "fork_reconciling";
}
