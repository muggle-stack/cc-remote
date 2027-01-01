export const ROW_HEIGHT = 12;

// Signed rows per second. The middle stays still; each end ramps from
// fine selection to about one full phone screen per second.
export function turnDragSpeed(y: number, height: number): number {
  const edge = Math.min(120, height * .22);
  const distance = Math.max(0, Math.min(y, height - y));
  if (distance >= edge) return 0;
  const depth = 1 - distance / edge;
  return (y < edge ? -1 : 1) * (2 + 40 * depth ** 2);
}

/** Capture on the track: individual ticks are recycled as the window moves. */
export function startTurnDrag(track: HTMLDivElement, pointerId: number, initialY: number,
  preview: (index: number, offset: number) => void) {
  let frame: number | null = null;
  let y = 0, speed = 0, remainder = 0, last = 0;
  // A quick tap on the first or last visible tick still selects that tick.
  const pressed = performance.now();
  let moved = false;

  function sample() {
    const inset = Math.min(ROW_HEIGHT / 2, track.clientHeight / 2);
    const point = Math.max(inset, Math.min(track.clientHeight - inset, y));
    const row = (track.scrollTop + point) / ROW_HEIGHT;
    const index = Math.floor(row);
    preview(index, row - index - .5);
  }

  function canScroll() {
    const limit = track.scrollHeight - track.clientHeight;
    return limit > 1 && (speed < 0 ? track.scrollTop > 0 : speed > 0 && track.scrollTop < limit);
  }

  function scroll(now: number) {
    frame = null;
    if (!canScroll()) return;
    const dt = Math.max(0, Math.min(now - last, 50));
    last = now;
    if (moved || now - pressed >= 150) {
      // Some browsers round each scrollTop write. Carry fractions over so
      // the slow end of the ramp also works on high-refresh displays.
      remainder += speed * ROW_HEIGHT * dt / 1000;
      const pixels = Math.trunc(remainder);
      if (pixels) {
        remainder -= pixels;
        track.scrollTop += pixels;
        sample();
      }
    }
    if (canScroll()) frame = requestAnimationFrame(scroll);
  }

  function pause() {
    if (frame !== null) cancelAnimationFrame(frame);
    frame = null;
    remainder = 0;
  }

  function move(clientY: number) {
    const box = track.getBoundingClientRect();
    if (!box.height) return;
    y = (clientY - box.top) * track.clientHeight / box.height;
    moved ||= Math.abs(clientY - initialY) > 4;
    const next = turnDragSpeed(y, track.clientHeight);
    if (Math.sign(speed) !== Math.sign(next)) pause();
    speed = next;
    sample();
    if (frame === null && canScroll()) {
      last = performance.now();
      frame = requestAnimationFrame(scroll);
    }
  }
  // If the OS already took the pointer, no pointerup is guaranteed.
  try { track.setPointerCapture(pointerId); } catch { return null; }
  if (!track.hasPointerCapture(pointerId)) return null;
  move(initialY);
  return {
    pointerId, move, sample,
    get y() { return y; },
    stop() {
      pause();
      if (track.hasPointerCapture(pointerId)) track.releasePointerCapture(pointerId);
    },
  };
}
