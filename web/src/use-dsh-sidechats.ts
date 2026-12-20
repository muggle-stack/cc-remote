import { useEffect, useState } from "react";
import type { DshApiClient } from "./dsh-api";

export type SavedSidechat = { sid: string; title: string };

// Older Wrappers answer the same read with a normal plugin list. Only the
// explicit native capability authorizes showing a working side-chat entry.
export function useDshSidechats(api: DshApiClient, scope: string, sid: string | null,
                                revision: number, online: boolean) {
  const [directory, setDirectory] = useState<{
    scope: string; sid: string; saved: SavedSidechat[];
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
          setDirectory(undefined);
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
  return directory && directory.sid === sid && directory.scope === scope ? directory : undefined;
}
