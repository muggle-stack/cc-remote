import type { Page } from "@playwright/test";
import { APPEARANCE_STORAGE_KEY } from "../../src/appearance";
import type { Engine } from "../../src/protocol";

// Local scrolling and edge fades only apply when the reader opts into a height limit.
export function useLimitedProcess(page: Page, engine: Engine) {
  return page.addInitScript(({ key, engine }) => {
    if (!localStorage.getItem(key)) localStorage.setItem(key, JSON.stringify({ [engine]: { processHeight: "limited" } }));
  }, { key: APPEARANCE_STORAGE_KEY, engine });
}
