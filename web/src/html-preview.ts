import { parse, type DefaultTreeAdapterTypes } from "parse5";
import { installPreviewEscape, installPreviewShortcutRelay } from "./preview-keyboard";
import { installViewerZoom } from "./viewer-zoom";

const STATIC_PREVIEW_CSP =
  "default-src 'none'; img-src data: blob:; style-src 'unsafe-inline'; "
  + "font-src data:; object-src 'none'; frame-src 'none'; form-action 'none'; "
  + "base-uri 'none'";
const INTERACTIVE_PREVIEW_CSP =
  STATIC_PREVIEW_CSP + "; script-src 'unsafe-inline'";

const MAX_INLINE_FRAMES = 8;
const MAX_INLINE_FRAME_BYTES = 2 * 1024 * 1024;
const HTML5_DOCTYPE = /^[\t\n\f\r ]*<!doctype[\t\n\f\r ]+html[\t\n\f\r ]*>/i;
const INLINE_ICON = /^data:image\/(?:png|jpeg|gif|webp|avif|svg\+xml);base64,/i;

function inlineIcon(rel?: string | null, href?: string | null) {
  return rel?.toLowerCase() === "icon" && INLINE_ICON.test(href ?? "");
}

// Keep the original document wrappers and raw script text. Only pay for
// source positions when removing fallback markup or resource hints. A live
// srcdoc would tokenize noscript differently from the inert template.
function stripFrameFallbacksAndHints(source: string, scripts: boolean) {
  const doc = parse(source, { scriptingEnabled: false, sourceCodeLocationInfo: true });
  const pending: DefaultTreeAdapterTypes.ChildNode[] = [...doc.childNodes];
  const cuts: [number, number][] = [];
  while (pending.length) {
    const node = pending.pop()!;
    if (!("tagName" in node)) continue;
    if (node.tagName === "link") {
      const rel = node.attrs.find(a => a.name === "rel")?.value;
      const href = node.attrs.find(a => a.name === "href")?.value;
      if (inlineIcon(rel, href) || rel?.toLowerCase().split(/[\t\n\f\r ]+/).includes("stylesheet")) continue;
    }
    if (node.tagName === "link" || (scripts && node.tagName === "noscript")) {
      const location = node.sourceCodeLocation;
      if (location) cuts.push([location.startOffset, location.endOffset]);
    } else {
      for (const child of node.childNodes) pending.push(child);
    }
  }
  let start = 0;
  const kept: string[] = [];
  for (const [from, to] of cuts.sort((a, b) => a[0] - b[0])) {
    if (from > start) kept.push(source.slice(start, from));
    start = Math.max(start, to);
  }
  return kept.join("") + source.slice(start);
}

function insertFramePolicy(source: string, meta: string) {
  const html = source.replace(/^\uFEFF/, "");
  let start = 0;
  // Only a document-level doctype may precede the policy. Do not search
  // past markup or mistake a declaration inside a license comment for it.
  if (/^[\t\n\f\r ]*<!--/.test(html)) {
    const doc = parse(html, { sourceCodeLocationInfo: true });
    const doctype = doc.childNodes.find(node => node.nodeName === "#documentType");
    if (!doctype?.sourceCodeLocation) return meta + source;
    start = doctype.sourceCodeLocation.startOffset;
  }
  const prefix = html.slice(start).match(HTML5_DOCTYPE)?.[0];
  if (!prefix) return meta + source;
  const end = start + prefix.length;
  return html.slice(0, end) + meta + html.slice(end);
}

// Parse only in inert trees. A child gets inline code and postMessage,
// never a resource resolver, the Bridge port or its parent's CDN allowlist.
function isolateFrame(frame: Element, checkCode?: (source: string) => void): string | undefined {
  let source = frame.getAttribute("srcdoc");
  if (!(frame instanceof HTMLIFrameElement) || !source || frame.hasAttribute("src"))
    return "嵌入页面需将内容写在 srcdoc 中，且不能指定 src 地址。";
  if (source.length > MAX_INLINE_FRAME_BYTES || new Blob([source]).size > MAX_INLINE_FRAME_BYTES)
    return "单个嵌入页面不能超过 2 MiB。";
  // Charge the original bytes even for tags that do not survive filtering.
  checkCode?.(source);
  // An author's empty sandbox must keep scripts disabled.
  const scripts = !frame.hasAttribute("sandbox") || frame.sandbox.contains("allow-scripts");
  const child = document.createElement("template");
  child.innerHTML = source;
  const needsFilter = () => (scripts && child.content.querySelector("noscript"))
    || Array.from(child.content.querySelectorAll('link:not([rel~="stylesheet" i])'))
      .some(link => !inlineIcon(link.getAttribute("rel"), link.getAttribute("href")));
  if (needsFilter()) {
    source = stripFrameFallbacksAndHints(source, scripts);
    child.innerHTML = source;
    if (needsFilter()) return "嵌入页面包含无法安全处理的资源或回退内容。";
  }
  if (child.content.querySelector(
    'base, iframe, frame, frameset, object, embed, meta[http-equiv="refresh" i], script[src], link[rel~="stylesheet" i]',
  )) return "嵌入页面仅支持单层内联内容，不支持自定义地址、自动跳转或外部脚本和样式。";
  frame.setAttribute("sandbox", scripts ? "allow-scripts" : "");
  frame.removeAttribute("allow");
  frame.removeAttribute("allowfullscreen");
  frame.referrerPolicy = "no-referrer";
  const csp = scripts ? INTERACTIVE_PREVIEW_CSP : STATIC_PREVIEW_CSP;
  const meta = `<meta http-equiv="Content-Security-Policy" content="${csp}">`;
  const keyboard = scripts ? `<script>(${installPreviewEscape.toString()})();</script>` : "";
  frame.srcdoc = insertFramePolicy(source, meta + keyboard);
}

