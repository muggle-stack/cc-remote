import {
  createContext, useCallback, useContext, useLayoutEffect, useMemo, useSyncExternalStore,
  type ReactNode, type RefObject,
} from "react";
import type { AgentRuntimeSettings, AgentSettings } from "../protocol";
import { uuid } from "../util";
import type { RelayWs } from "../ws";
import { PanelVisible } from "../right-panel-presentation";

type Listener = (reply: AgentSettings) => void;

// One batch for mounted cards, shared by the timeline, task list and detail.
// Labels never open detail pages, claim a turn or populate conversation caches.
function createStore(sid: string, ws: RelayWs) {
  const values = new Map<string, AgentRuntimeSettings>();
  const listeners = new Map<string, Map<() => void, boolean>>();
  const queue = new Set<string>();
  const requests = new Map<string, string>();
  let interval: ReturnType<typeof setInterval> | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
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
    }
    ws.sendGetAgentSettings(sid, ids, requestId);
    if (queue.size) timer = setTimeout(flush, 100);
  }
  function refresh() {
    if (document.hidden) return;
    for (const [id, active] of listeners) {
      if (!values.has(id) || Array.from(active.values()).some(Boolean)) enqueue(id);
    }
  }
  return {
    get: (id: string) => values.get(id),
    subscribe(id: string, running: boolean, notify: () => void) {
      const active = listeners.get(id) ?? new Map<() => void, boolean>();
      listeners.set(id, active);
      active.set(notify, running);
      if (active.size === 1) enqueue(id);
      interval ??= setInterval(refresh, 15000);
      return () => {
        active.delete(notify);
        if (running && active.size && !Array.from(active.values()).some(Boolean)) enqueue(id);
        if (!active.size) {
          queue.delete(id);
          requests.delete(id);
          values.delete(id);
          listeners.delete(id);
          if (!listeners.size) {
            clearInterval(interval);
            interval = undefined;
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
