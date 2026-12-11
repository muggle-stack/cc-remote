import { randomUUID } from "node:crypto";
import type { Page } from "@playwright/test";
import { samePinSource, type PinnedTurn } from "../../src/turn-pins";

export async function mockPinnedTurnsApi(page: Page, pins = new Map<string, PinnedTurn>()) {
  await page.route(/\/api\/pinned-turns(?:\/[a-f0-9]+)?(?:\?.*)?$/, async route => {
    const request = route.request();
    const id = new URL(request.url()).pathname.split("/").at(-1)!;
    if (request.method() === "GET") return route.fulfill({ json: { pins: [...pins.values()], next: null } });
    if (request.method() === "DELETE") {
      pins.delete(id);
      return route.fulfill({ status: 204 });
    }
    if (request.method() === "PATCH") {
      const previous = pins.get(id);
      const pin = previous ? { ...previous, ...request.postDataJSON() } : null;
      if (pin) pins.set(id, pin);
      return route.fulfill({ json: { pin } });
    }
    const { source, snapshot } = request.postDataJSON();
    const previous = [...pins.values()].find(pin => samePinSource(pin.source, source)
      && pin.ids.some(alias => snapshot.ids.includes(alias)));
    const pin: PinnedTurn = { ...snapshot, source, saved_at: previous?.saved_at ?? Date.now(),
      id: previous?.id ?? randomUUID().replaceAll("-", "") };
    pins.set(pin.id, pin);
    return route.fulfill({ json: { pin } });
  });
  return pins;
}
