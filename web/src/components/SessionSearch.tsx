import { useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { EngineIcon, Icon } from "../icons";
import { ENGINE_LABELS, type SessionInfo } from "../protocol";
import { compareSessionsByActivity, sessionActivityTime } from "../session-order";
import {
  label,
  labels,
  useSearchStyle,
  useSessionSearch,
  clean,
  type Bookmark,
  type SearchScope,
  type SearchReaders,
  type SearchTab,
  type SearchTarget,
  type Hit,
} from "../use-session-search";
import { SmallIcon } from "./SearchControls";
import { DshExcerpt } from "./DshSearch";

const shortDate = new Intl.DateTimeFormat("zh-CN", { month: "numeric", day: "numeric" });
const small = () => matchMedia("(max-width:699px)").matches;
function paint(value: string, term: string) {
  if (!term || !value) return value;
  const literal = new RegExp("(" + term.replace(/[.*+?^{}$()|[\]\\]/g, "\\$&") + ")", "iu");
  return value.normalize("NFC").split(literal).map((part, i) => (i % 2 ? <mark key={i}>{part}</mark> : part));
}
function excerpt(hit: Hit | undefined, term: string, fallback: string) {
  if (hit && "detail" in hit) return hit.detail;
  const question = hit?.question.normalize("NFC");
  const text = question?.toLowerCase().includes(term.toLowerCase())
    ? question : (hit?.answer ?? fallback).normalize("NFC");
  const start = Math.max(0, text.toLowerCase().indexOf(term.toLowerCase()) - 26);
  return (start ? "…" : "") + text.slice(start, start + 180);
}
type Props = SearchScope &
  SearchReaders & {
    sessions: SessionInfo[];
    account: (s: SessionInfo) => string;
    title: (s: SessionInfo) => string;
    requestSearchMode?: () => void;
    prior?: Bookmark;
    onSelect: (s: SessionInfo, target?: SearchTarget) => boolean;
    onDshSearch?: (sid: string, term: string, query: string, match?: string) => boolean;
    close: (bookmark?: Bookmark) => void;
  };
function Stepper({ n, index, change }: { n: number; index: number; change: (i: number) => void }) {
  if (!n) return null;
  return (
    <div className="h stepper">
      <span className="step" aria-live="polite">
        {index + 1} / {n}
      </span>
      {n > 1 &&
        [-1, 1].map((d) => (
          <button
            className="icon"
            key={d}
            data-step={d}
            aria-label={d === 1 ? "下一处" : "上一处"}
            onClick={() => change((index + n + d) % n)}
          >
            <SmallIcon name={d === 1 ? "down" : "up"} />
          </button>
        ))}
    </div>
  );
}

export default function SessionSearch(props: Props) {
  const { space, engine, sessions, account, title, onSelect, onDshSearch, prior, close } = props;
  const [style, setStyle] = useSearchStyle();
  const [query, setQuery] = useState(prior?.term ?? ""),
    [requestedTab, setTab] = useState<SearchTab>(prior?.tab ?? "all");
  const checkingMode = props.searchMode === undefined && !!props.requestSearchMode;
  const modeFailed = props.searchMode === null;
  const canReadMessages = props.searchMode === "performance" || props.searchMode === "balanced";
  const metadataOnly = !checkingMode && !canReadMessages;
  const tab = metadataOnly ? "name" : requestedTab;
  const [id, setId] = useState<string | null>(prior?.id ?? null),
    [at, index] = useState(prior?.at ?? 0),
    [f, filter] = useState(prior?.filters ?? clean);
  const [detail, showDetail] = useState(false),
    [filters, expand] = useState(false),
    [ime, composing] = useState(false);
  const q = useRef<HTMLInputElement>(null),
    rows = useRef<HTMLDivElement>(null),
    peek = useRef<HTMLDivElement>(null),
    modal = useRef<HTMLElement>(null),
    saved = useRef(prior?.top ?? 0);
  const term = query.trim().normalize("NFC");
  const available = useMemo(
    () =>
      sessions
        .filter((s) => (s.engine ?? engine) === engine && (s.space ?? space) === space)
        .sort(compareSessionsByActivity)
        .map((s) => {
          const path = s.cwd ?? "";
          const time = sessionActivityTime(s.last_modified);
          const profile = account(s);
          const name = title(s);
          return {
            session: s,
            id: s.session_id,
            t: name,
            profile,
            project: path,
            p: path.split("/").filter(Boolean).at(-1) ?? label(space),
            archived: s.tag === "archived",
            d: Number.isFinite(time)
              ? shortDate.format(time)
              : "",
            fields: [name, canReadMessages && s.first_prompt, path, profile, s.native_session_id, s.session_id].filter(
              (v): v is string => !!v,
            ),
          };
        }),
    [sessions, engine, space, account, title, canReadMessages],
  );
  const eligible = available.filter(
    (s) =>
      (f.archive || !s.archived) &&
      (!f.project || s.project === f.project) &&
      (!f.profile || s.profile === f.profile),
  );
  // Temporary drafts can match local titles, but aren't in the Wrapper's
  // searchable catalog. Sending one would stop automatic paging as stale.
  const ids = eligible.map((r) => r.id).filter((sid) => !sid.startsWith("tmp-") && !sid.startsWith("btw-"));
  // After expiry, put the previously opened session in the first fresh batch.
  const resume = prior && prior.term === term && prior.tab === tab && prior.filters === f;
  if (resume && !prior.snapshot) {
    const idx = ids.indexOf(prior.id);
    if (idx > 0) ids.unshift(...ids.splice(idx, 1));
  }
  const scan = useSessionSearch(
    props,
    ids,
    ime || tab === "name" ? "" : term,
    f.archive,
    tab === "text",
    resume ? prior.snapshot : undefined,
  );
  const needle = term.toLowerCase();
  const metadata = (r: (typeof available)[number]) =>
    r.fields.find((v) => v.normalize("NFC").toLowerCase().includes(needle));
  const matches = eligible.filter((r) => !term || (tab !== "text" && metadata(r)) || scan.bySession.has(r.id));
  const [limit, setLimit] = useState(() => Math.max(60, prior ? matches.findIndex(r => r.id === prior.id) + 1 : 0));
  const current = matches.find((r) => r.id === id) ?? matches[0];
  const hits = current ? (scan.bySession.get(current.id) ?? []) : [];
  const n = hits.length;
  const selected = hits[at] ?? hits[0];
  const prompt = selected ? ("question" in selected ? selected.question : "") : current?.session.first_prompt;
  const constrained = Object.values(f).some(Boolean);
  const summary = [
    label(space),
    ENGINE_LABELS[engine],
    f.project.split("/").at(-1),
    f.profile,
    f.archive ? "含归档" : null,
  ]
    .filter(Boolean)
    .join(" · ");
  const alternative = style === "compact" ? "split" : "compact";
  const reset = () => {
    setId(null);
    index(0);
    setLimit(60);
    showDetail(false);
    saved.current = 0;
    if (rows.current) rows.current.scrollTop = 0;
  };
  const remember = () => {
    if (rows.current?.clientHeight) saved.current = rows.current.scrollTop;
  };
  const leave = () => close();
  const enter = (r: (typeof available)[number], point = 0) => {
    const options = scan.bySession.get(r.id);
    const hit = options?.[point] ?? options?.[0];
    if (hit && "detail" in hit && onDshSearch) {
      if (!onDshSearch(
        r.id, term,
        hit.data?.field === "title" ? "" : term,
        typeof hit.data?.match === "string" ? hit.data.match : undefined,
      )) return;
    } else if (!onSelect(r.session, term ? { term, hit: hit && "turn_id" in hit ? hit : undefined } : undefined))
      return;
    remember();
    close(term ? { term, tab, id: r.id, filters: f, at: point, top: saved.current, snapshot: scan.resume } : undefined);
  };
  const ensure = () => rows.current?.querySelector("[aria-current=true]")?.scrollIntoView({ block: "nearest" });
  const back = () => {
    showDetail(false);
    requestAnimationFrame(() => {
      if (rows.current) {
        rows.current.scrollTop = saved.current;
        ensure();
      }
    });
  };

  useLayoutEffect(() => {
    const root = document.getElementById("root");
    const wasInert = root?.inert;
    const trigger = document.activeElement;
    if (root) root.inert = true;
    q.current?.focus({ preventScroll: true });
    q.current?.select();
    if (rows.current) rows.current.scrollTop = saved.current;
    return () => {
      if (root) root.inert = !!wasInert;
      if (trigger instanceof HTMLElement) trigger.focus({ preventScroll: true });
    };
  }, []);
  useLayoutEffect(() => {
    if (prior && id === prior.id && current?.id === id) ensure();
  }, [prior, id, current?.id]);
  useLayoutEffect(() => {
    const box = peek.current;
    if (!box) return;
    box.scrollTop = 0;
    const hot = box.querySelector("mark");
    if (hot && hot.getBoundingClientRect().bottom > box.getBoundingClientRect().bottom - 6)
      hot.scrollIntoView({ block: "center" });
  }, [selected, current?.id, term, detail, style]);
  const onKey = useEffectEvent((e: KeyboardEvent) => {
    if (e.defaultPrevented || e.isComposing || e.keyCode === 229) return;
    if (e.key === "Escape") {
      e.preventDefault();
      e.stopPropagation();
      if (filters) expand(false);
      else if (detail) back();
      else leave();
      return;
    }
    if (e.key === "Tab" && modal.current) {
      const visible = [...modal.current.querySelectorAll<HTMLInputElement>("button,input,select")].filter(
        (el) => el.getClientRects().length && !el.disabled,
      );
      if (
        (e.shiftKey && visible[0] === document.activeElement) ||
        (!e.shiftKey && visible.at(-1) === document.activeElement) ||
        !visible.includes(document.activeElement as HTMLInputElement)
      ) {
        e.preventDefault();
        visible[e.shiftKey ? visible.length - 1 : 0]?.focus();
      }
      return;
    }
    if (filters || !current) return;
    if (e.key === "Enter" && e.target === q.current) {
      e.preventDefault();
      enter(current, at);
      return;
    }
    if (!["ArrowUp", "ArrowDown"].includes(e.key)) return;
    const delta = e.key === "ArrowUp" ? -1 : 1;
    e.preventDefault();
    e.stopPropagation();
    if (detail || e.altKey) {
      if (n) index((at + n + delta) % n);
      return;
    }
    const next = matches[(matches.indexOf(current) + delta + matches.length) % matches.length];
    setLimit((l) => Math.max(l, matches.indexOf(next) + 1));
    setId(next.id);
    index(0);
    if (e.target !== q.current) q.current?.focus({ preventScroll: true });
    requestAnimationFrame(ensure);
  });
  useEffect(() => {
    const key = (event: KeyboardEvent) => onKey(event);
    window.addEventListener("keydown", key, true);
    return () => window.removeEventListener("keydown", key, true);
  }, []);

  const chooser = (key: "project" | "profile", text: string) => {
    const opts = [...new Set(available.map((r) => r[key]).filter(Boolean))];
    return opts.length > 1 ? (
      <label className="filter-row">
        {text}
        <select
          data-key={key}
          value={f[key]}
          onChange={(e) => {
            reset();
            filter({ ...f, [key]: e.target.value });
          }}
        >
          <option value="">全部</option>
          {opts.map((v) => (
            <option key={v}>{v}</option>
          ))}
        </select>
      </label>
    ) : null;
  };
  const swap = () => {
    setStyle(alternative);
    if (detail) back();
    requestAnimationFrame(ensure);
  };
  const status = modeFailed ? "未能读取设备设置" : checkingMode && term ? "正在读取设备设置…" : scan.loading
    ? scan.next ? `正在搜索消息… 已查 ${scan.next} / ${ids.length} 个会话` : "正在搜索消息…"
    : [scan.note, scan.incomplete ? `${scan.incomplete} 个会话的历史未能完整读取` : ""].filter(Boolean).join(" · ");
  return createPortal(
    <div className="cc-find search-host" data-lock-horizontal-swipe="">
      <div
        className="shade"
        id="searchLayer"
        onPointerDown={(e) => {
          if (e.target === e.currentTarget) leave();
          else if (!(e.target as Element).closest("#resultFilter,#queryFilters")) expand(false);
        }}
      >
        <section
          ref={modal}
          id="searchWindow"
          role="dialog"
          aria-modal="true"
          aria-label={metadataOnly ? "搜索会话" : "搜索会话与消息"}
          data-style={style}
          data-detail={detail ? "" : undefined}
        >
          <div className="searchbar h">
            <span data-i="search">
              <Icon name="search" size={22} />
            </span>
            <input
              ref={q}
              id="q"
              maxLength={128}
              onCompositionStart={() => composing(true)}
              onCompositionEnd={() => composing(false)}
              aria-label="关键词"
              value={query}
              onChange={(e) => {
                setQuery(e.target.value);
                reset();
              }}
              autoCapitalize="none"
              autoComplete="off"
              spellCheck={false}
              enterKeyHint="search"
              placeholder={metadataOnly ? "搜索会话名、路径、账号或 ID" : "搜索 " + ENGINE_LABELS[engine] + " 会话与消息"}
            />
            {query && (
              <button
                className="icon"
                id="clear"
                aria-label="清空搜索词"
                onClick={() => {
                  setQuery("");
                  reset();
                  q.current?.focus();
                }}
              >
                <SmallIcon name="clear" />
              </button>
            )}
            <span className="rule" />
            <button
              className="icon"
              id="swap"
              aria-label={"切换为" + labels[alternative]}
              title={"切换为" + labels[alternative]}
              onClick={swap}
            >
              <SmallIcon name={alternative} />
            </button>
            <button id="exitSearch" className="icon" aria-label="退出搜索" title="退出搜索 (Esc)" onClick={leave}>
              <Icon name="close" />
            </button>
          </div>
          <div className="panes">
            <div className="resultsPane">
              <div className="strip h spread">
                <div className="sections h" role="group" aria-label="匹配范围">
                  {metadataOnly ? (
                    <span className="scope-note" role="status">{props.searchMode === "low_memory"
                      ? "节省内存模式 · 仅搜索会话信息" : "当前仅搜索会话信息"}</span>
                  ) : Object.entries({ all: "全部", name: "会话", text: "消息" }).map(([key, label]) => (
                    <button
                      key={key}
                      data-tab={key}
                      aria-pressed={tab === key}
                      onClick={() => {
                        reset();
                        setTab(key as SearchTab);
                      }}
                    >
                      {label}
                    </button>
                  ))}
                </div>
                <button
                  className="icon"
                  id="resultFilter"
                  aria-label="筛选搜索结果"
                  aria-expanded={filters}
                  data-custom={constrained}
                  title="筛选搜索结果"
                  onClick={() => expand(!filters)}
                >
                  <Icon name="sliders" />
                </button>
                {filters && (
                  <div className="popup filter-popup" id="queryFilters">
                    <div className="h spread">
                      <strong>筛选</strong>
                      <button
                        className="textlink"
                        data-reset
                        onClick={() => {
                          filter(clean);
                          reset();
                        }}
                      >
                        重置
                      </button>
                    </div>
                    {space === "code" && chooser("project", "项目")}
                    {chooser("profile", "账号")}
                    <label className="tick">
                      <input
                        type="checkbox"
                        data-key="archive"
                        checked={f.archive}
                        onChange={(e) => {
                          filter({ ...f, archive: e.target.checked });
                          reset();
                        }}
                      />
                      包含已归档会话
                    </label>
                    <button className="primary" data-done onClick={() => expand(false)}>
                      完成
                    </button>
                  </div>
                )}
              </div>
              <div className="counts h spread" id="resultInfo" aria-live="polite">
                <span className="ellipsis" title={summary}>
                  {summary}
                </span>
                <span>{term ? matches.length + " 个会话" : "最近会话"}</span>
              </div>
              <div id="results" ref={rows} className="scroll" onScroll={({ currentTarget: box }) => {
                if (limit < matches.length && box.scrollHeight - box.scrollTop - box.clientHeight < 400)
                  setLimit(limit + 60);
              }}>
                {!matches.length && !scan.loading && !checkingMode && (
                  <div className="empty">
                    <Icon name="search" />
                    <strong>{status ? "当前范围暂无匹配" : "没有找到匹配的会话"}</strong>
                    {!status && <span>试试更短的关键词</span>}
                    {(constrained || (!metadataOnly && tab !== "all")) && (
                      <button
                        className="textlink"
                        onClick={() => {
                          filter(clean);
                          reset();
                          setTab("all");
                        }}
                      >
                        重置筛选
                      </button>
                    )}
                  </div>
                )}
                {matches.slice(0, limit).map((r) => {
                  const options = scan.bySession.get(r.id) ?? [];
                  const text = excerpt(
                    options[0],
                    term,
                    (term ? metadata(r) : null) ?? r.session.first_prompt ?? r.project,
                  );
                  const num = options.length;
                  return (
                    <button
                      key={r.id}
                      className="result"
                      data-id={r.id}
                      aria-current={r === current}
                      onClick={(e) => {
                        remember();
                        if (style === "compact" || e.detail > 1) {
                          enter(r, r === current ? at : 0);
                          return;
                        }
                        setId(r.id);
                        index(0);
                        if (small()) {
                          showDetail(true);
                          q.current?.blur();
                          requestAnimationFrame(() =>
                            document.getElementById("peekBack")?.focus({ preventScroll: true }),
                          );
                        }
                      }}
                    >
                      <span className={"cr-engine " + engine}>
                        <EngineIcon engine={engine} size={17} />
                      </span>
                      <span className="rtext">
                        <span className="rtitle h">
                          <span className="ellipsis">{paint(r.t, term)}</span>
                          <small className="ellipsis">{r.p}</small>
                          <time>{r.d}</time>
                        </span>
                        <span className="excerpt">
                          {options[0] && "detail" in options[0] ? (
                            <DshExcerpt item={options[0]} />
                          ) : (
                            paint(text, term)
                          )}
                        </span>
                        <span className="rmeta">
                          <span className="ellipsis">
                            {ENGINE_LABELS[engine]} · {r.p}
                            {r.profile !== "default" ? " · " + r.profile : ""}
                          </span>
                          <span>{r.archived ? "已归档" : num === 8 && engine !== "dsh" ? "预览 8 处"
                            : num ? num + " 处" : term ? "会话匹配" : ""}</span>
                        </span>
                      </span>
                    </button>
                  );
                })}
              </div>
              {status && (
                <div className="h spread search-progress tiny" role="status">
                  <span>{status}</span>
                  {!scan.loading && (modeFailed || scan.retry) && (
                    <button className="textlink" onClick={modeFailed ? props.requestSearchMode : scan.retrySearch}>重试</button>
                  )}
                </div>
              )}
            </div>
            <div id="peek" className="previewPane">
              {current ? (
                <>
                  <div className="previewhead h spread">
                    <span className="pre-label">会话预览</span>
                    <button id="peekBack" className="textlink h" onClick={back}>
                      <Icon name="back" size={16} />
                      结果
                    </button>
                    <Stepper n={n} index={at < n ? at : 0} change={index} />
                  </div>

                  <div ref={peek} className="previewbody scroll">
                    <h3>{paint(current.t, term)}</h3>
                    <div className="tiny">
                      {current.project || current.p} · {current.profile} · {current.d}
                    </div>
                    {selected && "detail" in selected ? (
                      <div className="ask">
                        <DshExcerpt item={selected} />
                      </div>
                    ) : (
                      <>
                        {prompt && (
                          <>
                            <div className="source h">{selected ? "我" : "首条提问"}</div>
                            <div className="ask">
                              {paint(prompt, term)}
                            </div>
                          </>
                        )}
                        {selected?.answer && (
                          <>
                            <div className="source h">
                              <span className={"cr-engine " + engine}>
                                <EngineIcon engine={engine} size={17} />
                              </span>
                              {ENGINE_LABELS[engine]}
                            </div>
                            <div className="reply">{paint(selected.answer, term)}</div>
                          </>
                        )}
                      </>
                    )}
                  </div>
                  <div className="previewfoot h spread">
                    <span className="tiny">{selected ? "消息匹配" : term ? "会话匹配" : "最近会话"}</span>
                    <button className="primary" data-enter onClick={() => enter(current, at)}>
                      打开会话
                      <SmallIcon name="enter" />
                    </button>
                  </div>
                </>
              ) : (
                <div className="empty" style={{ height: "100%" }}>
                  <Icon name="search" />
                  选择一条结果查看上下文
                </div>
              )}
            </div>
          </div>
          <footer className="searchFoot h spread">
            <button
              className="textlink h"
              data-open-settings
              onClick={() => {
                leave();
                window.dispatchEvent(new Event("cc-search-settings"));
              }}
            >
              <Icon name="settings" size={15} />
              <span id="styleName">{labels[style]}</span>
            </button>
            <div className="h tips">
              <span className="h">
                <kbd>↑</kbd>
                <kbd>↓</kbd>选择
              </span>
              <span className="h">
                <kbd>↵</kbd>打开
              </span>
              <span className="h">
                <kbd>esc</kbd>关闭
              </span>
            </div>
            <span className="where">
              {ENGINE_LABELS[engine]} · {label(space)}
            </span>
          </footer>
        </section>
      </div>
    </div>,
    document.body,
  );
}
