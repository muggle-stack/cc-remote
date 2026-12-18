import { Icon } from "../icons";
import type { PendingQuery } from "../reducer";

interface ChipProps {
  query: PendingQuery;
  onOpen: (query: PendingQuery) => void;
  onRemove: () => void;
}

export function QueuedQueryChip({
  query, onOpen, onRemove,
}: ChipProps) {
  const fallback = (query.imageCount ?? query.images?.length ?? 0) > 0
    ? "图片" : "附件";
  const waiting = query.queueWaitReason === "claude_background_tasks";
  const badge = query.queueState === "failed"
    ? query.deliveryUnknown ? "发送未确认" : "未发送"
    : query.queueState === "submitting"
      ? "提交中"
      : waiting
        ? query.prompt === "/compact" ? "已排队 · 等待后台任务" : "等待后台任务"
        : query.queueKind === "replace" ? "替换" : "排队";
  return (
    <span className={`qchip${query.queueError ? " error" : ""}`}>
      <button type="button" className="qsummary"
        disabled={!query.msg_id}
        aria-label={query.deliveryUnknown ? "查看未确认消息" : "查看排队消息"}
        aria-description={waiting ? "等待 Claude 后台任务结束" : undefined}
        onClick={() => onOpen(query)}>
        <span className="qbadge">{badge}</span>
        <span className="qt">{query.prompt || fallback}</span>
      </button>
      <button type="button" className="qx" onClick={onRemove}
        aria-label={query.deliveryUnknown ? "删除本地未确认消息" : "移出队列"}>
        <Icon name="close" size={12} />
      </button>
    </span>
  );
}
