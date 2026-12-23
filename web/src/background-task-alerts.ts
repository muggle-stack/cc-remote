import type { ProcessBlock } from "./domain/conversation";

// The dock also contains live jobs, agents and pending receipts. Only the
// terminal async-task rows left by the Wrapper are attention notices.
export function isTaskAlert(process: ProcessBlock): boolean {
  return process.processKind === "task" && process.item_id.startsWith("async-task:")
    && !process.task_notification && (process.status === "succeeded" || process.status === "failed"
      || process.status === "cancelled" || process.status === "interrupted" || process.status === "declined");
}

export function taskAlertKey(scope: string | undefined, process: ProcessBlock): string | null {
  if (!scope || !isTaskAlert(process)) return null;
  // Reconciliation rewrites updated_at even when nothing changes. Identify the
  // outcome by execution and callback, never by poll time or task contents.
  return JSON.stringify([scope, process.item_id, process.status, process.startedTs, process.turn_id]);
}

const STORAGE_KEY = "cc_remote_reviewed_task_alerts_v1";
const LIMIT = 256;

export function readReviewedAlerts(): Set<string> {
  try {
    const rows: unknown = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "[]");
    if (Array.isArray(rows)) return new Set(rows.slice(-LIMIT).filter(key => typeof key === "string"));
  } catch { /* Storage may be unavailable or corrupt. */ }
  return new Set();
}

export function reviewAlert(key: string, current: Set<string>): Set<string> {
  const latest = new Set([...current, ...readReviewedAlerts(), key]);
  const rows = [...latest].slice(-LIMIT);
  try { localStorage.setItem(STORAGE_KEY, JSON.stringify(rows)); }
  catch { /* The current view can still acknowledge this alert. */ }
  return new Set(rows);
}
