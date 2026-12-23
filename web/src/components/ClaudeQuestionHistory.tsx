import { useCallback, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { presentAsyncQuestionReplies } from "../async-question-presentation";
import { questionTime, sessionQuestions, type QuestionLink } from "../claude-question-history";
import type { Turn } from "../domain/conversation";
import { Icon } from "../icons";
import { QuestionIcon } from "./ClaudeQuestion";
import "./ClaudeQuestionHistory.css";

function Match({ text, query }: { text: string; query: string }) {
  const where = query ? text.toLowerCase().indexOf(query) : -1;
  return where < 0 ? text : <>{text.slice(0, where)}<mark>{text.slice(where, where + query.length)}</mark>
    {text.slice(where + query.length)}</>;
}

function Answer({ entry, query, full }: { entry: QuestionLink; query: string; full: boolean }) {
  const answer = entry.status ?? entry.answers.join("、");
  const at = answer.toLowerCase().indexOf(query);
  return <span className="qfind-meta">
    <svg width="14" height="14" viewBox="0 0 16 16" aria-hidden="true" fill="none"
      stroke="currentColor" strokeWidth="1.45" strokeLinecap="round">
      <path d="M3.25 2.75v5a3 3 0 0 0 3 3H13" />
    </svg>
    <span><Match text={!full && at > 10 ? "…" + answer.slice(at - 6) : answer} query={query} /></span>
    <time>{questionTime(entry.startedTs)}</time>
  </span>;
}

export function ClaudeQuestionHistory({ turns, codex, pendingReplyId, pending, partial, failed, onRead, onJump, blocked, onLayoutChange }: {
  turns: readonly Turn[];
  codex?: boolean;
  pendingReplyId?: string | null;
  pending: boolean;
  partial: boolean;
  failed: boolean;
  onRead: () => void;
  onJump: (entry: QuestionLink) => boolean;
  blocked: boolean;
  onLayoutChange: () => void;
}) {
  const all = useMemo(() => sessionQuestions(turns, codex
    ? presentAsyncQuestionReplies(turns, pendingReplyId) : undefined), [turns, codex, pendingReplyId]);
  const trigger = useRef<HTMLButtonElement>(null);
  const surface = useRef<HTMLElement>(null);
  const finder = useRef<HTMLInputElement>(null);
  const [visible, setVisible] = useState(false);
  const [split, setSplit] = useState(false);
  const [viewport, setViewport] = useState({ top: 60, left: 0, canPin: false });
  const [filter, setFilter] = useState("");
  const [selected, select] = useState("");
  const [jumpError, setJumpError] = useState(false);
  const [cursor, focusAt] = useState(-1);
  const expanded = visible;
  const pinned = viewport.canPin && split && !blocked;
  const query = filter.trim().toLowerCase();
  const matches = useMemo(() => !query ? all : all.filter(entry =>
    [entry.question, ...entry.answers].some(text => text.toLowerCase().includes(query))), [all, query]);
  const clear = useCallback(() => { setFilter(""); focusAt(-1); }, []);
  const close = useCallback((focus = true) => {
    if (pinned) onLayoutChange();
    setVisible(false);
    clear();
    if (focus) trigger.current?.focus({ preventScroll: true });
  }, [clear, onLayoutChange, pinned]);
  const key = (entry: QuestionLink) => entry.turnId + "/" + entry.key;
  const activate = (entry: QuestionLink) => {
    const ok = onJump(entry);
    setJumpError(!ok);
    if (!ok) return;
    select(key(entry));
    if (!pinned) close(false);
  };
  useEffect(() => {
    if (blocked && split) {
      setSplit(false);
      setVisible(false);
    }
  }, [blocked, split]);
  const prepareResize = useEffectEvent(onLayoutChange);
  useLayoutEffect(() => {
    if (!expanded || !trigger.current) return;
    const btn = trigger.current;
    const head = btn.closest(".c-head");
    const arrange = () => {
      const rect = btn.getBoundingClientRect();
      const width = window.innerWidth;
      const gap = width < 520 ? 10 : 16;
      const box = Math.min(390, width - 2 * gap);
      const edge = Math.min(width, head?.getBoundingClientRect().right ?? width);
      const left = Math.round(width < 520 ? (width - box) / 2
        : Math.max(gap, Math.min(edge - gap - box, rect.right - box * .67)));
      const top = Math.round(head?.getBoundingClientRect().bottom ?? rect.bottom) + (width < 520 ? 0 : 6);
      const sidebar = width >= 980 ? btn.closest(".shell.sidebar-open")?.querySelector(".sessions") : null;
      const canPin = width - (sidebar?.getBoundingClientRect().width ?? 0) >= 728;
      if (split && !blocked && viewport.canPin !== canPin) prepareResize();
      setViewport(prev => prev.canPin === canPin && prev.top === top && prev.left === left ? prev : { canPin, top, left });
    };
    arrange();
    const observer = new ResizeObserver(arrange);
    if (head) observer.observe(head);
    observer.observe(btn);
    window.addEventListener("resize", arrange);
    return () => { observer.disconnect(); window.removeEventListener("resize", arrange); };
  }, [expanded, split, blocked, viewport.canPin]);
  useEffect(() => {
    if (!expanded) return;
    const outside = (e: PointerEvent) => {
      if (!pinned && !surface.current?.contains(e.target as Node) && !trigger.current?.contains(e.target as Node)) close(false);
    };
    const escape = (e: globalThis.KeyboardEvent) => {
      if (e.key !== "Escape" || e.isComposing || document.querySelector("dialog[open]")) return;
      if (pinned && !surface.current?.contains(e.target as Node) && !trigger.current?.contains(e.target as Node)) return;
      e.preventDefault();
      e.stopPropagation();
      if (filter) { clear(); finder.current?.focus(); } else close();
    };
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("keydown", escape, true);
    return () => {
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("keydown", escape, true);
    };
  }, [expanded, pinned, filter, clear, close]);

  const navigate = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.nativeEvent.isComposing || !matches.length) return;
    if (e.key === "Enter") {
      e.preventDefault();
      activate(matches[cursor] ?? matches[0]);
    } else if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const next = e.key === "ArrowDown" ? (cursor + 1) % matches.length
        : cursor < 1 || cursor > matches.length ? matches.length - 1 : cursor - 1;
      focusAt(next);
      surface.current?.querySelectorAll(".qfind-entry")[next]?.scrollIntoView({ block: "nearest" });
    }
  };
  const panelLabel = pinned ? "切回浮窗" : "固定到右侧";
  const tools = <>
    {!blocked && viewport.canPin && <button className="qfind-icon" type="button" aria-label={panelLabel} title={panelLabel}
      aria-pressed={pinned} onClick={() => { onLayoutChange(); setSplit(!pinned); }}>
      <Icon name="panel-right" size={17} />
    </button>}
    <button className="qfind-icon" type="button" aria-label="关闭提问记录" onClick={() => close()}>
      <Icon name="close" size={17} />
    </button>
  </>;
  return <>
    <button ref={trigger} type="button" className="qa-open" aria-expanded={expanded}
      aria-controls={expanded ? "qfind" : undefined} aria-label={"提问记录，" + all.length + " 条"}
      onClick={() => {
        if (expanded) return close();
        if (pinned) onLayoutChange();
        onRead();
        setVisible(true);
        setJumpError(false);
        if (window.matchMedia("(pointer:fine)").matches) requestAnimationFrame(() => finder.current?.focus({ preventScroll: true }));
      }}>
      <QuestionIcon /><b>提问记录</b>
      {all.length > 0 && <span>{all.length > 99 ? "99+" : all.length}</span>}
    </button>
    {expanded && createPortal(<aside id="qfind" aria-label="提问记录" ref={surface}
      className={"qfind " + (pinned ? "qfind-fixed" : "qfind-popup")}
      style={pinned ? undefined : { left: viewport.left, top: viewport.top, "--qa-top": viewport.top + "px" } as React.CSSProperties}>
      {pinned && <div className="qfind-head"><QuestionIcon /><h2>提问记录</h2><span>{all.length}</span>{tools}</div>}
      <div className="qfind-search">
        <label><Icon name="search" size={16} /><input type="text" inputMode="search" autoComplete="off"
          aria-label="搜索问题或回答" ref={finder} placeholder="搜索问题或回答" value={filter} onKeyDown={navigate}
          onChange={e => { setFilter(e.target.value); focusAt(-1); setJumpError(false); }} /></label>
        {filter && <button type="button" aria-label="清空搜索" className="qfind-clear"
          onClick={() => { clear(); finder.current?.focus(); }}>清空</button>}
        {!pinned && tools}
      </div>
      <div className="qfind-list" onPointerMove={() => { if (cursor !== -1) focusAt(-1); }}>
        {matches.map((entry, i) => <button className="qfind-entry" type="button" key={key(entry)}
          data-armed={cursor === i} aria-current={key(entry) === selected ? "true" : undefined} onClick={() => activate(entry)}>
          <span className="qfind-question"><Match text={entry.question} query={query} /></span>
          <Answer entry={entry} query={query} full={pinned} />
        </button>)}
        {jumpError && <div className="qfind-none" role="alert">原文正在更新，请稍后再试</div>}
        {failed ? <button type="button" className="qfind-none" onClick={onRead}>更早的提问未加载，点击重试</button>
          : pending ? <div className="qfind-none" role="status">正在读取历史提问…</div>
          : partial ? <div className="qfind-none" role="status">
              {query && !matches.length ? "已加载的历史中没有找到相关问答" : "仅显示已加载历史中的提问"}
            </div>
          : !matches.length && <div className="qfind-none" role="status">{query ? "没有找到相关问答" : "这个会话还没有提问"}</div>}
      </div>
    </aside>, document.body)}
  </>;
}
