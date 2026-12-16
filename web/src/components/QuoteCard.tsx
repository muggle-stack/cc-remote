import { useContext, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { quoteLength } from "../use-draft-quote";
import { composerPastePreview, PASTE_PREVIEW_CHARS } from "../composer-pastes";
import { Icon } from "../icons";
import { PanelVisible } from "../right-panel-presentation";
import "./QuoteCard.css";

export function QuoteCard({ text, onRemove }: { text: string; onRemove: () => void }) {
  const visible = useContext(PanelVisible);
  const [open, setOpen] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    if (open && visible) dialog.current?.showModal();
    else if (!visible) setOpen(false);
  }, [open, visible]);
  const chars = useMemo(() => quoteLength(text), [text]);
  const preview = useMemo(() => {
    const sample = composerPastePreview(text);
    return sample.length === PASTE_PREVIEW_CHARS && text.length > sample.length ? sample + "…" : sample;
  }, [text]);
  return <div className="quote-card">
    <button className="quote-open" type="button" aria-label={`查看引用原文，${chars} 字`}
      onClick={() => setOpen(true)}>
      <span>{preview}</span>
      <small>{chars} 字<Icon name="chevron-right" size={14} /></small>
    </button>
    <button type="button" className="quote-remove" aria-label="移除引用" onClick={onRemove}>
      <Icon name="close" size={16} />
    </button>
    {visible && open && createPortal(
      <dialog className="quote-review" ref={dialog} aria-label="引用原文" onClose={() => setOpen(false)}
        onClick={event => { if (event.target === event.currentTarget) dialog.current?.close(); }}>
        <header><b>引用原文</b><small>{chars} 字</small>
          <button type="button" aria-label="收起原文" onClick={() => dialog.current?.close()}>
            <Icon name="close" size={18} />
          </button>
        </header>
        <div tabIndex={0}>{text}</div>
      </dialog>, document.body)}
  </div>;
}
