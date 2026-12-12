import { useEffect, useRef, useState } from "react";
import {
  CANCEL_CHAT_MEDIA_UPLOAD, mediaUploadTarget, type MediaUploadOptions, type MediaUploadProgress,
} from "./media-upload";

export function useChatMediaUpload(draftKey: string) {
  const operations = useRef(new Map<string, AbortController>());
  const [imports, setImports] = useState(new Map<string, MediaUploadProgress | null>());

  useEffect(() => {
    const active = operations.current;
    return () => {
      for (const controller of active.values()) controller.abort();
      active.clear();
    };
  }, []);

  const begin = (key: string) => {
    if (operations.current.has(key)) return undefined;
    const controller = new AbortController();
    operations.current.set(key, controller);
    setImports(previous => new Map(previous).set(key, null));
    const active = () => operations.current.get(key) === controller;
    const target = mediaUploadTarget(key);
    const media: MediaUploadOptions | undefined = target && {
      target, signal: controller.signal,
      onProgress: progress => {
        if (active() && !controller.signal.aborted) {
          setImports(previous => new Map(previous).set(key, progress));
        }
      },
    };
    const finish = () => {
      if (!active()) return;
      operations.current.delete(key);
      setImports(previous => {
        const next = new Map(previous);
        next.delete(key);
        return next;
      });
    };
    return { media, signal: controller.signal, active, finish };
  };

  return {
    begin,
    importing: imports.has(draftKey),
    isImporting: () => operations.current.has(draftKey),
    progress: imports.get(draftKey),
    cancel: () => operations.current.get(draftKey)?.abort(CANCEL_CHAT_MEDIA_UPLOAD),
  };
}
