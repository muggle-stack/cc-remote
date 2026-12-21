import type { AutoCompact, CodexContext, ContextReport } from "../protocol";
import type { ContextReadout } from "../composer-readout-cache";
import { workContextMetrics } from "../work-context";
import { codexContextPresentation } from "../codex-context";
interface Props {
  report: ContextReport | null;
  work?: boolean;
  codexContext?: CodexContext | null;
  autoCompact?: AutoCompact | null;
  codex?: boolean;
  dsh?: boolean;
  retained?: ContextReadout;
}


export default function ContextPopover(p: Props) {
  const workMode = !!p.work;
  const work = workMode && p.report ? workContextMetrics(p.report) : null;
  const recentCodex = p.codex && p.report?.source !== "native_estimate";
  const hasCapacity = !recentCodex && (p.report?.max_tokens ?? 0) > 0;
  const codexContext = codexContextPresentation(p.codexContext, p.report);
  const nativeCodex = p.codex && !recentCodex && hasCapacity;
  const usage = (tokens: number, percentage: number) => hasCapacity
    ? `${tokens.toLocaleString()} / ${p.report!.max_tokens.toLocaleString()} (${p.dsh && percentage > 0 && percentage < 1 ? "<1" : percentage.toFixed(0)}%)`
    : `${tokens.toLocaleString()} tokens`;
  const retained = !p.report ? p.retained : undefined;

  return (
    <div className={"ctx-pop" + (workMode ? " work-ctx-pop" : "")}
      role="dialog" aria-label={workMode ? "Work 上下文占用" : "上下文占用"}>
      {p.report && (workMode ? work : true) ? workMode ? (
        <>
          <div className="ctx-pop-row">
            <span>{recentCodex ? "最近请求用量" : work!.hasBreakdown ? "会话新增上下文" : "上下文窗口"}</span>
            <span className="ctx-pop-nums">
              {recentCodex ? usage(p.report.total_tokens, 0)
                : usage(work!.sessionTokens, work!.sessionPercentage)}
            </span>
          </div>
          {hasCapacity && (
            <div className="ctx-pop-bar"><i style={{
              width: `${Math.min(work!.sessionPercentage, 100)}%`,
            }} /></div>
          )}
          {work!.hasBreakdown && !recentCodex && (
            <div className="work-ctx-details">
              <div className="ctx-pop-row"><span>真实总占用</span>
                <span className="ctx-pop-nums">
                  {usage(work!.totalTokens, work!.totalPercentage)}
                </span>
              </div>
              <div className="ctx-pop-row"><span>Work 启动基线</span>
                <span className="ctx-pop-nums">
                  {work!.fixedTokens.toLocaleString()}
                </span>
              </div>
            </div>
          )}
          {p.report.model && <div className="ctx-pop-foot">{p.report.model}</div>}
        </>
      ) : (
        <>
          <div className="ctx-pop-row"><span>{recentCodex ? "最近请求用量" : p.dsh && p.report.source === "native_estimate" ? "上下文估算" : "上下文窗口"}</span>
            <span className="ctx-pop-nums">
              {usage(p.report.total_tokens, p.report.percentage)}
            </span>
          </div>
          {hasCapacity && (
            <div className="ctx-pop-bar"><i style={{
              width: `${Math.min(p.report.percentage, 100)}%`,
            }} /></div>
          )}
          {p.report.categories.length > 0 && (
            <div className="ctx-pop-cats">
              {p.report.categories.map((category, index) => (
                <div className="ctx-pop-cat" key={index}>
                  <span className="ctx-cat-dot"
                    style={{ background: category.color }} />
                  <span className="ctx-pop-cat-name">{category.name}</span>
                  <span className="ctx-pop-cat-tok">
                    {category.tokens.toLocaleString()}
                  </span>
                </div>
              ))}
            </div>
          )}
          {nativeCodex && <div className="ctx-pop-cats">
            <div className="ctx-pop-cat"><span className="ctx-pop-cat-name">剩余空间</span>
              <span className="ctx-pop-cat-tok">{Math.max(0, p.report.max_tokens - p.report.total_tokens).toLocaleString()}</span></div>
            {codexContext.threshold != null && <div className="ctx-pop-cat">
              <span className="ctx-pop-cat-name">压缩预留</span>
              <span className="ctx-pop-cat-tok">{Math.max(0, p.report.max_tokens - codexContext.threshold).toLocaleString()}</span>
            </div>}
          </div>}
          {p.report.model && <div className="ctx-pop-foot">{p.report.model}</div>}
        </>
      ) : <div className="ctx-pop-row">
        <span>{retained ? "上次同步" : "上下文窗口"}</span>
        <span className="ctx-pop-nums">{retained
          ? workMode && retained.session_tokens != null
            ? `${retained.session_tokens.toLocaleString()} tokens`
            : `${retained.total_tokens.toLocaleString()} tokens`
          : "—"}</span>
      </div>}
      {p.autoCompact && <>
        <div className="ctx-pop-row"><span>生效压缩阈值</span>
          <span className="ctx-pop-nums">{p.report?.auto_compact_threshold_tokens?.toLocaleString()
            ?? (p.autoCompact.applied_mode === "custom"
              ? p.autoCompact.applied_threshold_tokens?.toLocaleString() ?? "待确认"
              : "Claude 默认值")}</span>
        </div>
        {p.autoCompact.pending && <div className="ctx-pop-status" role="status">
          已保存 {p.autoCompact.mode === "custom"
            ? p.autoCompact.threshold_tokens?.toLocaleString() : "默认值"}，等待生效
        </div>}
      </>}
      {p.dsh && p.report?.source === "native_estimate" && <div className="ctx-pop-foot">
        按 DSH 原生估算显示，随新增内容和上下文压缩更新。
      </div>}
      {p.codexContext && <>
        <div className="ctx-pop-row"><span>生效压缩阈值</span>
          <span className="ctx-pop-nums">{codexContext.threshold?.toLocaleString()
            ?? (p.codexContext.max_context_tokens == null ? "Codex 默认值" : "待确认")}</span>
        </div>
        {codexContext.status && <div className="ctx-pop-status" role="status">
          {codexContext.status}
        </div>}
      </>}
    </div>
  );
}
