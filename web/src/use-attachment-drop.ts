import { useLayoutEffect, useRef, useState, type RefObject } from "react";

/** Main owns drops outside side chats. A visible side chat identifies its own
 * panel by its composer, independent of keyboard focus. Retained panels pass null. */
export function useAttachmentDrop(
  surface: "main" | RefObject<HTMLElement | null> | null, disabled: boolean,
  onFiles: (files: FileList) => void,
): boolean {
  const latest = useRef({ disabled, onFiles });
  useLayoutEffect(() => { latest.current = { disabled, onFiles }; }, [disabled, onFiles]);
  const [over, setOver] = useState(false);
  useLayoutEffect(() => {
    if (surface === null) {
      setOver(false);
      return;
    }
    const clear = () => setOver(false);
    const drag = (event: DragEvent) => {
      if (event.type === "dragleave" || event.type === "dragend") {
        if (!event.relatedTarget) clear();
        return;
      }
      if (!Array.from(event.dataTransfer?.types ?? []).includes("Files")) return;
      // Locked panes also suppress the browser's navigation to a dropped file.
      event.preventDefault();
      const target = event.target instanceof Element ? event.target
        : event.target instanceof Node ? event.target.parentElement : null;
      const panel = target?.closest('[data-attachment-target="btw"]');
      const ownsDrop = surface === "main" ? !panel : panel?.contains(surface.current);
      const active = !!ownsDrop && !latest.current.disabled;
      if (event.type === "drop") {
        clear();
        if (active && event.dataTransfer?.files.length) latest.current.onFiles(event.dataTransfer.files);
      } else setOver(active);
    };
    const events = ["dragenter", "dragover", "dragleave", "drop", "dragend"] as const;
    for (const name of events) window.addEventListener(name, drag);
    window.addEventListener("blur", clear);
    return () => {
      for (const name of events) window.removeEventListener(name, drag);
      window.removeEventListener("blur", clear);
    };
  }, [surface]);
  return over && !disabled;
}
