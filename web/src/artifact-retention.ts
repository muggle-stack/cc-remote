import type { Action, AppState, Artifact } from "./reducer";
import { WEB_RESOURCE_PROFILES } from "./resource-profiles.ts";

// In-memory, device-local reading state. Closing a preview still closes it;
// navigating away parks it under the parent conversation that owned the view.
const MAX_RETAINED_PREVIEWS = WEB_RESOURCE_PROFILES.performance.previews;
const ARTIFACT_EVENTS = new Set([
  "file_preview", "diff_report", "preview_asset", "file_save_result",
  "preview_authorization_required", "preview_authorization_result",
  "artifact_invalidated", "history_invalidated", "session_migrated",
  "rollback_result", "replay_start", "error",
]);

function awaitingConfirmation(item: Artifact) {
  return item.saving || item.authorization?.status === "submitting"
    || Object.values(item.assets ?? {}).some(asset => asset.authorization?.status === "submitting");
}

function trimPreviews(retained: Record<string, Artifact>, limit: number) {
  const entries = Object.entries(retained);
  let excess = entries.length - limit;
  if (excess <= 0) return retained;
  // Keep request IDs alive across navigation as well as budget changes.
  const keep = entries.filter(([, item]) => {
    if (!excess || item.loading || awaitingConfirmation(item)
        || Object.values(item.assets ?? {}).some(asset => asset.loading)) return true;
    excess--;
    return false;
  });
  // A device can stop answering. At the absolute cap prefer dropping an
  // outstanding read over losing the result of a save or an authorization.
  while (keep.length > MAX_RETAINED_PREVIEWS) {
    const read = keep.findIndex(([, item]) => !awaitingConfirmation(item));
    keep.splice(Math.max(0, read), 1);
  }
  return keep.length === entries.length ? retained : Object.fromEntries(keep);
}

export function reduceWithRetainedArtifacts(
  state: AppState, action: Action,
  reduceCurrent: (state: AppState, action: Action) => AppState,
  limit: number = MAX_RETAINED_PREVIEWS,
): AppState {
  const next = reduceCurrent(state, action);
  if (action.type === "reset") return next;
  if (action.type === "prune_runtimes" && action.budget && next.retainedArtifacts) {
    const retainedArtifacts = trimPreviews(next.retainedArtifacts, action.budget.previews);
    return retainedArtifacts === next.retainedArtifacts ? next : { ...next, retainedArtifacts };
  }
  const event = action.type === "event" ? action.event : null;
  const navigation = action.type === "focus_session"
    || action.type === "restore_session_list"
    || action.type === "clear_session_list"
    || action.type === "enter_new_chat"
    || event?.type === "session_focus";
  if (navigation) {
    const retained = { ...state.retainedArtifacts };
    if (state.focusedSid && state.artifact) {
      delete retained[state.focusedSid];
      retained[state.focusedSid] = state.artifact;
    }
    const sid = next.newChat ? null : next.focusedSid;
    const artifact = sid ? retained[sid] ?? null : null;
    if (sid) delete retained[sid];
    return { ...next, artifact, retainedArtifacts: trimPreviews(retained, limit) };
  }
  if (!event || !state.retainedArtifacts) return next;
  if (event.type === "session_rekey") {
    const retained: Record<string, Artifact> = {};
    for (const [sid, artifact] of Object.entries(state.retainedArtifacts)) {
      retained[sid === event.old_key ? event.session_id : sid] = artifact.sid === event.old_key
        ? { ...artifact, sid: event.session_id } : artifact;
    }
    return { ...next, retainedArtifacts: retained };
  }
  if (!ARTIFACT_EVENTS.has(event.type)) return next;
  let retained = state.retainedArtifacts;
  for (const [sid, artifact] of Object.entries(state.retainedArtifacts)) {
    // Reuse the existing exact request/session checks, including invalidation.
    // Only the artifact result is retained; lifecycle effects run once above.
    const updated = reduceCurrent({ ...state, artifact }, action).artifact;
    if (updated === artifact) continue;
    if (retained === state.retainedArtifacts) retained = { ...retained };
    if (updated) retained[sid] = updated;
    else delete retained[sid];
  }
  return retained === state.retainedArtifacts ? next : { ...next, retainedArtifacts: trimPreviews(retained, limit) };
}
