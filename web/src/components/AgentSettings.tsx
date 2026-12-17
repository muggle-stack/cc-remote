import {
  createContext, useCallback, useContext, useLayoutEffect, useMemo, useSyncExternalStore,
  type ReactNode, type RefObject,
} from "react";
import type { AgentRuntimeSettings, AgentSettings } from "../protocol";
import { uuid } from "../util";
import type { RelayWs } from "../ws";
import { PanelVisible } from "../right-panel-presentation";

type Listener = (reply: AgentSettings) => void;
const MAX_FINAL_READS = 3; // Final observation plus two retries for a late transcript.
const MAX_SCAN_PAGES = 128; // Bound continuations even if the source keeps changing.

// One batch for mounted cards, shared by the timeline, task list and detail.
// Labels never open detail pages, claim a turn or populate conversation caches.
function createStore(sid: string, ws: RelayWs) {
  const values = new Map<string, AgentRuntimeSettings>();
  const listeners = new Map<string, Map<() => void, boolean>>();
  const queue = new Set<string>();
  const requests = new Map<string, string>();
  const finalReads = new Map<string, { attempts: number; pages: number }>();
  let interval: ReturnType<typeof setInterval> | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  function incomplete(id: string) {
    const value = values.get(id);
    return !value?.model || !value.effort;
  }
  function hasRunningCard(id: string) {
    return Array.from(listeners.get(id)?.values() ?? []).some(Boolean);
  }
  function enqueue(id: string) {
    queue.add(id);
    timer ??= setTimeout(flush, 60);
  }
  function flush() {
    timer = undefined;
    if (document.hidden) return;
    const ids = Array.from(queue).slice(0, 32);
    if (!ids.length) return;
    const requestId = uuid();
    for (const id of ids) {
      queue.delete(id);
      requests.set(id, requestId);
      if (!hasRunningCard(id)) {
        const reads = finalReads.get(id) ?? { attempts: 0, pages: 0 };
        reads.attempts++;
        finalReads.set(id, reads);
      }
    }
    ws.sendGetAgentSettings(sid, ids, requestId);
    if (queue.size) timer = setTimeout(flush, 100);
  }
  function refresh(event?: Event) {
    if (document.hidden) return;
    for (const id of listeners.keys()) {
      // Reopening the tab must not supersede a pending read. The periodic
      // refresh still recovers requests lost when the connection dropped.
      if (event && requests.has(id)) continue;
      if (hasRunningCard(id) || (incomplete(id) && (finalReads.get(id)?.attempts ?? 0) < MAX_FINAL_READS)) {
        enqueue(id);
      }
    }
  }
  // Share one early retry across cards. Use the regular refresh for the last
  // attempt, since some engines never record both settings.
  function retryAfterFlush() {
    retryTimer = undefined;
    if (document.hidden) return;
    for (const [id, reads] of finalReads) {
      if (reads.attempts <= 1 && !requests.has(id) && incomplete(id)) enqueue(id);
    }
  }
  return {
    get: (id: string) => values.get(id),
    subscribe(id: string, running: boolean, notify: () => void) {
      const active = listeners.get(id) ?? new Map<() => void, boolean>();
      listeners.set(id, active);
      active.set(notify, running);
      if (running) finalReads.delete(id);
      if (active.size === 1) enqueue(id);
      interval ??= setInterval(refresh, 15000);
      return () => {
        active.delete(notify);
        if (running && active.size && !hasRunningCard(id)) enqueue(id);
        if (!active.size) {
          queue.delete(id);
          requests.delete(id);
          finalReads.delete(id);
          values.delete(id);
          listeners.delete(id);
          if (!listeners.size) {
            clearInterval(interval);
            interval = undefined;
            clearTimeout(retryTimer);
            retryTimer = undefined;
          }
        }
      };
    },
    receive(reply: AgentSettings) {
      if (reply.session_id !== sid) return;
      for (const [id, request] of requests) {
        if (reply.request_id !== request) continue;
        requests.delete(id);
        const value = Object.hasOwn(reply.items, id) ? reply.items[id] : {};
        const prior = values.get(id);
        values.set(id, value);
        const reads = finalReads.get(id);
        if (reads) {
          // A budget-limited page has no final observation yet. Only the
          // matching reply can extend this card's normal retry window.
          if (reply.scanning?.includes(id) && reads.pages < MAX_SCAN_PAGES) {
            reads.pages++;
            reads.attempts = 0;
          }
          if (!incomplete(id)) queue.delete(id);
          else if (reads.attempts <= 1) retryTimer ??= setTimeout(retryAfterFlush, 1000);
        }
        if (prior?.model !== value.model || prior?.effort !== value.effort) {
          listeners.get(id)?.forEach((_, notify) => notify());
        }
      }
    },
    connect() {
      document.addEventListener("visibilitychange", refresh);
      return () => {
        clearInterval(interval);
        interval = undefined;
        clearTimeout(timer);
        timer = undefined;
        clearTimeout(retryTimer);
        retryTimer = undefined;
        document.removeEventListener("visibilitychange", refresh);
      };
    },
  };
}

const AgentSettingsContext = createContext<ReturnType<typeof createStore> | null>(null);

export function AgentSettingsProvider({ sid, ws, listener, children }: {
  sid: string | null; ws: RelayWs | null; listener: RefObject<Listener | null>; children: ReactNode;
}) {
  const store = useMemo(() => sid && ws ? createStore(sid, ws) : null, [sid, ws]);
  useLayoutEffect(() => {
    if (!store) return;
    listener.current = store.receive;
    const disconnect = store.connect();
    return () => { listener.current = null; disconnect(); };
  }, [store, listener]);
  return <AgentSettingsContext.Provider value={store}>{children}</AgentSettingsContext.Provider>;
}

export function WithoutAgentSettings({ children }: { children: ReactNode }) {
  return <AgentSettingsContext.Provider value={null}>{children}</AgentSettingsContext.Provider>;
}

export function AgentSettingsLabel({ runId, running }: {
  runId?: string; running?: boolean;
}) {
  const store = useContext(AgentSettingsContext);
  const visible = useContext(PanelVisible);
  const subscribe = useCallback((notify: () => void) =>
    runId && visible && store ? store.subscribe(runId, !!running, notify) : () => {},
  [runId, visible, store, running]);
  const value = useSyncExternalStore(subscribe,
    () => runId ? store?.get(runId) : undefined, () => undefined);
  return <span className="agent-settings">
    <span title={value?.model ?? undefined}>{value?.model || "模型未知"}</span>
    <span>{value?.effort || "强度未知"}</span>
  </span>;
}
