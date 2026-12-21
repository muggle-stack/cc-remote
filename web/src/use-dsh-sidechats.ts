import { useEffect, useState } from "react";
import type { DshApiClient } from "./dsh-api";
import { DSH_SIDECHAT_BLOCKERS } from "./problem-presentation";

export type SavedSidechat = { sid: string; title: string };

// Older Wrappers answer the same read with a normal plugin list. Only the
// explicit native capability authorizes showing a working side-chat entry.
export function useDshSidechats(api: DshApiClient, scope: string, sid: string | null,
                                revision: number, online: boolean) {
  const [directory, setDirectory] = useState<{
    scope: string; sid: string; saved?: SavedSidechat[]; problem?: string;
  }>();
  useEffect(() => {
    if (!sid || !online) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number | undefined;
    let attempts = 0;
    const read = async () => {
      try {
        const result = await api.read(sid, "plugins", { query: "sidechats", signal });
        if (signal.aborted) return;
        if (result.error) throw new Error(result.error);
        const [header, ...rows] = result.items;
        if (header?.id !== "sidechat" || header.state !== "available" || header.data?.native !== true) {
          const reason = header?.id === "sidechat" && header.state === "unavailable"
            ? header.data?.reason : undefined;
          setDirectory({ scope, sid, problem: typeof reason === "string"
            ? DSH_SIDECHAT_BLOCKERS.get(reason) : undefined });
          return;
        }
        const saved = rows.flatMap(item => item.sid && item.state === "saved"
          ? [{ sid: item.sid, title: item.title }] : []);
        setDirectory({ scope, sid, saved });
      } catch {
        // Don't tear down a mounted editor on a transient reconnect.
        if (!signal.aborted && attempts++ < 2) timer = window.setTimeout(read, 2000 * attempts);
      }
    };
    void read();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [api, scope, sid, revision, online]);
  const current = directory?.sid === sid && directory.scope === scope ? directory : undefined;
  return { available: current?.saved ? { saved: current.saved } : undefined, problem: current?.problem };
}
