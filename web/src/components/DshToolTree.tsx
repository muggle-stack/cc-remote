import type { Engine } from "../protocol";
import type { ToolBlock } from "../domain/conversation";
import { dshToolRoots } from "../dsh-activity";
import type { SessionMessageToolContext } from "../session-messages";
import { ToolCallCard } from "./ToolCallCard";

/** Native PTC enclosure, never guessed from tool names or completion order. */
export default function DshToolTree({ tools, engine, active, liveTodoId, ...session }: {
  tools: ToolBlock[]; engine?: Engine; active: boolean; liveTodoId?: string;
} & SessionMessageToolContext) {
  // The enclosing activity already summarizes these tools.
  const card = (tool: ToolBlock) => (
    <ToolCallCard key={tool.tool_use_id} block={tool} active={active} groupedEngine={engine ?? "dsh"}
      liveTodo={tool.tool_use_id === liveTodoId} {...session} />
  );
  const roots = dshToolRoots(tools, engine);
  if (roots.length === tools.length) return <>{tools.map(card)}</>;
  const rendered = new Set<string>();
  const byParent = new Map<string, ToolBlock[]>();
  for (const tool of tools) {
    if (tool.parent_id) byParent.set(tool.parent_id, [...(byParent.get(tool.parent_id) ?? []), tool]);
  }
  const render = (tool: ToolBlock, visited: Set<string>) => {
    rendered.add(tool.tool_use_id);
    const path = new Set([...visited, tool.tool_use_id]);
    const children = (byParent.get(tool.tool_use_id) ?? []).filter(child => !path.has(child.tool_use_id));
    return <div key={tool.tool_use_id} className="dsh-tool-node">
      {card(tool)}
      {children.length > 0 && path.size < 32 && <details className="dsh-tool-children">
        <summary>{children.length} 个内部调用</summary>
        {children.map(child => render(child, path))}
      </details>}
    </div>;
  };
  const tree = roots.map(tool => render(tool, new Set()));
  // Truncated/cyclic relationships must not hide otherwise readable tools.
  const remaining = tools.filter(tool => !rendered.has(tool.tool_use_id));
  return <div className="dsh-tool-tree">{tree}{remaining.map(card)}</div>;
}
