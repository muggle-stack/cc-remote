import type { Link, Nodes, Root, RootContent, Text } from "mdast";
import type { Plugin } from "unified";

export interface LocalFileTarget {
  path: string;
  line?: number;
  column?: number;
}

const SCHEME = /^[A-Za-z][A-Za-z0-9+.-]*:/;
const WINDOWS_PATH = /^[A-Za-z]:[\\/]/;
const MAX_SOURCE_POSITION = 10_000_000;

function sourcePosition(value: string | undefined): number | undefined {
  if (!value) return undefined;
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) && parsed > 0
    && parsed <= MAX_SOURCE_POSITION ? parsed : undefined;
}

/** Parse links emitted by Claude/Codex such as `/cwd/file.py:731` or `#L731`.
 * Network URLs and in-document anchors deliberately remain normal links. */
export function parseLocalFileTarget(rawHref: string): LocalFileTarget | null {
  let value = rawHref.trim();
  if (!value || value.startsWith("#") || value.startsWith("//")) return null;

  if (/^file:\/\//i.test(value)) {
    try {
      const url = new URL(value);
      if (url.hostname && url.hostname !== "localhost") return null;
      value = `${url.pathname}${url.hash}`;
    } catch {
      return null;
    }
  } else if (SCHEME.test(value) && !WINDOWS_PATH.test(value)) {
    return null;
  }

  let line: number | undefined;
  let column: number | undefined;
  const hashAt = value.indexOf("#");
  if (hashAt >= 0) {
    const fragment = value.slice(hashAt + 1);
    value = value.slice(0, hashAt);
    const match = /^(?:L|line-)?(\d+)(?:[-:]?C?(\d+))?/i.exec(fragment);
    line = sourcePosition(match?.[1]);
    column = sourcePosition(match?.[2]);
  }

  value = value.split("?", 1)[0];
  if (!line) {
    const suffix = /:(\d+)(?::(\d+))?$/.exec(value);
    const parsedLine = sourcePosition(suffix?.[1]);
    if (suffix && parsedLine) {
      value = value.slice(0, suffix.index);
      line = parsedLine;
      column = sourcePosition(suffix[2]);
    }
  }

  try {
    value = decodeURIComponent(value);
  } catch {
    return null;
  }
  if (!value || value.includes("\0")) return null;
  return { path: value, line, column };
}

// A double slash can introduce a network authority. Only consider common
// filesystem roots, and require a second, unambiguous link to the same file.
const EXTRA_ROOT_SLASH = /^\/\/(?:Users|Volumes|home|root|tmp|private|var|opt|mnt|workspaces?)\//;

/** Check the source before URL escaping makes literal padding in angle
 * brackets indistinguishable from an encoded space in a filename. */
function trimLinkPadding(node: Link, source: string) {
  const path = node.url.replace(/^[ \t]+(?=\/(?!\/))/, "");
  if (path === node.url) return;
  const start = node.position?.start.offset;
  const end = node.position?.end.offset;
  if (start == null || end == null) return;
  const labelEnd = node.children.at(-1)?.position?.end.offset ?? start + 1;
  if (/^\]\(\s*<[ \t]+\/(?!\/)/.test(source.slice(labelEnd, end))) {
    node.url = path;
  }
}

// Missing closing '>' leaves the whole link in a prose text node. Never
// reinterpret escapes, images, network authorities or a partial destination.
function recoverFileLinks(node: Text, source: string) {
  const value = node.value;
  if (!value.includes("](<")) return;
  const start = node.position?.start.offset, end = node.position?.end.offset;
  if (start == null || end == null || source.slice(start, end) !== value) return;
  const result: (Text | Link)[] = [];
  const pattern = /\[([^[\]\r\n]+)\]\(<((?:\/(?![\\/])|[a-zA-Z]:[\\/])[^\s<>()[\]]+)\)/g;
  let cursor = 0;
  for (const match of value.matchAll(pattern)) {
    const [, label, path] = match;
    const previous = source[start + match.index - 1];
    if (previous === "!" || previous === "\\" || !label.trim()) continue;
    const target = parseLocalFileTarget(path);
    if (!target || /^\/[\\/]/.test(target.path)) continue;
    if (match.index > cursor) result.push({ type: "text", value: value.slice(cursor, match.index) });
    // Keep drive letters out of the URL scheme slot until the local file
    // renderer decodes the destination. No change to the URL allowlist.
    const url = WINDOWS_PATH.test(path)
      ? path.replace(":", "%3A").replace(/:(\d+(?::\d+)?)$/, "#L$1")
      : path;
    result.push({ type: "link", url, children: [{ type: "text", value: label }] });
    cursor = match.index + match[0].length;
  }
  if (!cursor) return;
  if (cursor < value.length) result.push({ type: "text", value: value.slice(cursor) });
  return result;
}

export const remarkLocalFileLinks: Plugin<[], Root> = function () {
  return (tree, file) => {
    const source = String(file.value);
    const checkDuplicates = /\]\(\s*<?\/\//.test(source);
    const recover = /\]\(<(?:\/(?!\/)|[a-zA-Z]:[\\/])/.test(source);
    if (!checkDuplicates && !recover && !/<[ \t]+\//.test(source)) return;
    const paths = new Set<string>();
    const candidates: Link[] = [];
    const pending: Nodes[] = [tree];
    while (pending.length) {
      const node = pending.pop()!;
      if (node.type === "link") {
        trimLinkPadding(node, source);
        if (!checkDuplicates) continue;
        if (EXTRA_ROOT_SLASH.test(node.url)) {
          candidates.push(node);
        } else if (node.url.startsWith("/") || /^file:\/\//i.test(node.url)) {
          const target = parseLocalFileTarget(node.url);
          if (target) paths.add(target.path);
        }
      } else if ("children" in node && node.type !== "linkReference") {
        const children: RootContent[] = node.children;
        let updated: RootContent[] | undefined;
        for (const [i, child] of children.entries()) {
          const parts = recover && child.type === "text" && recoverFileLinks(child, source);
          if (parts) {
            updated ??= children.slice(0, i);
            for (const part of parts) updated.push(part);
          } else {
            updated?.push(child);
            if (child.type !== "text") pending.push(child);
          }
        }
        if (updated) node.children = updated;
      }
    }
    // Resolve after traversal so link order does not matter. Keep the clicked
    // link's original escaping and source position. Never modify image URLs.
    for (const node of candidates) {
      const path = node.url.slice(1);
      const target = parseLocalFileTarget(path);
      if (target && paths.has(target.path) && !target.path.includes("\\")
          && !target.path.split("/").includes("..")) node.url = path;
    }
  };
};
