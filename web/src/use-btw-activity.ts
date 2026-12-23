import { useEffect, useEffectEvent, useRef } from "react";
import { readNotificationMode, type NotificationMode } from "./notification-mode";
import { encodeNotificationRoute } from "./notification-route";
import { ENGINE_LABELS, type Engine, type Space, type State } from "./protocol";
import type { AppState, BtwChat, SessionRuntime } from "./reducer";
import { safeDisplayName } from "./turn-notification";
import { uuid } from "./util";

export function btwActivity(chat: BtwChat, runtime?: SessionRuntime): State {
  // BtwSync seeds runtime.state. During a rebuild only the last complete
  // view can speak for the child, not an intermediate replayed idle frame.
  const view = runtime?.replaying ? runtime.btwReplayView : runtime;
  const state = view?.state ?? chat.state;
  if (state !== "idle") return state;
  // A terminal async-task receipt can remain in the dock until reviewed.
  // Snapshot rows have done=false even when the worker has already exited.
  const backgroundWork = runtime?.backgroundProcesses.some(item =>
    item.processKind !== "task" || !item.item_id.startsWith("async-task:")
    || item.task_notification || item.status === "running" || item.status === "pending" || item.status === "unknown");
  return view?.mirroredRunning || backgroundWork ? "running" : "idle";
}

export function useBtwActivity(
  state: AppState, machineId: string, engine: Engine, space: Space,
  online: boolean, authed: boolean, mode: NotificationMode,
  liveStates: Record<string, State>, background: Record<string, number>,
): ReadonlySet<string> {
  const busy = new Set<string>();
  const replaying = new Set<string>();
  for (const [parent, group] of Object.entries(state.btwByParentSid)) {
    for (const chat of group.chats) {
      const runtime = state.runtimes[chat.sid];
      if (runtime?.replaying) replaying.add(parent);
      if (btwActivity(chat, runtime) !== "idle") busy.add(parent);
    }
  }
  const visible = new Set<string>();
  const eligible = new Set<string>();
  for (const parent of state.sessions) {
    const sid = parent.session_id;
    if (!busy.has(sid) || parent.tag === "archived" || liveStates[sid] !== "idle" || background[sid]) continue;
    if (!state.btwByParentSid[sid].chats.some(chat => chat.engine === (parent.engine ?? engine))) continue;
    visible.add(sid);
    if (!replaying.has(sid) && !state.runtimes[sid]?.replaying) eligible.add(sid);
  }

  // One reminder per uninterrupted period of side-chat work on a parent.
  // Hiding the badge for a busy parent must not re-arm the notification.
  const shown = useRef(new Map<string, Set<string>>());
  const signature = JSON.stringify([[...busy], [...eligible], [...replaying]]);
  const refresh = useEffectEvent(() => {
    const sent = shown.current.get(machineId) ?? new Set<string>();
    shown.current.set(machineId, sent);
    for (const sid of sent) if (!busy.has(sid) && !replaying.has(sid)) sent.delete(sid);
    return [...eligible].some(sid => !sent.has(sid));
  });
  const deliver = useEffectEvent((registration: ServiceWorkerRegistration) => {
    const current = readNotificationMode(localStorage);
    const sent = shown.current.get(machineId);
    if (!sent || !document.hidden || !online || !authed || !state.btwCatalogReady || current === "off"
        || Notification.permission !== "granted") return;
    for (const sid of eligible) {
      if (sent.has(sid)) continue;
      const parent = state.sessions.find(session => session.session_id === sid);
      if (!parent || parent.tag === "archived") continue;
      const harness = parent.engine ?? engine;
      const route = current === "session" ? {
        machine_id: machineId, session_id: sid, engine: harness, space: parent.space ?? space,
      } : null;
      const title = route ? safeDisplayName(parent.summary) ?? `${ENGINE_LABELS[harness]} 会话` : "cc-remote";
      sent.add(sid);
      void registration.showNotification(title, {
        body: "侧聊仍在后台运行", icon: "/icon-192.png", badge: "/favicon.svg",
        // Replace the parent's visible card, but deduplicate clicks only within this reminder.
        tag: route ? `btw-running-${machineId}-${sid}` : undefined,
        data: route ? { url: encodeNotificationRoute(route), route, notification_id: uuid() }
          : { url: "/", route: null },
      }).catch(() => sent.delete(sid));
    }
  });
  useEffect(() => {
    if (!authed) { shown.current.clear(); return; }
    // An empty local reset during reconnect is not proof the work finished.
    if (!online || !state.btwCatalogReady || !refresh() || mode === "off" || typeof Notification === "undefined") return;
    let cancelled = false;
    const notify = () => {
      if (!document.hidden || Notification.permission !== "granted") return;
      void navigator.serviceWorker?.ready.then(registration => {
        if (!cancelled) deliver(registration);
      }).catch(() => undefined);
    };
    notify();
    document.addEventListener("visibilitychange", notify);
    return () => {
      cancelled = true;
      document.removeEventListener("visibilitychange", notify);
    };
  }, [authed, online, machineId, mode, signature, state.btwCatalogReady]);
  return visible;
}