/** Remove unsupported frames and report the first reason to the preview UI. */
export function prepareInlineFrames(root: ParentNode, checkCode?: (source: string) => void) {
  let kept = 0;
  let reason: string | undefined;
  for (const frame of root.querySelectorAll("iframe")) {
    const problem = kept < MAX_INLINE_FRAMES ? isolateFrame(frame, checkCode)
      : `每页最多支持 ${MAX_INLINE_FRAMES} 个嵌入页面。`;
    if (problem) {
      frame.remove();
      reason ??= problem;
    } else kept++;
  }
  return reason;
}

export type HtmlPreviewTheme = "light" | "dark";
// Both preview paths rebuild <html>. Styles are handled by their own CSS
// processors. Never pass through event handlers or URL-bearing attributes.
export const PREVIEW_ROOT_ATTRIBUTE = /^(?:class|id|lang|dir|data-[a-z0-9_.-]+)$/;
export interface HtmlPreviewRootAttributes {
  html: Record<string, string>;
  body: Record<string, string>;
}

const LIGHT_THEME = "color-scheme:light;--foreground:#111726;--background:#fff;"
  + "--card:#f7f9fc;--card-foreground:#111726;--primary:#2e6ff0;"
  + "--primary-foreground:#fff;--secondary:#eff3fa;--secondary-foreground:#33405a;"
  + "--muted:#eff3fa;--muted-foreground:#57627a;--accent:#e8efff;"
  + "--accent-foreground:#1b54d1;--destructive:#cf222e;--border:#d4ddec;"
  + "--input:#d4ddec;--ring:#2e6ff0;--viz-series-1:#2e6ff0;"
  + "--viz-series-2:#168a72;--viz-series-3:#c56b32;--viz-series-4:#8b5cc7;"
  + "--viz-series-5:#64748b";
const DARK_THEME = "color-scheme:dark;--foreground:#ecedf3;--background:#0d0e15;"
  + "--card:#16171f;--card-foreground:#ecedf3;--primary:#8590ff;"
  + "--primary-foreground:#0d0e15;--secondary:#1d1e28;--secondary-foreground:#c9cad5;"
  + "--muted:#1d1e28;--muted-foreground:#9a9bb0;--accent:#252746;"
  + "--accent-foreground:#a3acff;--destructive:#f0665d;--border:#31323f;"
  + "--input:#31323f;--ring:#8590ff;--viz-series-1:#8590ff;"
  + "--viz-series-2:#4cc9a4;--viz-series-3:#f2a65a;--viz-series-4:#c084fc;"
  + "--viz-series-5:#94a3b8";

const BASE_STYLE = "*{box-sizing:border-box}"
  + "body{margin:0;padding:18px;color:var(--foreground);background:var(--background);font:15px/1.65 "
  + "system-ui,-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
  + "overflow-wrap:anywhere}img,svg,canvas,video{max-width:100%;height:auto}"
  + "table{display:block;max-width:100%;overflow-x:auto;border-collapse:collapse}"
  + "pre{max-width:100%;white-space:pre-wrap;overflow-wrap:anywhere}"
  + "a{color:var(--primary)}"
  // An authored light page may set a white button background under our dark
  // color-scheme. Follow its text color without overriding authored button CSS.
  + ":where(button:enabled){color:inherit}";

function previewThemeStyle(theme?: HtmlPreviewTheme): string {
  if (theme === "dark") return `:root{${DARK_THEME}}`;
  if (theme === "light") return `:root{${LIGHT_THEME}}`;
  return `:root{${LIGHT_THEME}}@media(prefers-color-scheme:dark){:root{${DARK_THEME}}}`;
}

function serializeAttributes(attributes: Record<string, string>): string {
  return Object.entries(attributes).map(([name, value]) => {
    const serialized = value.replaceAll("&", "&amp;").replaceAll('"', "&quot;")
      .replaceAll("<", "&lt;").replaceAll(">", "&gt;");
    return ` ${name}="${serialized}"`;
  }).join("");
}

function documentWithCsp(
  head: string,
  body: string,
  csp: string,
  theme?: HtmlPreviewTheme,
  attributes?: HtmlPreviewRootAttributes,
): string {
  const html = { ...(theme ? { "data-theme": theme } : {}), ...attributes?.html };
  const authoredTheme = html["data-theme"];
  const scheme = authoredTheme === "light" || authoredTheme === "dark" ? authoredTheme : theme;
  return `<!doctype html><html${serializeAttributes(html)}><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${csp}"><meta name="viewport" content="width=device-width,initial-scale=1"><style>${previewThemeStyle(scheme)}${BASE_STYLE}</style>${head}</head><body${serializeAttributes(attributes?.body ?? {})}>${body}</body></html>`;
}

export function buildSandboxDocument(
  body: string,
  head = "",
  theme?: HtmlPreviewTheme,
): string {
  return documentWithCsp(head, body, STATIC_PREVIEW_CSP, theme);
}

export function buildInteractiveSandboxDocument(
  body: string,
  head = "",
  theme?: HtmlPreviewTheme,
  attributes?: HtmlPreviewRootAttributes,
): string {
  const keyboard = `(${installPreviewEscape.toString()})();(${installPreviewShortcutRelay.toString()})();`;
  return documentWithCsp(`<script>${keyboard}(${installViewerZoom.toString()})();</script>${head}`,
    body, INTERACTIVE_PREVIEW_CSP, theme, attributes);
}
