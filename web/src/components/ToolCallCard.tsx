import { useContext, useMemo, useRef, useState } from "react";
import type { Engine } from "../protocol";
import type { ToolBlock } from "../domain/conversation";
import { supportsProcessStyle } from "../appearance";
import { dshFileRead, dshStopReceipt, geminiCommandOutput, type ActivityFile } from "../activity-details";
import { Icon } from "../icons";
import { buildEditDiffPreview } from "../diff";
import {
  cancelDraggedPointer,
  PointerTapGuard,
  releaseDraggedPointer,
} from "../pointer-tap";
import { isToolFailure, presentTool } from "../tool-presentation";
import { readableToolInput, compactSearchResult, codexSearchResult, geminiSearchResult } from "../tool-details";
import { RawToolData, ToolInput, ToolOutput, SearchMatches } from "./ToolDetails";
import { sessionMessageForTool } from "../session-message-receipts";
import type { SessionMessageToolContext } from "../session-messages";
import { SessionMessageToolDetails, SessionMessageToolStatus } from "./SessionMessageToolDetails";
import { DshActivityLabel } from "./DshActivityLabel";
import { OpenProcessTools } from "../process-appearance";
import { dshToolPresentation, dshToolStatus, geminiToolInput, toolSearchQuery } from "../dsh-activity";
import { compactToolLabel } from "../process-steps";
import { ActivityFileDetails, DshCommandDetails, DshStopDetails, DshTodoDetails } from "./DshToolDetails";

function EditDiff({ oldString, newString, serverDiff }: {
  oldString: string; newString: string; serverDiff?: string | null;
}) {
  const preview = useMemo(
    () => buildEditDiffPreview(oldString, newString, serverDiff),
    [oldString, newString, serverDiff],
  );
  if (preview.source === "server") {
    return <pre className="tool-pre tool-diff">{preview.diff}</pre>;
  }
  return (
    <>
      <pre className="diff-pre">
        {preview.lines.map((line, index) => (
          <span key={index} className={"diff-" + line.type}>
            {(line.type === "add" ? "+" : line.type === "del" ? "−" : " ") + " " + line.text + "\n"}
          </span>
        ))}
      </pre>
      {preview.truncated && (
        <div className="tool-diff-note">服务端未返回 diff，已用有界预览省略 {preview.omittedLines} 行。</div>
      )}
    </>
  );
}

// Only decorate small patches. A large or unfamiliar diff remains intact
// in a single scrollable text node instead of creating thousands of spans.
function CodexPatch({ diff, truncated }: { diff: string; truncated?: boolean | null }) {
  const lines = diff.length <= 64 * 1024 ? diff.split("\n", 401) : null;
  return <>
    {lines && lines.length <= 400
      ? <pre className="diff-pre codex-patch">{lines.map((line, i) => {
          const change = line.startsWith("+") && !line.startsWith("+++ ") ? "add"
            : line.startsWith("-") && !line.startsWith("--- ") ? "del" : "ctx";
          return <span key={i} className={"diff-" + change}>{line}{i < lines.length - 1 && "\n"}</span>;
        })}</pre>
      : <pre className="tool-pre tool-diff">{diff}</pre>}
    {truncated && <div className="tool-diff-note">文件改动已截断</div>}
  </>;
}

