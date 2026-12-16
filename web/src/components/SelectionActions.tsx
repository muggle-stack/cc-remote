import { useLayoutEffect, useMemo, useRef, useState, type RefObject } from "react";
import { Icon } from "../icons";
import { quoteLength } from "../use-draft-quote";
import { SideChatIcon } from "./SideChatIcon";
import "./SelectionActions.css";

interface Props {
  thread: RefObject<HTMLDivElement | null>;
  onQuote?: (text: string) => void;
  onQuoteBtw?: (text: string) => void;
}

// ChatView retains the selected rows. This accessory never measures or
// changes the scroll offset, and is outside their virtualized content.
export function SelectionActions({ thread, onQuote, onQuoteBtw }: Props) {
  const menu = useRef<HTMLDivElement>(null);
  const [text, setText] = useState("");
  const chars = useMemo(() => quoteLength(text), [text]);

  useLayoutEffect(() => {
    const root = thread.current;
    const bar = menu.current;
    if (!root || !bar) return;
    const mobile = window.matchMedia("(pointer: coarse), (max-width: 760px)");
    let frame = 0;
    const position = () => {
      frame = 0;
      if (mobile.matches) {
        bar.style.removeProperty("left");
        bar.style.removeProperty("top");
        bar.style.removeProperty("visibility");
        return;
      }
      const selection = window.getSelection();
      if (!selection?.rangeCount || !root.contains(selection.anchorNode)) return;
      const range = selection.getRangeAt(0);
      const bounds = range.getBoundingClientRect();
      const host = bar.parentElement!.getBoundingClientRect();
      const top = bounds.top - host.top;
      const bottom = bounds.bottom - host.top;
      bar.style.visibility = bottom < 0 || top > host.height ? "hidden" : "visible";
      const above = top > bar.offsetHeight + 16;
      const rects = range.getClientRects();
      const edge = rects[above ? 0 : rects.length - 1] ?? bounds;
      const left = edge.left - host.left + (edge.width - bar.offsetWidth) / 2;
      bar.style.left = Math.max(6, Math.min(left, host.width - bar.offsetWidth - 6)) + "px";
      bar.style.top = (above ? top - bar.offsetHeight - 10
        : Math.min(bottom + 10, host.height - bar.offsetHeight - 6)) + "px";
    };
    const schedule = () => {
      if (!frame) frame = requestAnimationFrame(position);
    };
    const read = () => {
      const selection = window.getSelection();
      const inMessage = (node: Node | null) => node && root.contains(node)
        && (node instanceof Element ? node : node.parentElement)?.closest(".prose, .ubub");
      if (!selection || selection.isCollapsed || !inMessage(selection.anchorNode)
          || !inMessage(selection.focusNode)) {
        setText("");
        return;
      }
      const value = selection.toString();
      setText(value.trim() ? value : "");
      schedule();
    };
    const onScroll = () => { if (!mobile.matches) schedule(); };
    // WebKit collapses a native range on touchstart, before click can run.
    // Prevent that default only on our actions, never on the thread/handles.
    const keepSelection = (event: TouchEvent) => {
      if (event.target instanceof Element && event.target.closest("button")) event.preventDefault();
    };
    bar.addEventListener("touchstart", keepSelection, { passive: false });
    const observer = new ResizeObserver(schedule);
    observer.observe(root);
    observer.observe(bar);
    document.addEventListener("selectionchange", read);
    root.addEventListener("scroll", onScroll);
    mobile.addEventListener("change", schedule);
    read();
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      bar.removeEventListener("touchstart", keepSelection);
      root.removeEventListener("scroll", onScroll);
      mobile.removeEventListener("change", schedule);
      document.removeEventListener("selectionchange", read);
    };
  }, [thread]);

  const choose = (ask: (value: string) => void) => {
    if (!text) return;
    window.getSelection()?.removeAllRanges();
    ask(text);
  };

  const trigger = (ask: (value: string) => void) => ({
    onPointerUp: (event: React.PointerEvent) => {
      if (event.pointerType === "touch" && event.isPrimary
          && event.currentTarget.contains(document.elementFromPoint(event.clientX, event.clientY))) {
        choose(ask);
      }
    },
    onClick: () => choose(ask),
  });

  return <div ref={menu} className="selection-actions" role="group" aria-label="选中文字操作"
    hidden={!text} onPointerDown={event => event.preventDefault()}>
    <small>已选 {chars} 字</small>
    {onQuote && <button type="button" {...trigger(onQuote)}>
      <Icon name="message" size={17} />提问
    </button>}
    {onQuoteBtw && <button type="button" {...trigger(onQuoteBtw)}>
      <SideChatIcon size={18} />侧聊
    </button>}
  </div>;
}
