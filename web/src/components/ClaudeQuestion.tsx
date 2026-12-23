import { useLayoutEffect, useRef, useState } from "react";
import { questionTime, type QuestionRecord } from "../claude-question-history";
import { Icon } from "../icons";
import "./ClaudeQuestion.css";

export function QuestionIcon() {
  return <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    <path d="M8.5 18 4 21v-5a4 4 0 0 1-2-3.4V7a4 4 0 0 1 4-4h12a4 4 0 0 1 4 4v7a4 4 0 0 1-4 4z" />
    <path d="M9.6 8.1a2.5 2.5 0 1 1 4 2c-1 .6-1.6.9-1.6 1.5m0 3h.01" />
  </svg>;
}

export interface QuestionTarget { key: string }

export function QuestionRow({ entry, openOverride, onOpenChange, reveal, onReveal }: {
  entry: QuestionRecord;
  openOverride?: boolean;
  onOpenChange: (open: boolean) => void;
  reveal?: QuestionTarget;
  onReveal?: (element: HTMLElement) => void;
}) {
  const ref = useRef<HTMLDetailsElement>(null);
  const [showOptions, setShowOptions] = useState(false);
  const [localOpen, setLocalOpen] = useState(false);
  const open = openOverride ?? localOpen;
  const toggle = (next: boolean) => {
    setLocalOpen(next);
    onOpenChange(next);
  };
  const applied = useRef<QuestionTarget | undefined>(undefined);
  useLayoutEffect(() => {
    if (!reveal || applied.current === reveal || !ref.current) return;
    if (!open) {
      toggle(true);
      return;
    }
    applied.current = reveal;
    const row = ref.current;
    row.classList.remove("qa-target");
    void row.offsetHeight;
    row.classList.add("qa-target");
    onReveal?.(row);
  });
  return <details ref={ref} className="qa-step" open={open} data-question-key={entry.key}>
    <summary onClick={e => { e.preventDefault(); toggle(!open); }}>
      <span className="qa-step-icon"><QuestionIcon /></span><b>向你提问</b>
      <span className="qa-step-preview">{entry.question}</span>
      <time className="qa-step-time">{questionTime(entry.startedTs)}</time>
    </summary>
    {open && <div className="qa-excerpt">
      <p>{entry.question}</p>
      <p className="qa-reply">{entry.status ? <span>{entry.status}</span>
        : <><b>你</b><span>{entry.answers.join("、")}</span></>}</p>
      {entry.options.length > 0 && <>
        <button type="button" className="qa-choice-toggle" aria-expanded={showOptions}
          onClick={() => setShowOptions(!showOptions)}>
          {showOptions ? "收起选项" : "查看当时的选项"}<Icon name="chev" size={13} />
        </button>
        {showOptions && <ul>{entry.options.map(({ label, description }, i) => {
          const selected = entry.answers.includes(label);
          return <li data-selected={selected} key={i}>
            <span>{selected && <Icon name="check" size={14} />}</span>
            <div>{label}{description && <small>{description}</small>}</div>
          </li>;
        })}</ul>}
      </>}
    </div>}
  </details>;
}
