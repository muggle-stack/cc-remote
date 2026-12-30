import { useLayoutEffect, useRef, useState } from "react";
import type { Block } from "../domain/conversation";
import type { AppearanceController } from "../use-theme";
import { Icon } from "../icons";
import { QuestionIcon, type QuestionTarget } from "./ClaudeQuestion";
import { ProcessTimeline } from "./ProcessTimeline";
import "./ClaudeProcessPreview.css";

const claudeSample: Block[] = [
  { kind: "text", channel: "thinking", message_id: "check", text: "核对模板和正文。", done: true },
  { kind: "tool", category: "file", message_id: "read", tool_use_id: "read", tool: "Read", done: true,
    input: { file_path: "src/markdown/export.ts" },
    result: { content: 'export function renderMarkdown(title, body) {\n  return [header(title), body].join("\\n\\n")\n}', is_error: false } },
  { kind: "text", channel: "commentary", message_id: "update", text: "模板和正文各写了一次标题。", done: true },
  { kind: "tool", category: "mcp", message_id: "ask", tool_use_id: "ask", tool: "mcp__cc-remote-ask__ask_user", done: true,
    input: { question: "标题不同时，都保留吗？", options: [{ label: "两个都保留" }, { label: "只保留正文首行" }] },
    result: { content: "两个都保留", is_error: false } },
  { kind: "tool", category: "file", message_id: "edit", tool_use_id: "edit", tool: "Edit", done: true,
    input: { file_path: "src/markdown/export.ts", old_string: "return [header(title), body]",
      new_string: "return [header(title), withoutDuplicateHeading(title, body)]" },
    result: { content: "已更新导出逻辑", is_error: false } },
  { kind: "tool", category: "command", message_id: "test", tool_use_id: "test", tool: "Bash", done: true,
    input: { command: "npm test -- export --fixtures", description: "验证 8 组 Markdown 导出样例" },
    result: { content: "PASS  markdown/export.test.ts\n\nTests:  8 passed, 8 total\nTime:   0.51 s", is_error: false } },
];

const codexSample: Block[] = [
  { kind: "tool", category: "command", message_id: "read", tool_use_id: "read", tool: "shell", done: true,
    input: { command: "cat src/markdown/export.ts", actions: [{ type: "read", path: "src/markdown/export.ts" }] },
    result: { content: "return [header(title), body]", is_error: false } },
  { kind: "text", channel: "commentary", message_id: "update", text: "模板和正文各写了一次标题。", done: true },
  { kind: "tool", category: "tool", message_id: "ask", tool_use_id: "ask", tool: "request_user_input", done: true,
    input: { questions: [{ id: "title", question: "标题不同时，都保留吗？",
      options: [{ label: "两个都保留" }, { label: "只保留正文首行" }] }] },
    result: { content: JSON.stringify({ answers: { title: { answers: ["两个都保留"] } } }), is_error: false } },
  { kind: "tool", category: "file", message_id: "edit", tool_use_id: "edit", tool: "apply_patch", done: true,
    input: { file_paths: ["src/markdown/export.ts"] }, result: { content: "已更新导出逻辑", is_error: false } },
  { kind: "tool", category: "command", message_id: "test", tool_use_id: "test", tool: "shell", done: true,
    input: { command: "npm test -- export --fixtures" },
    result: { content: "8 passed, 8 total", is_error: false, exit_code: 0 } },
];

const antigravitySample: Block[] = [
  claudeSample[0],
  { kind: "tool", category: "file", message_id: "edit", tool_use_id: "edit", tool: "edit", done: true,
    input: { Path: "src/markdown/export.ts" },
    result: { content: "", diff: "-return [header(title), body]\n+return [header(title), removeDuplicateTitle(body, title)]", is_error: false } },
  { kind: "tool", category: "command", message_id: "test", tool_use_id: "test", tool: "execute", done: true,
    input: { CommandLine: "npm test -- export --fixtures", toolSummary: "验证 8 组 Markdown 导出样例" },
    result: { content: "8 passed, 8 total", is_error: false, exit_code: 0 } },
];

const antigravityCompactSample: Block[] = [
  { kind: "text", channel: "commentary", message_id: "intro", text: "我先检查导出逻辑，再验证样例。", done: true },
  ...antigravitySample,
];

