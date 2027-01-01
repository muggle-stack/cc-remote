import { useCallback, useLayoutEffect, useRef, type RefObject } from "react";

// Pinyin can wrap to the next line and then collapse back into one glyph
// several times. Keep the tallest line count until the IME commits. Do not
// touch the value, selection, scroll position or the IME's submit guard.
export function useComposerHeight(
  ref: RefObject<HTMLTextAreaElement | null>, scope: string, value: string,
  maximum: number, native = false, enabled = true,
) {
  const holding = useRef(false);
  const grow = useCallback(() => {
    const field = ref.current;
    if (!enabled || !field) return;
    if (!native) {
      if (!holding.current) field.style.height = "auto";
      field.style.height = Math.min(maximum, field.scrollHeight) + "px";
    }
    if (holding.current && field.offsetHeight) {
      field.style.minHeight = Math.min(maximum, field.offsetHeight) + "px";
    }
  }, [enabled, maximum, native, ref]);
  const reset = useCallback(() => {
    holding.current = false;
    ref.current?.style.removeProperty("min-height");
    ref.current?.style.removeProperty("height");
  }, [ref]);

  useLayoutEffect(() => {
    const field = ref.current;
    if (!enabled || !field) return;
    let timer: number | undefined;
    const start = () => {
      window.clearTimeout(timer);
      holding.current = true;
      grow();
    };
    const settle = () => {
      window.clearTimeout(timer);
      if (!holding.current) return;
      reset();
      grow();
    };
    const end = () => {
      // A new syllable may start immediately after compositionend.
      window.clearTimeout(timer);
      timer = window.setTimeout(settle, 250);
    };
    field.addEventListener("compositionstart", start);
    field.addEventListener("compositionend", end);
    field.addEventListener("blur", settle);
    let width = field.clientWidth;
    const resize = !native && typeof ResizeObserver !== "undefined" ? new ResizeObserver(() => {
      if (width === field.clientWidth) return;
      width = field.clientWidth;
      grow();
    }) : null;
    resize?.observe(field);
    return () => {
      window.clearTimeout(timer);
      field.removeEventListener("compositionstart", start);
      field.removeEventListener("compositionend", end);
      field.removeEventListener("blur", settle);
      resize?.disconnect();
      holding.current = false;
      field.style.removeProperty("min-height");
    };
  }, [ref, scope, grow, reset, enabled, native]);
  useLayoutEffect(grow, [grow, value, scope]);
  return { grow, reset };
}