export function ToolCallCard({ block, active = true, groupedEngine, liveTodo, taskTitle, sessionMessages, sessionLink, onOpenSession }: {
  block: ToolBlock; active?: boolean; groupedEngine?: Engine; liveTodo?: boolean; taskTitle?: string;
} & SessionMessageToolContext) {
  const dsh = !!groupedEngine;
  const compact = supportsProcessStyle(groupedEngine);
  const gemini = groupedEngine === "antigravity";
  const input = gemini ? geminiToolInput(block.input) : block.input;
  const dshRead = groupedEngine === "dsh" && block.tool === "read";
  const dshStop = groupedEngine === "dsh" && block.tool === "job_kill";
  const opened = useContext(OpenProcessTools);
  const itemKey = "tool:" + block.tool_use_id;
  const [open, setOpen] = useState(() => opened?.current.has(itemKey) ?? false);
  const tapGuard = useRef(new PointerTapGuard());
  const status = !block.done ? "run" : isToolFailure(block) ? "err" : "done";
  const presentation = presentTool(block);
  const message = sessionMessageForTool(block, sessionMessages);
  const inp = block.input as { file_path?: string; old_string?: string; new_string?: string; content?: string };
  const isEdit = block.tool === "Edit";
  const isWrite = block.tool === "Write";
  const streamedOutput = block.output?.trim();
  const finalOutput = block.result?.content?.trim();
  const output = finalOutput || streamedOutput;
  const resultSummary = block.result?.summary?.trim();
  const diff = block.result?.diff || block.diff;
  const hasInput = Object.keys(block.input).length > 0;
  const dshStatus = dsh ? dshToolStatus(block, active) : undefined;
  const codex = groupedEngine === "codex";
  const nativeOutput = open && block.done && !block.result?.truncated && !dshStatus ? block.result?.content : undefined;
  const file = useMemo((): ActivityFile | undefined => {
    if (!nativeOutput) return;
    if (dshRead) return dshFileRead(nativeOutput.trim());
    if (!gemini || !["read", "view_file", "read_file"].includes(block.tool)) return;
    const path = input.file_path ?? input.path ?? (Array.isArray(input.file_paths)
      && input.file_paths.length === 1 ? input.file_paths[0] : undefined);
    if (typeof path === "string" && path) return { path, code: nativeOutput };
  }, [nativeOutput, dshRead, gemini, block.tool, input.file_path, input.file_paths, input.path]);
  const receipt = dshStop && nativeOutput ? dshStopReceipt(nativeOutput.trim(), input.job_id) : undefined;
  const nativeWeb = codex && block.category === "web_search";
  const search = (compact && block.tool === "ToolSearch") || (codex && block.tool === "tool_search");
  const matches = useMemo(() => {
    if (!compact || !open || !block.done || dshStatus) return null;
    if (nativeWeb) return codexSearchResult(block.tool, block.category, block.input, output ?? "");
    if (!output || block.result?.truncated) return null;
    if (gemini) return geminiSearchResult(block.tool, block.input, output);
    return codex ? codexSearchResult(block.tool, block.category, block.input, output)
      : compactSearchResult(block.tool, block.input, output);
  }, [compact, codex, gemini, nativeWeb, open, block.done, block.tool, block.category, block.input, dshStatus, output, block.result?.truncated]);
  const activity = dsh && !message && !search ? dshToolPresentation(block, presentation, open, groupedEngine) : null;
  const short = activity && groupedEngine ? compactToolLabel(block, groupedEngine) : undefined;
  const codeSearch = compact && block.tool === "Grep";
  const fileSearch = compact && block.tool === "Glob";
  const hasBody = !!(
    block.progress || resultSummary || diff || output
    || (nativeWeb && block.done && !dshStatus && activity?.summary)
    || block.result?.exit_code != null || block.result?.duration_ms != null
    || (hasInput && (!compact || message || isEdit || isWrite || activity?.todos
      || (!search && readableToolInput(input).length)))
  );
  const summary = !codex && !gemini && dshStatus === "failed"
    ? (resultSummary || output || activity?.summary)?.split("\n", 1)[0] : short?.summary || activity?.summary;
  const header = search ? (
    <DshActivityLabel icon="search" title="查找工具" showChevron={false} status={dshStatus}
      summary={toolSearchQuery(block.input, matches?.kind === "tools" ? matches.names.length : undefined)} />
  ) : activity ? (
    <DshActivityLabel icon={short?.icon ?? (codeSearch ? "research" : fileSearch ? "folder" : activity.icon)}
      title={short?.title ?? (codeSearch ? "搜索代码" : fileSearch ? "查找文件"
        : (codex || gemini) && activity.title === "终端" && dshStatus === "running" ? "正在运行命令" : activity.title)}
      showChevron={false}
      status={dshStatus}
      summary={receipt || (matches?.kind === "codex-web" && (matches.queries.length === 1 || matches.note === activity.summary)) ? undefined
        : summary === taskTitle ? undefined : summary} />
  ) : (
    <>
      <span className="tool-ic"><Icon name={presentation.icon} size={15} /></span>
      <span className="tool-nm">{message
        ? block.tool.endsWith("send_message_to_thread") ? "send_message_to_thread" : "send_message"
        : presentation.title}</span>
      <span className="tool-arg">{presentation.subtitle}</span>
      {message ? <SessionMessageToolStatus message={message} pending={active && !block.done} /> : <span className={`tool-st ${status}`}>
        {status === "done" ? <Icon name="verify" size={16} />
          : status === "err" ? <Icon name="close" size={16} />
          : null}
      </span>}
      {hasBody && !compact && (
        <span className="tool-chev"><Icon name="chev" size={16} sw={2} /></span>
      )}
    </>
  );
  const busy = dshStatus === "running" && <span className="flow-busy">进行中</span>;
  if (!hasBody) {
    return (
      <div className="tool tool-static" data-process-item={dsh ? itemKey : undefined}>
        <div className="tool-h">{header}{busy}</div>
      </div>
    );
  }
  const panelClass = message ? " session-message-tool" : activity?.todos
    ? " dsh-tool-panel dsh-todo-panel" : activity?.command ? " dsh-tool-panel" : "";
  return (
    <><details className={`tool${panelClass}`} data-process-item={dsh ? itemKey : undefined} open={open}>
      <summary className="tool-h"
        onPointerDown={(event) => {
          tapGuard.current.pointerDown(
            event.pointerId, event.clientX, event.clientY);
          event.currentTarget.setPointerCapture?.(event.pointerId);
        }}
        onPointerMove={(event) => {
          if (tapGuard.current.pointerMove(
            event.pointerId, event.clientX, event.clientY,
          )) {
            releaseDraggedPointer(
              event.currentTarget, event.pointerId, event.pointerType);
          }
        }}
        onPointerUp={(event) => tapGuard.current.pointerUp(event.pointerId)}
        onPointerCancel={(event) => {
          cancelDraggedPointer(
            tapGuard.current,
            event.currentTarget, event.pointerId, event.pointerType);
        }}
        onClick={(event) => {
          event.preventDefault();
          if (!tapGuard.current.consumeClick(event.detail)) return;
          if (dsh && event.detail > 0) event.currentTarget.blur();
          if (open) opened?.current.delete(itemKey);
          else opened?.current.add(itemKey);
          setOpen(!open);
        }}>{header}
        {busy}
      </summary>
      {open && <div className="tool-b">
        {short && activity?.summary && activity.summary !== short.summary && <div className="tool-progress">{activity.summary}</div>}
        {message ? <SessionMessageToolDetails block={block} message={message} showRaw={!compact}
          sessionLink={sessionLink} onOpenSession={onOpenSession} /> : <>
        {block.progress && <div className="tool-progress">{block.progress}</div>}
        {resultSummary && resultSummary !== output && !(compact && resultSummary === activity?.summary) && (
          <div className="tool-progress">{resultSummary}</div>
        )}
        {file ? <ActivityFileDetails file={file} /> : receipt ? <DshStopDetails receipt={receipt}
          reason={typeof input.reason === "string" ? input.reason : undefined} />
        : matches && !activity?.command ? <>
          {!search && !nativeWeb && <ToolInput input={input} omit={["query", "pattern"]} showRaw={false} />}
          <SearchMatches result={matches} truncated={block.result?.truncated} />
        </> : search ? null : activity?.command ? <>
          {gemini && typeof input.cwd === "string" && input.cwd && <div className="tool-lbl">{input.cwd}</div>}
          <DshCommandDetails command={activity.command} truncated={block.result?.truncated}
            claudeLabel={codex ? "终端" : compact ? activity.title : undefined} exitCode={block.result?.exit_code}
            status={dshStatus ?? (block.result && block.done ? "succeeded" : undefined)}
            output={matches ? undefined : !finalOutput ? block.output
              : gemini && block.result && !block.result.truncated
                ? geminiCommandOutput(block.result.content, block.result.exit_code) : block.result?.content} />
          {matches && <SearchMatches result={matches} />}
          {!compact && <RawToolData label="原始参数" value={block.input} />}
        </> : activity?.todos ? <>
          <DshTodoDetails todos={activity.todos} live={!!liveTodo && (!dshStatus || dshStatus === "running")} />
          {!codex && <RawToolData label="原始记录" iconOnly value={{ input: block.input, result: block.result ?? block.output }} />}
        </> : isEdit ? (
          <>
            <div className="tool-lbl">{inp.file_path}</div>
            <EditDiff oldString={inp.old_string || ""} newString={inp.new_string || ""} serverDiff={diff} />
          </>
        ) : isWrite ? (
          <>
            <div className="tool-lbl">{inp.file_path}</div>
            <pre className="tool-pre">{inp.content}</pre>
          </>
        ) : dshStop && typeof input.job_id === "string" ? (
          <div className="tool-progress">{input.job_id}</div>
        ) : hasInput ? (
          <ToolInput input={input} showRaw={!compact && !dshRead && !dshStop} />
        ) : null}
        {diff && !isEdit && (codex || gemini
          ? <CodexPatch diff={diff} truncated={block.result?.truncated} /> : <>
            <div className="tool-lbl">Diff</div>
            <pre className="tool-pre tool-diff">{diff}</pre>
          </>
        )}
        {output && !file && !receipt && !matches && !activity?.command && !(codex && diff && output === resultSummary && !dshStatus)
          && (!activity?.todos || dshStatus === "failed") && (
          <ToolOutput output={output} truncated={block.result?.truncated}
            label={(dsh ? dshStatus === "failed" : block.result?.is_error) ? "输出（失败）"
              : presentation.group === "搜索" ? "搜索结果" : "输出"} />
        )}
        {block.result && !((codex || gemini) && activity?.command) && (block.result.exit_code != null || block.result.duration_ms != null) && (
          <div className="tool-meta">
            {block.result.exit_code != null && <span>exit {block.result.exit_code}</span>}
            {block.result.duration_ms != null && <span>{Math.max(0, block.result.duration_ms / 1000).toFixed(1)}s</span>}
          </div>
        )}
        </>}
      </div>}
    </details>
    {!open && busy && short?.hint && <div className="flow-hint">
      <Icon name="term" size={14} /><span>{short.hint}</span>
    </div>}</>
  );
}