export function ProcessHeightPicker({ appearance }: { appearance: AppearanceController }) {
  const full = appearance.processHeight === "full";
  return <div className="proc-height">
    <div className="proc-choice">
      <h3>过程高度</h3>
      <div className="proc-tabs" role="group" aria-label="过程高度">
        {([["limited", "限高"], ["full", "不限高"]] as const).map(([id, name]) =>
          <button key={id} type="button" aria-pressed={appearance.processHeight === id}
            onClick={() => appearance.selectProcessHeight(id)}>{name}</button>)}
      </div>
    </div>
    {full && <button className="header-menu-item proc-pref" type="button" role="switch"
      aria-label="标题吸顶" aria-checked={appearance.processSticky}
      onClick={() => appearance.setProcessSticky(!appearance.processSticky)}>
      <span><b>标题吸顶</b><small>浏览长过程时，处理标题留在顶部。</small></span>
      <span className="header-menu-switch" aria-hidden="true" />
    </button>}
    {!full && <div className="proc-note">长过程在小窗内滚动，滑到尽头继续滚动聊天。</div>}
  </div>;
}

export function ClaudeProcessPreview({ appearance, engine }: {
  appearance: AppearanceController;
  engine: "claude" | "codex" | "antigravity";
}) {
  const codex = engine === "codex";
  const gemini = engine === "antigravity";
  const current = appearance.processAppearance[`${engine}Style`];
  const sample = gemini ? current === "grouped" ? antigravityCompactSample : antigravitySample
    : codex ? codexSample : claudeSample;
  const visible = !gemini && appearance.questionHeader;
  const ref = useRef<HTMLElement>(null);
  const preview = useRef<HTMLDivElement>(null);
  const [expanded, setExpanded] = useState(true);
  const [question, setQuestion] = useState<QuestionTarget>();
  useLayoutEffect(() => {
    const section = ref.current;
    const scroll = section?.closest(".theme-picker-scroll");
    if (!section || !scroll) return;
    const measure = () => {
      const height = scroll.clientHeight;
      section.dataset.density = height < 345 ? "tight" : height < 420 ? "compact" : "full";
      const available = height - (height < 345 ? 153 : height < 420 ? 191 : 227) + (gemini ? 46 : 0);
      section.style.setProperty("--sample-height", Math.max(87, Math.min(gemini ? 155 : 247, available)) + "px");
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(scroll);
    return () => observer.disconnect();
  }, [gemini]);
  useLayoutEffect(() => {
    if (preview.current) preview.current.scrollTop = 0;
  }, [current]);
  return <section ref={ref} className="proc-look" aria-label="处理过程样式">
    <div className="proc-choice">
      <h3>处理过程样式</h3>
      <div className="proc-tabs" role="group" aria-label="选择处理过程样式">
        {([["classic", "经典"], ["grouped", "简洁"]] as const).map(([id, name]) =>
          <button key={id} type="button" aria-pressed={current === id}
            onClick={() => appearance.selectProcessStyle(id)}>{name}</button>)}
      </div>
    </div>
    {current === "grouped" ? <ProcessHeightPicker appearance={appearance} />
      : <div className="proc-note">{codex ? "按条展示进度，合并连续工具调用。" : "展开思考，连续的工具调用合并显示。"}</div>}
    <div className="proc-sample" aria-label="会话效果预览" role="group">
      <div className="proc-demo-head">
        <span className="proc-demo-brand"><i><Icon name="code" size={14} /></i>Code</span>
        {visible && <button className="proc-ask" type="button" aria-label="查看示例提问"
          onClick={() => setQuestion({ key: "ask/0" })}>
          <QuestionIcon /><span>提问记录</span><b>1</b>
        </button>}
        <span className="proc-demo-state"><i />空闲</span>
      </div>
      <div ref={preview} className="proc-inside" tabIndex={0} aria-label="示例处理过程">
        <ProcessTimeline key={current} blocks={sample} engine={engine} durationMs={56000} done hasAnswer totalCount={sample.length}
          openOverride={expanded} onOpenChange={setExpanded} questionTarget={question}
          onQuestionReveal={row => {
            setQuestion(undefined);
            const body = preview.current;
            if (body) body.scrollTop += row.getBoundingClientRect().top - body.getBoundingClientRect().top - 6;
          }} />
        <p className="proc-result">已修复重复标题，<strong>8 组测试全部通过</strong>。</p>
      </div>
    </div>
    {!gemini && <button className="header-menu-item proc-pref" type="button" role="switch" aria-label="在顶栏显示提问记录"
      aria-checked={visible} onClick={() => appearance.setQuestionHeader(!visible)}>
      <span><b>在顶栏显示提问记录</b><small>关闭后，仍可在「已处理」旁回看本轮问答。</small></span>
      <span className="header-menu-switch" aria-hidden="true" />
    </button>}
  </section>;
}
