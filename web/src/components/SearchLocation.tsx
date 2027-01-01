import { useEffect } from "react";
import { Icon } from "../icons";

export default function SearchLocation({term, turnId, failed, loading, close}: {
  term: string; turnId?: string; failed?: boolean; loading: boolean; close: () => void;
}) {
  useEffect(() => {
    if (!turnId || !window.CSS?.highlights || !window.Highlight) return;
    const thread = document.querySelector(".chat-viewport .thread");
    if (!thread) return;
    const selector = '[data-turn-id="' + CSS.escape(turnId) + '"]';
    const needle = term.normalize("NFC").toLowerCase();
    if (!needle) return;
    let segments: Intl.Segmenter | undefined;
    let frame = 0;
    let mounted: Element | null = null;
    let aligned = false;
    const mark = () => {
      frame = 0;
      const row = mounted = thread.querySelector(selector);
      const ranges: Range[] = [];
      for (const el of row?.querySelectorAll(".ubub,.prose") ?? []) {
        if (el.parentElement?.closest(".ubub,.prose")) continue;
        const tree = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
        while (tree.nextNode() && ranges.length < 100) {
          const node = tree.currentNode;
          const text = node.textContent ?? "";
          const value = text.normalize("NFC").toLowerCase();
          if (!value.includes(needle)) continue;
          // DOM ranges use offsets in the original UTF-16 text. Map each
          // normalized grapheme back without replacing the user's text.
          let offsets: number[] | undefined;
          if (text !== text.normalize("NFC") || text.length !== value.length) {
            offsets = [];
            segments ??= new Intl.Segmenter();
            for (const { index, segment } of segments.segment(text)) {
              const size = segment.normalize("NFC").toLowerCase().length;
              for (let j = 0; j < size; ++j) offsets.push(index);
            }
            offsets.push(text.length);
          }
          for (let i = value.indexOf(needle); i >= 0 && ranges.length < 100; i = value.indexOf(needle, i + needle.length)) {
            let end = i + needle.length;
            if (offsets) while (end < value.length && offsets[end] === offsets[end - 1]) ++end;
            const startOffset = Math.min(text.length, offsets?.[i] ?? i);
            const endOffset = Math.min(text.length, offsets?.[end] ?? end);
            if (endOffset <= startOffset) continue;
            const range = new Range();
            range.setStart(node, startOffset);
            range.setEnd(node, endOffset);
            ranges.push(range);
          }
        }
      }
      CSS.highlights.set("resultall", new Highlight(...ranges));
      if (ranges[0] && !aligned) {
        aligned = true;
        const hit = ranges[0].getBoundingClientRect();
        const view = thread.getBoundingClientRect();
        if (hit.bottom > view.bottom || hit.top < view.top) thread.scrollTop += hit.top - view.top - view.height * 0.35;
      }
    };
    const observer = new MutationObserver((changes) => {
      if (frame) return;
      // Only re-mark when the selected virtual row changes or is remounted.
      if (mounted?.isConnected && !changes.some(change => mounted?.contains(change.target))) return;
      if (!mounted && !thread.querySelector(selector)) return;
      frame = requestAnimationFrame(mark);
    });
    observer.observe(thread, { childList: true, subtree: true });
    frame = requestAnimationFrame(mark);
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
      CSS.highlights.delete("resultall");
    };
  }, [term, turnId]);
  return <div className="cc-find h" id="location">
    <button className="textlink h" onClick={() => window.dispatchEvent(new Event("cc-return-search"))}>
      <Icon name="back" size={16} />搜索结果
    </button>
    <span className="ellipsis">“{term}”</span>
    {failed ? <span role="status">未能定位原消息</span> : loading && <span role="status">定位中…</span>}
    <button className="icon" aria-label="退出定位" onClick={close}><Icon name="close"/></button>
  </div>;
}
