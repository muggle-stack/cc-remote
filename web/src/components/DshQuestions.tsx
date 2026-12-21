import "./DshQuestions.css";
import { useEffect, useRef, useState } from "react";
import type { DshApiClient } from "../dsh-api";
import type { DshItem } from "../protocol";
import { useDshWatch } from "../use-dsh-watch";

export type TimedAsk = { sid: string; ask: string; api: DshApiClient };
export function DshCountdown({ target, editing }: { target: TimedAsk; editing: boolean }) {
  const { sid, api, ask } = target;
  const [clock, setClock] = useState<{ deadline: number; late: boolean }>();
  const [now, setNow] = useState(Date.now);
  const [label, setLabel] = useState("");
  const attempt = useRef(0);
  const [retry, setRetry] = useState(0);
  useDshWatch(api, sid, { watch: "question", ask }, ([row]) => {
    attempt.current++;
    setLabel("");
    if (row?.state === "held") { setClock(undefined); setLabel("已暂停倒计时"); return; }
    if (row?.data) {
      const time = Date.now();
      setNow(time); setClock({ deadline: time + Number(row.data.ms), late: row.state === "continue" });
    }
  }, error => {
    attempt.current++;
    setClock(undefined);
    setLabel(error ? "等待重新连接" : "等待 DSH 确认");
  });
  useEffect(() => {
    if (!clock) return;
    const timer = setInterval(() => {
      setNow(Date.now());
      if (Date.now() >= clock.deadline) clearInterval(timer);
    }, 250);
    return () => clearInterval(timer);
  }, [clock]);
  useEffect(() => {
    if (!editing || !clock) return;
    const current = ++attempt.current;
    let active = true;
    void api.control(sid, "manage", JSON.stringify({ action: "question_hold", ask }))
      .then(result => {
        if (active && current === attempt.current && result.status !== "success") setLabel(result.text || "未确认暂停");
      }).catch(() => { if (active && current === attempt.current) setLabel("未确认暂停"); });
    return () => { active = false; };
  }, [api, clock, editing, sid, ask, retry]);
  const seconds = clock && Math.max(0, Math.ceil((clock.deadline - now) / 1000));
  if (!clock && !label) return null;
  return <small className="qa-progress" role="timer">{label || (seconds
    ? seconds + (clock?.late ? " 秒后继续，可补答" : " 秒后关闭") : "等待 DSH 确认")}
    {clock && label && !!seconds && <button type="button" onClick={() => {
      setLabel(""); setRetry(n => n + 1);
    }}>重试暂停</button>}
  </small>;
}

type Question = { question: string; detail: string; multi: boolean; options: string[] };
function Answer({ api, sid, card, onDone }: { api: DshApiClient; sid: string; card: DshItem; onDone: () => void }) {
  const questions = card.data!.questions as Question[];
  const [draft, setDraft] = useState(() => questions.map(() => ({ selected: [] as string[], text: "" })));
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const answers = draft.map(d => [...new Set([...d.selected, ...(d.text.trim() ? [d.text.trim()] : [])])]);
  const submit = async () => {
    setBusy(true);
    try {
      const result = await api.control(sid, "manage", JSON.stringify({
        action: "question_answer", id: card.id, generation: card.data?.generation, answers }));
      if (result.status === "success") onDone();
      else setNotice(result.text);
    } catch { setNotice("提交结果未确认，请刷新会话核对。"); }
    finally { setBusy(false); }
  };
  return <details className="dsh-continued">
    <summary>代理已继续 · 补充回答</summary>
    {questions.map((q, i) => <fieldset key={i} disabled={busy}>
      <legend>{q.question}</legend>
      {q.detail && <p>{q.detail}</p>}
      {q.options.map(option => <label key={option}>
        <input type={q.multi ? "checkbox" : "radio"} name={card.id + "-" + i}
          checked={draft[i].selected.includes(option)} onChange={e => {
            const selected = q.multi ? (e.target.checked ? [...draft[i].selected, option]
              : draft[i].selected.filter(v => v !== option)) : [option];
            setDraft(draft.map((d, n) => i === n ? { selected, text: q.multi ? d.text : "" } : d));
          }} /> {option}</label>)}
      <textarea rows={2} placeholder="补充回答…" aria-label={q.question} value={draft[i].text} maxLength={4096}
        onChange={e => setDraft(draft.map((d, n) => i === n
          ? { selected: q.multi ? d.selected : [], text: e.target.value } : d))} />
    </fieldset>)}
    {notice && <p role="status">{notice}</p>}
    <button disabled={busy || answers.some(a => !a.length)} onClick={() => void submit()}>提交补答</button>
  </details>;
}

export default function DshQuestions({ api, sid }: { api: DshApiClient; sid: string }) {
  const [cards, setCards] = useState<DshItem[]>([]);
  useDshWatch(api, sid, { watch: "answers" }, setCards, () => setCards([]));
  if (!cards.length) return null;
  return <div className="dsh-continued-list">{cards.map(card => <Answer key={card.id}
    api={api} sid={sid} card={card} onDone={() => setCards(items => items.filter(i => i.id !== card.id))} />)}</div>;
}
