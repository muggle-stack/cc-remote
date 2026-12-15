import type { Components } from "react-markdown";

// Strip react-markdown's AST node before forwarding cell attributes.
export const markdownTableComponents: Components = {
  table: ({ node: _node, ...props }) => (
    <div className="markdown-table-scroll" tabIndex={0} role="region" aria-label="表格">
      <table {...props} />
    </div>
  ),
  th: ({ node: _node, children, ...props }) => (
    <th {...props}><div className="markdown-table-cell">{children}</div></th>
  ),
  td: ({ node: _node, children, ...props }) => (
    <td {...props}><div className="markdown-table-cell">{children}</div></td>
  ),
};
