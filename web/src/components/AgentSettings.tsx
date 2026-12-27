import {
  createContext, useCallback, useContext, useLayoutEffect, useMemo, useSyncExternalStore,
  type ReactNode, type RefObject,
} from "react";
import type { AgentRuntimeSettings, AgentSettings } from "../protocol";
import type { ProcessBlock } from "../domain/conversation";
import { uuid } from "../util";
import { Icon } from "../icons";
import type { RelayWs } from "../ws";
import { PanelVisible } from "../right-panel-presentation";

type Listener = (reply: AgentSettings) => void;
const MAX_FINAL_READS = 3; // Final observation plus two retries for a late transcript.
const MAX_SCAN_PAGES = 128; // Bound continuations even if the source keeps changing.

// One batch for mounted cards, shared by the timeline, task list and detail.
// Labels never open detail pages, claim a turn or populate conversation caches.
function createStore(sid: string, ws: RelayWs, claude: boolean) {
  const values = new Map<string, AgentRuntimeSettings & { unsupported?: boolean; starting?: boolean }>();
  const listeners = new Map<string, Map<() => void, boolean>>();
  const queue = new Set<string>();
  const requests = new Map<string, string>();
  const watching = new Map<string, string>();
  const retry = new Map<string, number>();
  const awaitingFlush = new Set<string>();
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
      watching.delete(id);
      retry.delete(id);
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
      if ((event && requests.has(id)) || values.get(id)?.unsupported) continue;
      if (hasRunningCard(id) || retry.has(id) || (incomplete(id) && (finalReads.get(id)?.attempts ?? 0) < MAX_FINAL_READS)) {
        enqueue(id);
      }
    }
  }
  // Batch the first transcript flush across cards. A model without effort
  // must not cause a tight read loop.
  function retrySoon(id: string) {
    retry.set(id, Date.now() + 700);
    retryTimer ??= setTimeout(retryAfterFlush, 700);
  }
  function retryAfterFlush() {
    retryTimer = undefined;
    if (document.hidden) return;
    const now = Date.now();
    let next = Infinity;
    for (const [id, due] of retry) {
      if (due > now) next = Math.min(next, due);
      else if (!requests.has(id)) enqueue(id);
    }
    if (next < Infinity) retryTimer = setTimeout(retryAfterFlush, next - now);
  }
  return {
    claude,
    get: (id: string) => values.get(id),
    subscribe(id: string, running: boolean, notify: () => void) {
      const active = listeners.get(id) ?? new Map<() => void, boolean>();
      listeners.set(id, active);
      const wasRunning = hasRunningCard(id);
      active.set(notify, running);
      if (running) finalReads.delete(id);
      if (!values.get(id)?.unsupported && (active.size === 1 || (running && !wasRunning))) enqueue(id);
      interval ??= setInterval(refresh, 15000);
      return () => {
        active.delete(notify);
        if (running && active.size && !hasRunningCard(id) && !values.get(id)?.unsupported) enqueue(id);
        if (!active.size) {
          queue.delete(id);
          requests.delete(id);
          watching.delete(id);
          retry.delete(id);
          awaitingFlush.delete(id);
          finalReads.delete(id);
          listeners.delete(id);
          // React replaces the subscription synchronously on running -> done.
          // Keep the last verified label through that handoff only.
          queueMicrotask(() => { if (!listeners.has(id)) values.delete(id); });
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
      for (const [id, active] of listeners) {
        const update = watching.get(id) === reply.request_id;
        const included = Object.hasOwn(reply.items, id);
        // A follow-up on an already answered Claude batch carries just the
        // changed run. Never clear a sibling or accept a superseded request.
        if (update ? !included : requests.get(id) !== reply.request_id) continue;
        requests.delete(id);
        const prior = values.get(id);
        if (reply.unsupported) {
          watching.delete(id);
          queue.delete(id);
          retry.delete(id);
          values.set(id, { unsupported: true });
          active.forEach((_, notify) => notify());
          continue;
        }
        const value = included ? reply.items[id] : {};
        const running = hasRunningCard(id);
        if (claude && running) watching.set(id, reply.request_id);
        // A newer live UUID can arrive before its row is durable. Retain the
        // previous pair for one recheck, never across a model change.
        const lost = prior?.model && (!value.model || (prior.model === value.model && prior.effort && !value.effort));
        if (claude && lost && !awaitingFlush.has(id)) {
          awaitingFlush.add(id);
          retrySoon(id);
          continue;
        }
        awaitingFlush.delete(id);
        // Keep the line in place until the first flush check instead of
        // collapsing it for the gap between the initial read and first reply.
        const starting = claude && running && !prior && !value.model && !value.effort;
        values.set(id, starting ? { starting: true } : value);
        if (claude && running && incomplete(id) && (update || !prior || prior.model !== value.model)) retrySoon(id);
        const reads = finalReads.get(id);
        if (reads) {
          // A budget-limited page has no final observation yet. Only the
          // matching reply can extend this card's normal retry window.
          if (reply.scanning?.includes(id) && reads.pages < MAX_SCAN_PAGES) {
            reads.pages++;
            reads.attempts = 0;
          }
          if (!incomplete(id)) queue.delete(id);
          else if (reads.attempts <= 1) retrySoon(id);
        }
        if (!prior || prior.starting || prior.unsupported || prior.model !== value.model || prior.effort !== value.effort) {
          active.forEach((_, notify) => notify());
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

const AgentNames = createContext<readonly ProcessBlock[]>([]);

export function AgentTargets({ targets, onOpen }: {
  targets: string[];
  onOpen: (id: string, title?: string) => void;
}) {
  const agents = useContext(AgentNames);
  return targets.map((id, i) => {
    const runId = "codex-agent:" + id;
    const name = agents.find(agent => agent.processKind === "agent" && agent.item_id === runId)?.title;
    const short = id.length > 16 ? id.slice(0, 4) + "…" + id.slice(-6) : id;
    const title = name && name !== "协作代理" ? name : `协作代理 ${i + 1} · ${short}`;
    return <button type="button" key={id} className="process-agent-card" title={id}
      onClick={() => onOpen(runId, title)}>
      <Icon name="spark" size={15} /><span className="process-item-title">{title}</span>
    </button>;
  });
}

export function AgentSettingsProvider({ sid, ws, claude, listener, processes, children }: {
  processes: readonly ProcessBlock[];
  sid: string | null; ws: RelayWs | null; claude: boolean; listener: RefObject<Listener | null>; children: ReactNode;
}) {
  const store = useMemo(() => sid && ws ? createStore(sid, ws, claude) : null, [sid, ws, claude]);
  useLayoutEffect(() => {
    if (!store) return;
    listener.current = store.receive;
    const disconnect = store.connect();
    return () => { listener.current = null; disconnect(); };
  }, [store, listener]);
  return <AgentSettingsContext.Provider value={store}>
    <AgentNames.Provider value={processes}>{children}</AgentNames.Provider>
  </AgentSettingsContext.Provider>;
}

export function WithoutAgentSettings({ children }: { children: ReactNode }) {
  return <AgentSettingsContext.Provider value={null}>
    <AgentNames.Provider value={[]}>{children}</AgentNames.Provider>
  </AgentSettingsContext.Provider>;
}

function claudeModelLabel(model: string) {
  const match = /^claude-(opus|sonnet|haiku|fable)-(\d{1,2})(?:-(\d{1,2}))?(?:-\d{8})?$/.exec(model);
  if (!match) return model;
  const [, family, major, minor] = match;
  return family[0].toUpperCase() + family.slice(1) + " " + major + (minor ? "." + minor : "");
}

export function AgentSettingsLabel({ runId, running, detail }: {
  runId?: string; running?: boolean; detail?: boolean;
}) {
  const store = useContext(AgentSettingsContext);
  const visible = useContext(PanelVisible);
  const subscribe = useCallback((notify: () => void) =>
    runId && visible && store ? store.subscribe(runId, !!running, notify) : () => {},
  [runId, visible, store, running]);
  const value = useSyncExternalStore(subscribe,
    () => runId ? store?.get(runId) : undefined, () => undefined);
  if (!store || !runId) return null;
  if (value?.unsupported) {
    return detail ? <span className="agent-settings">设备版本过旧，请更新</span> : null;
  }
  if (store.claude) {
    const { model, effort } = value ?? {};
    if (!model && !effort) {
      if (running && (!value || value.starting)) return <span className="agent-settings">正在启动…</span>;
      if (!detail) return null;
      return <span className="agent-settings">{!value || running ? "正在确认配置…" : "执行配置未记录"}</span>;
    }
    return <span className="agent-settings">
      {model && <span title={model}>{claudeModelLabel(model)}</span>}
      {effort && <span>{effort}</span>}
    </span>;
  }
  return <span className="agent-settings">
    <span title={value?.model ?? undefined}>{value?.model || "模型未知"}</span>
    <span>{value?.effort || "强度未知"}</span>
  </span>;
}
