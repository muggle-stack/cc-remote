import { useEffect, useMemo, useState } from "react";
import type { ProcessBlock } from "./domain/conversation";
import type { AsyncQuestionSource } from "./use-async-question-dismissals";

// The dock also contains live jobs, agents and pending receipts. Only the
// terminal async-task rows left by the Wrapper are attention notices.
export function isTaskAlert(process: ProcessBlock): boolean {
  return process.processKind === "task" && process.item_id.startsWith("async-task:")
    && !process.task_notification && (process.status === "succeeded" || process.status === "failed"
      || process.status === "cancelled" || process.status === "interrupted" || process.status === "declined");
}

function reviewRef(process: ProcessBlock) {
  return { item_id: process.item_id, status: process.status, started_ms: process.startedTs ?? null,
    turn_id: process.turn_id ?? null };
}

function reviewKey(scope: string, ref: ReturnType<typeof reviewRef>): string {
  // Reconciliation rewrites updated_at even when nothing changes. Identify the
  // outcome by execution and callback. Keep the pre-sync local key format.
  return JSON.stringify([scope, ref.item_id, ref.status, ref.started_ms, ref.turn_id]);
}

export function taskAlertKey(scope: string | undefined, process: ProcessBlock): string | null {
  return scope && isTaskAlert(process) ? reviewKey(scope, reviewRef(process)) : null;
}

const STORAGE_KEY = "cc_remote_reviewed_task_alerts_v1";
const LIMIT = 256;

function readReviewedAlerts(): Set<string> {
  try {
    const rows: unknown = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "[]");
    if (Array.isArray(rows)) return new Set(rows.slice(-LIMIT).filter(key => typeof key === "string"));
  } catch { /* Storage may be unavailable or corrupt. */ }
  return new Set();
}

function remember(key: string, current: Set<string>): Set<string> {
  const latest = new Set([...current, ...readReviewedAlerts(), key]);
  const rows = [...latest].slice(-LIMIT);
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(rows)); }
  catch { /* The current view can still acknowledge this alert. */ }
  return new Set(rows);
}

interface ReviewBinding {
  scope: string;
  url: string;
  account: string;
}

interface ReviewSnapshot {
  binding: ReviewBinding;
  keys: Set<string>;
  localOnly: boolean;
}

const REFRESH_MS = 5000;

export function useTaskAlertReviews(
  scope: string | undefined, source: AsyncQuestionSource | undefined, processes: ProcessBlock[], visible: boolean,
) {
  const [local, setLocal] = useState(readReviewedAlerts);
  const [snapshot, setSnapshot] = useState<ReviewSnapshot | null>(null);
  const alerts = processes.filter(isTaskAlert).map(reviewRef);
  const { machineId, sessionId, space, account } = source ?? {};
  const enabled = visible && alerts.length > 0;
  const binding = useMemo(() => {
    if (!enabled || !scope || !machineId || !sessionId || space !== "code" || account === undefined) return null;
    const query = new URLSearchParams({ machine_id: machineId, session_id: sessionId, space });
    return { scope, url: "/api/task-alert-reviews?" + query, account: encodeURIComponent(JSON.stringify(account)) };
  }, [enabled, scope, machineId, sessionId, space, account]);
  const current = snapshot?.binding === binding ? snapshot : null;
  // Import old local reviews only when an exact matching task is present.
  // Never forward storage entries, commands or task descriptions to the Relay.
  const outstanding = binding && !current?.localOnly
    ? alerts.filter(ref => !current?.keys.has(reviewKey(binding.scope, ref))) : [];
  const pending = binding ? outstanding.filter(ref => local.has(reviewKey(binding.scope, ref))) : [];
  const needsSync = outstanding.length > 0;
  const body = JSON.stringify({ reviewed: pending });
  const writing = pending.length > 0;

  useEffect(() => {
    if (!binding || !needsSync) return;
    let disposed = false;
    let inFlight = false;
    const reload = async () => {
      if (inFlight || document.hidden) return;
      inFlight = true;
      let keys = new Set<string>();
      let localOnly = false;
      try {
        const response = await fetch(binding.url, {
          method: "POST", credentials: "same-origin", cache: "no-store", keepalive: writing,
          headers: { "X-CC-Remote-Task-Account": binding.account, "Content-Type": "application/json" },
          body, signal: AbortSignal.timeout(REFRESH_MS),
        });
        localOnly = response.status === 404;
        const data = response.ok ? (await response.json()).reviewed : null;
        if (Array.isArray(data)) keys = new Set(data.map(ref => reviewKey(binding.scope, ref)));
      } catch { /* Retain local reviews and retry when connectivity returns. */ }
      finally {
        inFlight = false;
      }
      if (disposed) return;
      // A failed first read falls back to local reviews. A later stale read
      // cannot undo a confirmed review or erase a newer browser's update.
      setSnapshot(previous => {
        if (previous?.binding !== binding) return { binding, keys, localOnly };
        const added = [...keys].filter(key => !previous.keys.has(key));
        if (!added.length && previous.localOnly === localOnly) return previous;
        return { binding, keys: new Set([...previous.keys, ...added]), localOnly };
      });
    };
    void reload();
    const timer = window.setInterval(reload, REFRESH_MS);
    document.addEventListener("visibilitychange", reload);
    window.addEventListener("focus", reload);
    window.addEventListener("online", reload);
    return () => {
      disposed = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", reload);
      window.removeEventListener("focus", reload);
      window.removeEventListener("online", reload);
    };
  }, [binding, body, needsSync, writing]);

  return {
    // Hold only terminal alerts during the first read. Never delay live work.
    hidden: (key: string) => local.has(key) || (binding !== null && !current) || current?.keys.has(key) === true,
    review: (key: string) => setLocal(remember(key, local)),
  };
}
