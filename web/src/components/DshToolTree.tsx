import { memo } from "react";
import type { Engine } from "../protocol";
import type { ProcessBlock, ToolBlock } from "../domain/conversation";
import { dshToolRoots } from "../dsh-activity";
import type { SessionMessageToolContext } from "../session-messages";
import { ToolCallCard } from "./ToolCallCard";

// The elapsed-time clock ticks while many completed steps stay visible.
const ActivityTool = memo(ToolCallCard);

/** Native PTC enclosure, never guessed from tool names or completion order. */
export default function DshToolTree({ tools, engine, active, liveTodoId, task, ...session }: {
  tools: ToolBlock[]; engine?: Engine; active: boolean; liveTodoId?: string; task?: ProcessBlock;
} & SessionMessageToolContext) {
  const card = (tool: ToolBlock) => (
    <ActivityTool key={tool.tool_use_id} block={tool} active={active} groupedEngine={engine ?? "dsh"}
      taskTitle={task?.parent_id === tool.tool_use_id && task.command && task.command === tool.input.command
        ? task.title.trim() : undefined}
      liveTodo={tool.tool_use_id === liveTodoId} {...session} />
  );
  const roots = dshToolRoots(tools, engine);
  if (roots.length === tools.length) return <>{tools.map(card)}</>;
  const rendered = new Set<string>();
  const byParent = new Map<string, ToolBlock[]>();
  for (const tool of tools) {
    if (!tool.parent_id) continue;
    const children = byParent.get(tool.parent_id) ?? [];
    children.push(tool);
    byParent.set(tool.parent_id, children);
  }
  const render = (tool: ToolBlock, visited: Set<string>) => {
    rendered.add(tool.tool_use_id);
    const path = new Set([...visited, tool.tool_use_id]);
    const children = (byParent.get(tool.tool_use_id) ?? []).filter(child => !path.has(child.tool_use_id));
    return <div key={tool.tool_use_id} className="dsh-tool-node">
      {card(tool)}
      {children.length > 0 && path.size < 32 && <div className="dsh-tool-children">
        {children.map(child => render(child, path))}
      </div>}
    </div>;
  };
  const tree = roots.map(tool => render(tool, new Set()));
  // Truncated/cyclic relationships must not hide otherwise readable tools.
  const remaining = tools.filter(tool => !rendered.has(tool.tool_use_id));
  return <div className="dsh-tool-tree">{tree}{remaining.map(card)}</div>;
}
