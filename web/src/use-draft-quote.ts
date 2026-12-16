import { useLayoutEffect } from "react";
import type { ComposerDraft, ComposerDraftStore } from "./composer-drafts";

export function quoteLength(text: string): number {
  let length = 0;
  for (const ch of text) if (ch !== "\n" && ch !== "\r") length++;
  return length;
}

export function useDraftQuote(
  { draftKey, draftStore }: { draftKey: string; draftStore: ComposerDraftStore },
  setDraft: (update: (current: ComposerDraft) => ComposerDraft) => void,
  focus?: { current: HTMLTextAreaElement | null },
) {
  useLayoutEffect(() => draftStore.onQuote((key, quote) => {
    if (key !== draftKey) return;
    setDraft(current => ({ ...current, quote }));
    focus?.current?.focus({ preventScroll: true });
  }), [draftKey, draftStore, setDraft, focus]);
}
