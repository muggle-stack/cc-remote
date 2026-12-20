import { useCallback, useEffect, useRef, useState } from "react";
import type { Turn } from "./domain/conversation";
import type { DshApiClient } from "./dsh-api";
import type { DshItem, SessionInfo } from "./protocol";

type ReadRecord = { completedTurn: number; readTurn: number; manualUnread: boolean; failed: boolean };
type Activity = {
  scope: string; generation: string; revision: number; reading: boolean; unsettled: boolean;
  records: Map<string, ReadRecord>; recovery: DshItem[];
};

async function snapshot(api: DshApiClient, sid: string, scope: string, signal: AbortSignal) {
  let next: number | undefined, result: Activity | undefined;
  do {
    const page = await api.read(sid, "diagnostics", { query: "session-activity", before_seq: next, signal });
    const [header, ...rows] = page.items;
    const data = header?.data;
    if (page.error || header?.id !== "activity" || typeof data?.generation !== "string") return;
    result ??= { scope, generation: data.generation, revision: Number(data.revision),
      reading: data.reading === true, unsettled: data.unsettled === true, records: new Map(), recovery: [] };
    if (result.generation !== data.generation || result.revision !== data.revision) return;
    for (const row of rows) {
      if (!row.sid) continue;
      if (row.state === "reading") result.records.set(row.sid, row.data as ReadRecord);
      else result.recovery.push(row);
    }
    if (!page.has_more) return result;
    if (!page.next_seq || page.next_seq <= (next ?? 0)) return;
    next = page.next_seq;
  } while (!signal.aborted);
}

// Message sequence numbers are not native turn numbers. Only acknowledge
// terminal evidence rendered by this client, or a subsequent native turn.
function received(turns: Turn[], through: number) {
  if (!through) return true;
  for (let i = turns.length - 1; i >= 0; i--) {
    const turn = turns[i];
    for (const block of turn.blocks) {
      if (block.kind !== "text" && block.kind !== "tool") continue;
      const match = /^dsh-step-(\d+)-/.exec(block.message_id);
      if (!match) continue;
      const n = Number(match[1]);
      if (n > through || (n === through && turn.done && !turn.terminalSource)) return true;
    }
  }
  return false;
}

export function useDshActivity(api: DshApiClient | undefined, scope: string, sessions: SessionInfo[],
  active: string | null, turns?: Turn[]) {
  const [data, setData] = useState<Activity>();
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const [revision, refresh] = useState(0);
  const session = api && sessions.find(s => s.session_id.startsWith("dsh@"))?.session_id;
  const current = api && session && data?.scope === scope ? data : undefined;
  const inFlight = useRef(new Set<string>());
  const entry = useRef({ clear: true, attempted: -1 });
  useEffect(() => {
    setData(undefined); setError(""); setPending(false);
    inFlight.current = new Set();
  }, [scope, api]);
  useEffect(() => {
    if (!api || !session) return;
    const abort = new AbortController();
    void snapshot(api, session, scope, abort.signal).then(result => {
      if (!abort.signal.aborted) setData(result);
    }).catch(() => { if (!abort.signal.aborted) setData(undefined); });
    return () => abort.abort();
  }, [api, session, scope, sessions, revision]);

  const write = useCallback(async (sid: string, body: Record<string, unknown>) => {
    const requests = inFlight.current;
    if (!api || !current || requests.has(sid)) return;
    requests.add(sid); setPending(true); setError("");
    try {
      const reply = await api.control(sid, "manage", JSON.stringify({ ...body, generation: current.generation }));
      if (reply.status !== "success") throw new Error(reply.text);
    } catch (err) {
      if (requests === inFlight.current) setError((err as Error).message || "请刷新确认操作结果。");
    } finally {
      requests.delete(sid);
      if (requests === inFlight.current) { setPending(requests.size > 0); refresh(x => x + 1); }
    }
  }, [api, current]);

  const mark = useCallback((sid: string, mark: "read" | "unread" | "acknowledge") => {
    if (sid === active) entry.current.clear = false;
    return write(sid, { action: "session_read", mark,
      throughTurn: current?.records.get(sid)?.completedTurn ?? 0 });
  }, [active, current, write]);

  const record = active ? current?.records.get(active) : undefined;
  useEffect(() => { entry.current = { clear: true, attempted: -1 }; }, [scope, active]);
  useEffect(() => {
    if (!current?.reading || !active) return;
    if (!record?.manualUnread) entry.current.clear = false;
    if (!record || !turns || pending || (!entry.current.clear && record.completedTurn <= record.readTurn)
        || entry.current.attempted === record.completedTurn || !received(turns, record.completedTurn)) return;
    let frame = 0;
    const schedule = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        if (document.visibilityState !== "visible" || !document.hasFocus()
          || entry.current.attempted === record.completedTurn) return;
        entry.current.attempted = record.completedTurn;
        void mark(active, entry.current.clear ? "read" : "acknowledge");
      });
    };
    schedule();
    window.addEventListener("focus", schedule);
    document.addEventListener("visibilitychange", schedule);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener("focus", schedule);
      document.removeEventListener("visibilitychange", schedule);
    };
  }, [active, current, record, turns, pending, mark]);

  return { current, mark, pending, error, decide: (row: DshItem, choice: string) => row.sid &&
    void write(row.sid, { action: "recovery_decide", choice, status: row.state, report: row.id }) };
}
