import { PanelFrame, PanelExpandButton } from "./RightPanelPresentation";
import { createContext, lazy, Suspense, isValidElement, useCallback, useContext, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState,
  type ComponentProps, type ComponentPropsWithoutRef, type KeyboardEvent as ReactKeyboardEvent,
  type ReactNode, type RefObject } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import { find, ident, parse, tokenize, tokenTypes, walk, type CssNode } from "css-tree";
import { defaultTreeAdapter, parse as parseHtml, type DefaultTreeAdapterTypes } from "parse5";
import type {
  Artifact,
  PreviewAssetState,
  PreviewAuthorizationState,
} from "../reducer";
import { Icon } from "../icons";
import { ArtifactReadingMemory, rememberArtifactReading } from "../artifact-reading-state";
import { LocalFileLink, WebLink } from "./LinkPreview";
import { PanelTabs, type RightPanelView } from "./PanelTabs";
import { GIT_DIFF_PAGE_LINES, pageGitDiff, type GitDiffSection } from "../diff";
import { artifactMediaUrl, classifyPreviewTarget } from "../preview-path";
import { MAX_PREVIEW_SOURCE_BYTES, readPreviewSource } from "../preview-source";
import { parseLocalFileTarget } from "../file-link";
import {
  buildInteractiveSandboxDocument,
  PREVIEW_ROOT_ATTRIBUTE,
  prepareInlineFrames,
  type HtmlPreviewRootAttributes,
  type HtmlPreviewTheme,
} from "../html-preview";
import { isMermaidFenceClass } from "../mermaid";
import { useSanitizedSvgUrl } from "../use-sanitized-svg";
import {
  isMathFenceClass,
  STREAMING_REMARK_PLUGINS,
  useMarkdownMathPlugins,
} from "../markdown-math";
import { MermaidBlock } from "./MermaidBlock";
import { markdownTableComponents } from "./MarkdownTable";
import { PreviewAuthorizationPrompt } from "./PreviewAuthorizationPrompt";
import { PanelResizer } from "./PanelResizer";
import { PdfArtifactPreview } from "./PdfArtifactPreview";
import { VideoArtifactPreview } from "./VideoArtifactPreview";
import { AudioArtifactPreview } from "./AudioArtifactPreview";
import { ZoomableImage } from "./ZoomableImage";
import { ArtifactHeader, type PreviewDeviceSelection } from "./ArtifactHeader";
import ArtifactDownload from "./ArtifactDownload";
import { PanelVisible, RetainedPanelData } from "../right-panel-presentation";
import { previewImageDimension, rehypePreviewHtml } from "../markdown-preview-html";
import { useViewerZoom } from "../use-viewer-zoom";
import { useViewerPages } from "../viewer-pages-context";
import { PagePreviewZoom } from "./PagePreviewZoom";

const EMPTY_GIT_DIFF_SECTIONS: GitDiffSection[] = [];
const MAX_HTML_PREVIEW_ASSETS = 12;
const MAX_HTML_EMBEDDED_CHARS = 12 * 1024 * 1024;
const MAX_MARKDOWN_IMAGE_CACHE_BYTES = 16 * 1024 * 1024;
const SOURCE_PAGE_LINES = 500;
const URL_ATTRIBUTES = new Set(["src", "href", "xlink:href", "poster", "action", "formaction"]);
const INLINE_HTML_IMAGE = /^data:image\/(?:png|jpeg|gif|webp|avif|svg\+xml);base64,/i;
const LOCAL_HTML_IMAGE = /\.(?:png|jpe?g|gif|webp|avif|svg)$/i;
// Same embedded image formats as <img>. SVG stays an image in the opaque
// document, never parsed as markup in the parent.
const INLINE_CSS_IMAGE = /^data:image\/(?:png|jpeg|gif|webp|avif|svg\+xml);base64,[a-z0-9+/]+={0,2}$/i;
const CSS_RESOURCE_RULES = new Set(["import", "namespace"]);
const CSS_RESOURCE_FUNCTIONS = new Set(["expression", "src", "url"]);
const CSS_STRING_IMAGE_FUNCTIONS = new Set(["image", "image-set", "-webkit-image-set"]);

/** css-tree can leave valid nested selectors unparsed. Inspect their tokens
 * for resource syntax before allowing the browser to interpret them. */
function blockedRawCss(source: string): boolean {
  let blocked = false;
  tokenize(source, (type, start, end) => {
    if (blocked) return;
    if (type === tokenTypes.Url || type === tokenTypes.BadUrl) {
      blocked = true;
    } else if (type === tokenTypes.AtKeyword) {
      blocked = CSS_RESOURCE_RULES.has(ident.decode(source.slice(start + 1, end)).toLowerCase());
    } else if (type === tokenTypes.Function) {
      const name = ident.decode(source.slice(start, end - 1)).toLowerCase();
      blocked = CSS_RESOURCE_FUNCTIONS.has(name) || CSS_STRING_IMAGE_FUNCTIONS.has(name);
    }
  });
  return blocked;
}

function blockedCssValue(value: CssNode | null, supports = false): boolean {
  return value !== null && !!find(value, node => {
    if (node.type === "Raw") return blockedRawCss(node.value);
    if (node.type === "Url") return !(supports && node.value === "") && !INLINE_CSS_IMAGE.test(node.value);
    if (node.type !== "Function") return false;
    const name = ident.decode(node.name).toLowerCase();
    return CSS_RESOURCE_FUNCTIONS.has(name) || (CSS_STRING_IMAGE_FUNCTIONS.has(name)
      && node.children.some(child => child.type === "String" && !INLINE_CSS_IMAGE.test(child.value)));
  });
}

/** Remove only blocked rules and declarations, preserving the author's CSS text. */
function prunePreviewCss(source: string, context: "stylesheet" | "declarationList"): string {
  try {
    const tree = parse(source, { context, positions: true, parseCustomProperty: true });
    const retained: string[] = [];
    let start = 0;
    walk(tree, function (node, _item, list) {
      // A feature probe such as @supports (mask-image:url('')) loads nothing.
      // Its nested declaration has already been checked in the at-rule prelude.
      if (node.type === "SupportsDeclaration") return this.skip;
      const blocked = (node.type === "Declaration" && blockedCssValue(node.value))
        || (node.type === "Atrule" && (CSS_RESOURCE_RULES.has(ident.decode(node.name).toLowerCase())
          || blockedCssValue(node.prelude, ident.decode(node.name).toLowerCase() === "supports")))
        || (node.type === "Raw" && (list === this.block?.children || list === this.stylesheet?.children
          || (tree.type === "DeclarationList" && list === tree.children)) && blockedRawCss(node.value));
      if (blocked && node.loc) {
        retained.push(source.slice(start, node.loc.start.offset));
        start = node.loc.end.offset;
        return this.skip;
      }
    });
    return retained.length ? retained.join("") + source.slice(start) : source;
  } catch {
    return "";
  }
}

function markdownNodeText(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(markdownNodeText).join("");
  if (isValidElement<{ children?: ReactNode }>(node)) {
    return markdownNodeText(node.props.children);
  }
  return "";
}

function markdownFenceClassName(children: ReactNode): string | undefined {
  const items = Array.isArray(children) ? children : [children];
  const code = items.find((child) => isValidElement<{ className?: string }>(child));
  return isValidElement<{ className?: string }>(code)
    ? code.props.className
    : undefined;
}

function MarkdownPreviewPre({ children }: ComponentPropsWithoutRef<"pre">) {
  const className = markdownFenceClassName(children);
  if (isMermaidFenceClass(className)
      || isMathFenceClass(className)) return <>{children}</>;
  return <pre>{children}</pre>;
}

function MarkdownPreviewCode({
  className, children,
}: ComponentPropsWithoutRef<"code">) {
  if (isMathFenceClass(className)) {
    return <code className={className}>{children}</code>;
  }
  if (isMermaidFenceClass(className)) {
    return <MermaidBlock source={markdownNodeText(children).replace(/\n$/, "")} />;
  }
  return <code className={className}>{children}</code>;
}

const SpreadsheetPreview = lazy(() => import("./SpreadsheetPreview"));
const PresentationPreview = lazy(() => import("./PresentationPreview"));
const WordArtifactPreview = lazy(() => import("./WordArtifactPreview"));
const StlArtifactPreview = lazy(() => import("./StlArtifactPreview"));

function prepareHtml(content: string, file: string) {
  // Template contents are inert, including image and stylesheet fetches.
  const template = document.createElement("template");
  template.innerHTML = content;
  const root = template.content;
  // The runner reparses this markup with scripting enabled. Drop the inert
  // fallback tree before discovering resources or serializing the template.
  root.querySelectorAll("noscript").forEach(element => element.remove());
  const images = new Set<string>();
  let blocked = !!root.querySelector('link[rel~="stylesheet"],script[src]');
  // Templates intentionally discard the document wrappers. Parse those
  // attributes in a tree with no browsing context or resource loading.
  let attributes: HtmlPreviewRootAttributes | undefined;
  if (/<(?:html|body)[\s/>]/i.test(content)) {
    // Only the wrapper attributes need a second parser. A full parse5 tree
    // for a page with multi-MiB data URLs can consume hundreds of MiB.
    const prologue = content.slice(0, 128 * 1024);
    const doc = parseHtml(prologue);
    const html = doc.childNodes.find(defaultTreeAdapter.isElementNode);
    const body = html?.childNodes.find((node): node is DefaultTreeAdapterTypes.Element =>
      "tagName" in node && node.tagName === "body");
    const collect = (attrs?: Iterable<{ name: string; value: string }>): Record<string, string> => {
      const result: Record<string, string> = {};
      for (const { name, value } of attrs ?? []) {
        if (name === "style") {
          const css = prunePreviewCss(value, "declarationList");
          blocked ||= css !== value;
          if (css) result.style = css;
        } else if (PREVIEW_ROOT_ATTRIBUTE.test(name)) {
          result[name] = value;
        } else if (name === "background" && value) blocked = true;
      }
      return result;
    };
    attributes = { html: collect(html?.attrs), body: collect(body?.attrs) };
    // A large inline stylesheet or script can push <body> past the prologue.
    // Recover its attributes in the same inert template document.
    if (prologue.length < content.length && !body?.attrs.length && /<body\s/i.test(content)) {
      const wrapper = root.ownerDocument.createElement("html");
      wrapper.innerHTML = content;
      attributes.body = collect(wrapper.querySelector(":scope > body")?.attributes);
    }
  }
  root.querySelectorAll("object,embed,form,base,link,meta[http-equiv],script[src]")
    .forEach(element => element.remove());
  const frameIssue = prepareInlineFrames(root);
  for (const element of root.querySelectorAll("*")) {
    element.removeAttribute("data-cc-preview-image");
    for (const attribute of Array.from(element.attributes)) {
      const name = attribute.name.toLowerCase();
      const value = attribute.value.trim();
      if (name === "srcset") {
        blocked ||= !element.hasAttribute("src");
        element.removeAttribute(attribute.name);
      } else if (URL_ATTRIBUTES.has(name)) {
        if (name === "href" && value.startsWith("#")) continue;
        if (name === "src" && element instanceof HTMLImageElement) {
          if (INLINE_HTML_IMAGE.test(value)) continue;
          const target = classifyPreviewTarget(file, value);
          if (!/^[/~\\]/.test(value) && target.kind === "local" && LOCAL_HTML_IMAGE.test(target.value)
              && (images.has(target.value) || images.size < MAX_HTML_PREVIEW_ASSETS)) {
            images.add(target.value);
            element.setAttribute("data-cc-preview-image", target.value);
          } else if (value) blocked = true;
        }
        element.removeAttribute(attribute.name);
      } else if (name === "style") {
        const css = prunePreviewCss(value, "declarationList");
        if (css !== value) {
          blocked = true;
          element.setAttribute(attribute.name, css);
        }
      }
    }
  }
  for (const style of root.querySelectorAll("style")) {
    const source = style.textContent || "";
    const css = prunePreviewCss(source, "stylesheet");
    if (css !== source) {
      blocked = true;
      style.textContent = css;
    }
  }
  return { template, images: [...images], blocked, frameIssue, attributes };
}

function HtmlArtifactPreview({ content, artifact, machineId, theme, requestAsset, onAuthorizePreview }: {
  content: string;
  artifact: Artifact;
  machineId?: string | null;
  theme?: HtmlPreviewTheme;
  requestAsset: (path: string) => boolean;
  onAuthorizePreview?: (authorization: PreviewAuthorizationState, decision: "allow" | "deny") => boolean;
}) {
  const prepared = useMemo(() => prepareHtml(content, artifact.file), [content, artifact.file]);
  const [rejected, setRejected] = useState<Set<string>>(() => new Set());
  const interactiveFrameRef = useRef<HTMLIFrameElement>(null);
  const viewer = useViewerPages();
  const matching = viewer?.scope.sid === artifact.sid && viewer?.scope.machineId === machineId
    ? viewer?.pages.filter(page => page.available && page.references.includes(artifact.file)) : undefined;
  const related = matching?.length === 1 ? matching[0] : undefined;

  useEffect(() => {
    const errors = prepared.images.filter(path => !artifact.assets?.[path]
      && !rejected.has(path) && !requestAsset(path));
    if (errors.length) setRejected(previous => new Set([...previous, ...errors]));
  }, [prepared, artifact.assets, rejected, requestAsset]);

  const ready = prepared.images.every(path => rejected.has(path) || (artifact.assets?.[path]
    && !artifact.assets[path]?.loading));
  const documentPreview = useMemo(() => {
    if (!ready) return null;
    const template = prepared.template.cloneNode(true) as HTMLTemplateElement;
    const missing = new Set<string>();
    let remaining = MAX_HTML_EMBEDDED_CHARS;
    for (const img of template.content.querySelectorAll<HTMLImageElement>("[data-cc-preview-image]")) {
      const path = img.dataset.ccPreviewImage!;
      const asset = artifact.assets?.[path];
      img.removeAttribute("data-cc-preview-image");
      if (asset?.data && asset.mediaType && asset.data.length <= remaining) {
        const url = `data:${asset.mediaType};base64,${asset.data}`;
        if (INLINE_HTML_IMAGE.test(url)) {
          img.src = url;
          remaining -= url.length;
          continue;
        }
      }
      missing.add(path);
    }
    return {
      document: buildInteractiveSandboxDocument(template.innerHTML, "", theme, prepared.attributes),
      missing: [...missing],
    };
  }, [ready, prepared, artifact.assets, theme]);
  const interactiveDocument = documentPreview?.document ?? null;
  const frameRevision = useRef({ doc: interactiveDocument, revision: 0 });
  if (frameRevision.current.doc !== interactiveDocument) {
    frameRevision.current = { doc: interactiveDocument, revision: frameRevision.current.revision + 1 };
  }
  const zoom = useViewerZoom(interactiveFrameRef,
    interactiveDocument ? String(frameRevision.current.revision) : undefined, artifact.file);
  const loadInteractiveDocument = useCallback(() => {
    if (!interactiveDocument) return;
    interactiveFrameRef.current?.contentWindow?.postMessage({
        type: "cc-remote-html-preview",
        document: interactiveDocument,
      }, "*");
  }, [interactiveDocument]);

  if (!documentPreview) return <div className="diff-empty"><span className="thinking"><span/><span/><span/></span> 正在准备 HTML…</div>;
  const { missing } = documentPreview;
  return <div className="artifact-html-stage">
    <PagePreviewZoom zoom={zoom} label="HTML 缩放" />
    {(prepared.frameIssue || prepared.blocked || missing.length > 0) && <div className="preview-truncated" role="status">
      部分资源未加载。{prepared.frameIssue}
      {related ? <button type="button" onClick={() => viewer?.open(related)}>打开远程预览</button>
        : !prepared.frameIssue && "依赖外部脚本或样式的页面可用远程预览打开。"}
    </div>}
    {missing.map(path => {
      const auth = artifact.assets?.[path]?.authorization;
      return auth ? <PreviewAuthorizationPrompt key={path} authorization={auth} compact onDecision={onAuthorizePreview} /> : null;
    })}
    <iframe key={frameRevision.current.revision} ref={interactiveFrameRef} className="artifact-html-preview"
          title="HTML 交互预览" sandbox="allow-scripts"
          referrerPolicy="no-referrer" src="/html-preview-runner.html"
          onLoad={loadInteractiveDocument} />
  </div>;
}

// The wrapper sends an excerpt and an owner-bound original for large HTML.
// Never execute the excerpt, including when a stream stops partway through.
function HtmlFile({ original, mode, artifactKey, ...preview }: Omit<ComponentProps<typeof HtmlArtifactPreview>, "content"> & {
  original?: string;
  mode: "preview" | "source";
  artifactKey: string;
}) {
  const { artifact } = preview;
  const visible = useContext(PanelVisible);
  // undefined while pending, null on failure. Keep the complete text across
  // preview/source toggles, scoped by the parent's request and media ID.
  const [streamed, setStreamed] = useState<string | null>();
  const { truncated, size, content, data } = artifact;
  useEffect(() => {
    if (!visible || !truncated || !original || !size || streamed !== undefined) return;
    const controller = new AbortController();
    const { signal } = controller;
    readPreviewSource(original, size, signal).then(bytes => {
      if (signal.aborted) return;
      if (bytes.includes(0)) throw new Error("Invalid HTML text");
      setStreamed(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
    }).catch(() => {
      if (!signal.aborted) setStreamed(null);
    });
    return () => controller.abort();
  }, [visible, truncated, original, size, streamed]);

  const htmlContent = useMemo(() => {
    if (truncated) return streamed ?? content ?? "";
    if (data && !content) {
      try {
        return new TextDecoder("utf-8", { fatal: true }).decode(
          Uint8Array.from(atob(data), value => value.charCodeAt(0)));
      } catch { return ""; }
    }
    return content || "";
  }, [truncated, streamed, content, data]);

  if (mode === "source") return <>
    {truncated && streamed == null && <div className="preview-truncated">
      {streamed === null ? "仅显示开头源码，可下载原文件查看全部内容。" : "正在读取完整 HTML，先显示开头源码。"}
    </div>}
    <SourceFile content={htmlContent} artifactKey={artifactKey} />
  </>;
  if (truncated && streamed === undefined) {
    return <div className="diff-empty" role="status">正在读取完整 HTML…</div>;
  }
  if (streamed === null) return <div className="preview-error artifact-file-error" role="alert">
    未能读取完整 HTML，请重试或下载原文件。
    <button type="button" className="markdown-save" onClick={() => setStreamed(undefined)}>重试</button>
  </div>;
  return <HtmlArtifactPreview {...preview} content={htmlContent} />;
}

function ImageArtifactPreview({ data, mediaType, title }: {
  data?: string;
  mediaType?: string;
  title: string;
}) {
  const [objectUrl, setObjectUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [failedUrl, setFailedUrl] = useState<string | null>(null);
  const svg = useSanitizedSvgUrl(data, mediaType);

  useEffect(() => {
    if (mediaType === "image/svg+xml") {
      setObjectUrl(null);
      setError(null);
      return;
    }
    if (!data || !mediaType) {
      setObjectUrl(null);
      setError("预览数据不完整");
      return;
    }
    try {
      const binary = window.atob(data);
      const bytes = new Uint8Array(binary.length);
      for (let index = 0; index < binary.length; index += 1) {
        bytes[index] = binary.charCodeAt(index);
      }
      const url = URL.createObjectURL(new Blob([bytes], { type: mediaType }));
      setObjectUrl(url);
      setError(null);
      return () => URL.revokeObjectURL(url);
    } catch {
      setObjectUrl(null);
      setError("预览数据损坏");
    }
  }, [data, mediaType]);

  const resolvedUrl = mediaType === "image/svg+xml" ? svg.url : objectUrl;
  const resolvedError = mediaType === "image/svg+xml" ? svg.error : error;
  // A cached decode can fail before passive effects run. Associate the error
  // with its URL so a source-change effect cannot clear that new failure.
  const decodeError = resolvedUrl && failedUrl === resolvedUrl
    ? "图片无法解码或格式不受支持" : null;
  if (resolvedError || decodeError) return <div className="preview-error"><Icon name="read" size={18} />{resolvedError || decodeError}</div>;
  if (!resolvedUrl) return <div className="diff-empty"><span className="thinking"><span/><span/><span/></span> 正在准备预览…</div>;
  return <ZoomableImage src={resolvedUrl} alt={title}
    onLoad={() => setFailedUrl(current => current === resolvedUrl ? null : current)}
    onError={() => setFailedUrl(resolvedUrl)} />;
}

function SourceFile({ content, targetLine, artifactKey }: {
  content: string;
  targetLine?: number;
  artifactKey: string;
}) {
  const lines = useMemo(() => content.split("\n"), [content]);
  const focusLine = targetLine && targetLine <= lines.length ? targetLine : undefined;
  const initialPage = Math.min(
    Math.max(0, Math.floor(((targetLine || 1) - 1) / SOURCE_PAGE_LINES)),
    Math.max(0, Math.ceil(lines.length / SOURCE_PAGE_LINES) - 1),
  );
  const [pageState, setPageState] = useState({ key: artifactKey, page: initialPage });
  const page = pageState.key === artifactKey ? pageState.page : initialPage;
  const pageCount = Math.max(1, Math.ceil(lines.length / SOURCE_PAGE_LINES));
  const start = page * SOURCE_PAGE_LINES;
  const visible = lines.slice(start, start + SOURCE_PAGE_LINES);
  const targetRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!focusLine || Math.floor((focusLine - 1) / SOURCE_PAGE_LINES) !== page) return;
    const frame = window.requestAnimationFrame(() => {
      targetRef.current?.scrollIntoView({ block: "center" });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [artifactKey, focusLine, page]);

  return <>
    {pageCount > 1 && <nav className="source-page-nav" aria-label="源文件分页">
      <button type="button" disabled={page === 0}
        onClick={() => setPageState({ key: artifactKey, page: page - 1 })}>上一页</button>
      <span>{start + 1}–{Math.min(lines.length, start + SOURCE_PAGE_LINES)} / {lines.length} 行</span>
      <button type="button" disabled={page + 1 >= pageCount}
        onClick={() => setPageState({ key: artifactKey, page: page + 1 })}>下一页</button>
    </nav>}
    <div className="source-file">
      {visible.map((text, index) => {
        const line = start + index + 1;
        const focused = line === focusLine;
        return <div key={line} ref={focused ? targetRef : undefined}
          className={"source-line" + (focused ? " focused" : "")}>
          <span className="source-line-no">{line}</span>
          <code>{text || " "}</code>
        </div>;
      })}
    </div>
  </>;
}

const MarkdownPreviewAssets = createContext<{
  markdownPath: string;
  assets?: Record<string, PreviewAssetState>;
  observeImage: (node: Element, path: string) => () => void;
  onOpenFile?: (path: string, line?: number) => void;
  onAuthorizePreview?: ComponentProps<typeof PreviewAuthorizationPrompt>["onDecision"];
} | null>(null);

function isInClosedDisclosure(node: Element): boolean {
  for (let closed = node.closest("details:not([open])"); closed;
    closed = closed.parentElement?.closest("details:not([open])") ?? null) {
    if (!closed.querySelector(":scope > summary")?.contains(node)) return true;
  }
  return false;
}

function useMarkdownPreviewImages(
  root: RefObject<HTMLDivElement | null>, artifact: Artifact, enabled: boolean,
  load?: (path: string, previewId: string) => boolean,
  evict?: (paths: string[], previewId: string) => void,
) {
  const targets = useRef(new Map<Element, string>());
  const intersecting = useRef(new Set<Element>());
  const observer = useRef<IntersectionObserver | null>(null);
  const sent = useRef<{ previewId: string; path: string } | null>(null);
  const observeImage = useCallback((node: Element, path: string) => {
    targets.current.set(node, path);
    observer.current?.observe(node);
    return () => {
      observer.current?.unobserve(node);
      targets.current.delete(node);
      intersecting.current.delete(node);
    };
  }, []);

  const pump = useEffectEvent(() => {
    const { assets, requestId } = artifact;
    if (artifact.kind !== "md" || !requestId) return;
    const visiblePaths = new Set<string>();
    for (const node of intersecting.current) {
      const path = targets.current.get(node);
      if (path && !isInClosedDisclosure(node)) visiblePaths.add(path);
    }
    const entries = Object.entries(assets ?? {});
    if (evict) {
      // Base64 is ASCII. Count the retained payload and keep visible images in place.
      let bytes = entries.reduce((sum, [, asset]) => sum + (asset.data?.length ?? 0), 0);
      const drop: string[] = [];
      for (const [path, asset] of entries) {
        if (bytes <= MAX_MARKDOWN_IMAGE_CACHE_BYTES) break;
        if (!asset.data || visiblePaths.has(path)) continue;
        bytes -= asset.data.length;
        drop.push(path);
      }
      if (drop.length) evict(drop, requestId);
    }

    if (!enabled || !load) return;
    // Wait for the pending entry to settle, including a Wrapper authorization prompt.
    const active = sent.current;
    if (active?.previewId === requestId && (!assets?.[active.path] || assets[active.path].loading)) return;
    sent.current = null;
    if (entries.some(([, asset]) => asset.loading || asset.authorization?.status === "granted")) return;
    for (const path of visiblePaths) {
      if (assets?.[path]) continue;
      if (load(path, requestId)) sent.current = { path, previewId: requestId };
      break;
    }
  });

  useEffect(() => {
    if (!enabled || !root.current || !load) return;
    const visibleNodes = intersecting.current;
    const view = new IntersectionObserver(changes => {
      if (observer.current !== view) return;
      for (const change of changes) {
        if (change.isIntersecting && targets.current.has(change.target)) visibleNodes.add(change.target);
        else visibleNodes.delete(change.target);
      }
      pump();
    }, { root: root.current });
    observer.current = view;
    for (const node of targets.current.keys()) view.observe(node);
    return () => {
      view.disconnect();
      observer.current = null;
      visibleNodes.clear();
    };
  }, [enabled, root, load, artifact.requestId]);

  useEffect(() => { pump(); }, [artifact.assets, artifact.requestId, enabled, load, evict]);
  return observeImage;
}

function PreviewImage({ src, alt, title, width: rawWidth, height: rawHeight }: ComponentPropsWithoutRef<"img">) {
  const { markdownPath, assets, observeImage, onAuthorizePreview } = useContext(MarkdownPreviewAssets)!;
  const source = typeof src === "string" ? src : "";
  const target = classifyPreviewTarget(markdownPath, source);
  const asset = target.kind === "local" ? assets?.[target.value] : undefined;
  const width = previewImageDimension(rawWidth);
  const height = previewImageDimension(rawHeight);
  const slot = useRef<HTMLSpanElement>(null);
  const [renderedHeight, setRenderedHeight] = useState(0);
  const svg = useSanitizedSvgUrl(asset?.data, asset?.mediaType);

  useEffect(() => {
    if (target.kind === "local" && slot.current) return observeImage(slot.current, target.value);
  }, [observeImage, target.kind, target.value]);

  if (target.kind === "external") {
    return <img src={target.value} alt={alt || ""} title={title}
      width={width} height={height}
      loading="lazy" referrerPolicy="no-referrer" />;
  }
  if (target.kind !== "local") {
    return <span className="preview-image-error" title={source}>图片路径不可用：{alt || source}</span>;
  }
  let image: ReactNode;
  if (asset?.authorization) {
    image = <PreviewAuthorizationPrompt authorization={asset.authorization} compact onDecision={onAuthorizePreview} />;
  } else if (asset?.error || svg.error) {
    image = <span className="preview-image-error" title={asset?.error}>{svg.error || `图片不可用：${alt || source}`}</span>;
  } else if (asset?.data && asset.mediaType && (asset.mediaType !== "image/svg+xml" || svg.url)) {
    image = <img src={asset.mediaType === "image/svg+xml"
      ? svg.url!
      : `data:${asset.mediaType};base64,${asset.data}`}
      alt={alt || ""} title={title} width={width} height={height} loading="lazy"
      onLoad={() => setRenderedHeight(slot.current?.offsetHeight ?? 0)} />;
  } else {
    image = <span className="preview-image-loading">
      {(asset?.loading || asset?.data) && <span className="thinking"><span/><span/><span/></span>}
      {alt || (asset?.loading ? "正在加载图片" : "图片")}
    </span>;
  }
  // Retain the occupied height after an offscreen image leaves the byte cache.
  return <span ref={slot} className="markdown-local-image"
    style={renderedHeight && !asset?.data && !asset?.error ? { minHeight: renderedHeight } : undefined}>
    {image}
  </span>;
}

function MarkdownPreviewLink({ href, children, title, id }: ComponentPropsWithoutRef<"a">) {
  const { markdownPath, onOpenFile } = useContext(MarkdownPreviewAssets)!;
  const target = classifyPreviewTarget(markdownPath, href || "");
  if (target.kind === "external") {
    return <WebLink href={target.value} title={title} id={id}>{children}</WebLink>;
  }
  if (target.kind === "anchor") return <a href={target.value} title={title} id={id}>{children}</a>;
  if (target.kind === "local" && onOpenFile) {
    const source = parseLocalFileTarget(href || "");
    return <LocalFileLink id={id} location={source?.line ? `${target.value}:${source.line}` : target.value}
      onOpen={() => onOpenFile(target.value, source?.line)}>{children}</LocalFileLink>;
  }
  return <span id={id} className="preview-link-disabled" title="该相对链接不会离开当前工作目录">{children}</span>;
}

const markdownComponents: Components = {
  ...markdownTableComponents,
  pre: MarkdownPreviewPre,
  code: MarkdownPreviewCode,
  img: PreviewImage,
  a: MarkdownPreviewLink,
};

export function ArtifactPanel(props: ComponentProps<typeof ArtifactContent>) {
  const live = useContext(RetainedPanelData);
  const artifact = live && props.artifact.sid
    ? [live.artifact, ...Object.values(live.retainedArtifacts ?? {})].find(value =>
      value != null && value.sid === props.artifact.sid && value.requestId === props.artifact.requestId)
    : props.artifact;
  return artifact ? <ArtifactContent {...props} artifact={artifact} /> : null;
}

function ArtifactContent({ artifact, active, hasBtw, dshSidechat, onTab, onClose,
  onRefresh, onOpenFile, onLoadPreviewAsset, onEvictPreviewAssets, onAuthorizePreview,
  onSaveMarkdown, onDirtyChange, theme, displayName, machineId, onBack, backLabel, previewDevice }: {
  machineId?: string | null;
  displayName?: string;
  onBack?: () => void;
  backLabel?: string;
  previewDevice?: PreviewDeviceSelection;
  artifact: Artifact;
  active: RightPanelView;
  hasBtw: boolean;
  dshSidechat?: boolean;
  onTab: (v: RightPanelView) => void;
  onClose: () => void;
  onRefresh?: (path: string, line?: number) => void;
  onOpenFile?: (path: string, line?: number) => void;
  onLoadPreviewAsset?: (path: string, previewId: string) => boolean;
  onEvictPreviewAssets?: (paths: string[], previewId: string) => void;
  onAuthorizePreview?: (
    authorization: PreviewAuthorizationState,
    decision: "allow" | "deny",
  ) => boolean;
  onSaveMarkdown?: (path: string, content: string, expectedSize: number,
    expectedMtimeNs: string, expectedRevision: string) => string | null;
  onDirtyChange?: (dirty: boolean) => void;
  theme?: HtmlPreviewTheme;
}) {
  const editorRef = useRef<HTMLTextAreaElement>(null);
  const visible = useContext(PanelVisible);
  const bodyRef = useRef<HTMLDivElement>(null);
  const readingMemory = useContext(ArtifactReadingMemory);
  const artifactKey = `${artifact.sid || ""}:${artifact.file}:${artifact.requestId || ""}`;
  const remembered = readingMemory?.get(artifactKey);
  const restoringSource = useRef(remembered?.mode === "source");
  const [pageState, setPageState] = useState({ key: artifactKey, page: remembered?.page ?? 0 });
  const [modeState, setModeState] = useState<{ key: string; mode: "preview" | "source" }>({
    key: artifactKey, mode: remembered?.mode ?? "preview",
  });
  const [editorState, setEditorState] = useState({
    key: artifactKey,
    draft: artifact.content || "",
    baseline: artifact.content || "",
  });
  const requestedAssets = useRef<{
    key: string;
    paths: Set<string>;
    queued: string[];
    active?: string;
  }>({
    key: artifactKey, paths: new Set(), queued: [],
  });
  if (requestedAssets.current.key !== artifactKey) {
    requestedAssets.current = {
      key: artifactKey, paths: new Set(), queued: [],
    };
  }

  const requestedPage = pageState.key === artifactKey ? pageState.page : 0;
  const mode = modeState.key === artifactKey ? modeState.mode : "preview";
  const observeImage = useMarkdownPreviewImages(bodyRef, artifact,
    visible && artifact.kind === "md" && mode === "preview", onLoadPreviewAsset, onEvictPreviewAssets);
  const editor = editorState.key === artifactKey ? editorState : {
    key: artifactKey,
    draft: artifact.content || "",
    baseline: artifact.content || "",
  };
  const math = useMarkdownMathPlugins(
    editor.draft,
    artifact.kind === "md" && mode === "preview",
  );
  const markdownRehypePlugins = useMemo(() => [
    rehypePreviewHtml, ...(math.plugins?.rehypePlugins ?? []),
  ], [math.plugins?.rehypePlugins]);
  const markdown = useMemo(() => <ReactMarkdown
    remarkPlugins={math.plugins?.remarkPlugins ?? STREAMING_REMARK_PLUGINS}
    rehypePlugins={markdownRehypePlugins} components={markdownComponents}>
    {math.normalizedSource}
  </ReactMarkdown>, [markdownRehypePlugins, math.normalizedSource, math.plugins?.remarkPlugins]);
  const dirty = artifact.kind === "md" && editor.draft !== editor.baseline;
  const sections = artifact.kind === "gitdiff"
    ? (artifact.sections || EMPTY_GIT_DIFF_SECTIONS) : EMPTY_GIT_DIFF_SECTIONS;
  const page = useMemo(() => pageGitDiff(sections, requestedPage), [sections, requestedPage]);
  const showPage = (nextPage: number) => {
    rememberArtifactReading(readingMemory, artifactKey, { page: nextPage, top: 0 });
    setPageState({ key: artifactKey, page: nextPage });
  };
  const showMode = (nextMode: "preview" | "source") => {
    rememberArtifactReading(readingMemory, artifactKey, { mode: nextMode });
    setModeState({ key: artifactKey, mode: nextMode });
  };
  const loading = !!artifact.loading;
  const empty = artifact.kind === "gitdiff" && !loading && sections.length === 0;

  useLayoutEffect(() => {
    if (loading) return;
    const saved = readingMemory?.get(artifactKey);
    if (!saved) return;
    if (bodyRef.current) {
      bodyRef.current.scrollTop = saved.top;
      bodyRef.current.scrollLeft = saved.left;
    }
    if (editorRef.current) editorRef.current.scrollTop = saved.sourceTop;
  }, [artifactKey, loading, mode, readingMemory]);

  useLayoutEffect(() => {
    const body = bodyRef.current;
    const source = editorRef.current;
    // Scroll events can still be queued when a keyboard switch unmounts us.
    // Capture synchronously before React removes the old reading surface.
    return () => {
      if (!body) return;
      rememberArtifactReading(readingMemory, artifactKey, {
        top: body.scrollTop, left: body.scrollLeft,
        ...(source ? { sourceTop: source.scrollTop } : {}),
      });
    };
  }, [artifactKey, mode, readingMemory]);

  useEffect(() => {
    const incoming = artifact.content || "";
    setEditorState((current) => {
      if (current.key !== artifactKey) {
        return { key: artifactKey, draft: incoming, baseline: incoming };
      }
      if (artifact.saveStatus === "saved" || current.draft === current.baseline) {
        if (current.draft === incoming && current.baseline === incoming) return current;
        return { key: artifactKey, draft: incoming, baseline: incoming };
      }
      return current;
    });
  }, [artifact.content, artifact.saveStatus, artifactKey]);

  useEffect(() => {
    if (!visible) return;
    onDirtyChange?.(dirty);
    return () => onDirtyChange?.(false);
  }, [dirty, onDirtyChange, visible]);

  useEffect(() => {
    if (!dirty || !visible) return;
    const warn = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      event.returnValue = "";
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty, visible]);

  useEffect(() => {
    if (artifact.kind !== "md" || mode !== "source" || loading) return;
    if (!visible) { restoringSource.current = true; return; }
    if (restoringSource.current) { restoringSource.current = false; return; }
    const frame = window.requestAnimationFrame(() => editorRef.current?.focus());
    return () => window.cancelAnimationFrame(frame);
  }, [artifact.kind, loading, mode, visible]);

  const canSave = artifact.kind === "md" && !loading && !artifact.error
    && artifact.writable !== false
    && !artifact.truncated && typeof artifact.size === "number"
    && typeof artifact.mtimeNs === "string" && !!artifact.revision
    && !!onSaveMarkdown;
  const saveDraft = useCallback(() => {
    if (!canSave || !dirty || artifact.saving || !artifact.revision) return;
    onSaveMarkdown?.(
      artifact.file,
      editor.draft,
      artifact.size!,
      artifact.mtimeNs!,
      artifact.revision,
    );
  }, [artifact.file, artifact.mtimeNs, artifact.revision, artifact.size,
    artifact.saving, canSave, dirty, editor.draft, onSaveMarkdown]);

  const confirmDiscard = useCallback(() => (
    !dirty || window.confirm("Markdown 有未保存的修改，确定放弃吗？")
  ), [dirty]);

  const leavePanel = useCallback(() => {
    if (!confirmDiscard()) return;
    onDirtyChange?.(false);
    onClose();
  }, [confirmDiscard, onClose, onDirtyChange]);

  const switchPanelTab = useCallback((next: RightPanelView) => {
    if (next !== active && !confirmDiscard()) return;
    if (next !== active) onDirtyChange?.(false);
    onTab(next);
  }, [active, confirmDiscard, onDirtyChange, onTab]);

  const handlePanelKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (artifact.kind !== "md" || !(event.metaKey || event.ctrlKey)
        || event.key.toLowerCase() !== "s") return;
    event.preventDefault();
    saveDraft();
  };

  const sendNextAsset = useCallback(() => {
    const current = requestedAssets.current;
    if (!visible || current.key !== artifactKey || current.active
        || !artifact.requestId || !onLoadPreviewAsset) return;
    while (current.queued.length) {
      const path = current.queued.shift()!;
      if (onLoadPreviewAsset(path, artifact.requestId)) {
        current.active = path;
        return;
      }
      current.paths.delete(path);
    }
  }, [artifact.requestId, artifactKey, onLoadPreviewAsset, visible]);

  useEffect(() => {
    const current = requestedAssets.current;
    if (current.key !== artifactKey) return;
    if (current.active && artifact.assets?.[current.active]) {
      current.active = undefined;
    }
    sendNextAsset();
  }, [artifact.assets, artifactKey, sendNextAsset]);

  const requestAsset = useCallback((path: string): boolean => {
    const current = requestedAssets.current;
    if (current.key !== artifactKey || !artifact.requestId
        || !onLoadPreviewAsset) return false;
    if (current.paths.has(path)) return true;
    if (current.paths.size >= MAX_HTML_PREVIEW_ASSETS) return false;
    current.paths.add(path);
    current.queued.push(path);
    sendNextAsset();
    return current.paths.has(path);
  }, [artifact.requestId, artifactKey, onLoadPreviewAsset, sendNextAsset]);

  const isFile = artifact.kind !== "diff" && artifact.kind !== "gitdiff";
  const title = displayName || artifact.file.split("/").pop() || (isFile ? "文件预览" : "改动");
  const mermaidFile = artifact.kind === "file" && /\.(?:mmd|mermaid)$/i.test(artifact.file);
  const previewMachineId = artifact.fileSource?.device?.id ?? machineId;
  const original = artifactMediaUrl(previewMachineId, artifact.mediaId);
  const htmlOverLimit = (artifact.size ?? 0) > MAX_PREVIEW_SOURCE_BYTES;
  const canPreviewHtml = !htmlOverLimit && (!artifact.truncated || !!(original && artifact.size));
  const renderedArtifact = ["image", "pdf", "audio", "video", "presentation", "document", "stl"].includes(artifact.kind)
    || (artifact.kind === "html" && mode === "preview" && canPreviewHtml);
  const downloadUnavailable = artifact.truncated || !!artifact.convertedFrom;
  const tabs = hasBtw ? <PanelTabs active={active}
    artifactKind={artifact.kind} hasArtifact hasBtw={hasBtw} dsh={dshSidechat} onTab={switchPanelTab} /> : null;
  const controlsUnavailable = loading || !!artifact.error || !!artifact.authorization;
  // The optimistic file request only distinguishes Markdown from generic files.
  // Reserve HTML controls before the device confirms the preview format.
  const htmlFile = artifact.kind === "html" || (controlsUnavailable
    && artifact.kind === "file" && /\.html?$/i.test(artifact.file));
  const modes = (artifact.kind === "md" || (htmlFile && canPreviewHtml) || mermaidFile)
    ? <div className="preview-modes" role="group"
        aria-label={`${mermaidFile ? "Mermaid" : htmlFile ? "HTML" : "Markdown"} 显示模式`}>
        <button className={mode === "preview" ? "on" : ""} aria-pressed={mode === "preview"}
          disabled={controlsUnavailable} onClick={() => showMode("preview")}>预览</button>
        <button className={mode === "source" ? "on" : ""} aria-pressed={mode === "source"}
          disabled={controlsUnavailable} onClick={() => showMode("source")}>源码</button>
      </div> : null;
  const actions = <>
    {artifact.kind === "md" && <button
      type="button" className="markdown-save"
      disabled={!dirty || artifact.saving || !canSave} onClick={saveDraft}
      title={artifact.writable === false ? "此文件仅获准查看"
        : artifact.truncated ? "截断的文件不可编辑" : "保存 Markdown（Ctrl/⌘+S）"}>
      <Icon name={artifact.saving ? "refresh" : "check"} size={15} />
      {artifact.saving ? "保存中" : "保存"}
    </button>}
    {artifact.kind === "md" && artifact.saveStatus === "saved" && !dirty
      && <span className="markdown-save-state ok">已保存</span>}
    {isFile && artifact.kind !== "audio" && artifact.kind !== "video"
      && <ArtifactDownload id={artifactKey} file={displayName || artifact.file}
        href={original && `${original}?download=1`}
        data={downloadUnavailable ? undefined : artifact.data}
        content={downloadUnavailable || artifact.kind === "spreadsheet" ? undefined : artifact.content}
        unavailable={loading ? "正在读取文件…" : artifact.authorization ? "授权后可下载"
          : artifact.error ? "文件读取失败"
          : !original && downloadUnavailable ? "原文件暂时无法下载，请刷新后重试" : undefined} />}
    {artifact.kind === "pdf" && artifact.convertedFrom && !loading && !artifact.error
      && <ArtifactDownload id={artifactKey} file={displayName || artifact.file} data={artifact.data}
        converted={artifact.convertedFrom} />}
    <PanelExpandButton label="文件预览" />
  </>;

  return (
    <PanelFrame className="artifact-panel" label={artifact.kind === "gitdiff" ? "改动" : "文件预览"}
      onKeyDown={handlePanelKeyDown}>
      <PanelResizer ariaLabel="调整文件面板宽度" />
      {artifact.kind === "gitdiff" ? <div className="artifact-head">
        {tabs || <span className="artifact-title">{title}</span>}
        <span className="artifact-path" title={artifact.file}>{artifact.file || "所有改动"}</span>
        <PanelExpandButton label="改动" />
        <button className="iconbtn" onClick={leavePanel} aria-label="收起"><Icon name="chevrons-right" /></button>
      </div> : <ArtifactHeader key={artifactKey} title={title} path={artifact.file}
        onBack={onBack} backLabel={backLabel} onClose={leavePanel}
        onReload={onRefresh ? () => onRefresh(artifact.file, artifact.line) : undefined}
        reloadDisabled={loading || artifact.saving} convertedFrom={artifact.kind === "pdf" ? artifact.convertedFrom : undefined}
        tabs={tabs} modes={modes} actions={actions} previewDevice={isFile ? previewDevice : undefined} />}
      <div ref={bodyRef} onScrollCapture={event => {
        if (!visible) return;
        const target = event.target;
        if (!(target instanceof HTMLElement)) return;
        if (target === bodyRef.current) rememberArtifactReading(readingMemory, artifactKey,
          { top: target.scrollTop, left: target.scrollLeft });
        else if (target === editorRef.current) rememberArtifactReading(readingMemory, artifactKey,
          { sourceTop: target.scrollTop });
      }} className={`artifact-body${renderedArtifact ? " rendered-artifact-body" : ""}${
        artifact.kind === "md" && mode === "source"
          ? " source-artifact-body" : ""
      }`}>
        {artifact.authorization ? (
          <PreviewAuthorizationPrompt
            authorization={artifact.authorization}
            onDecision={onAuthorizePreview} />
        ) : loading ? (
          <div className="diff-empty"><span className="thinking"><span/><span/><span/></span> {isFile ? "正在读取文件…" : "正在读取 diff…"}</div>
        ) : artifact.error ? (
          <div className={artifact.fileSource ? "preview-error artifact-file-error" : "preview-error"}>
            <Icon name="read" size={18} />{artifact.error}
          </div>
        ) : artifact.kind === "gitdiff" ? (
          empty ? (
            <div className="diff-empty">没有未提交的改动。</div>
          ) : (
            <>
              {page.totalLines > GIT_DIFF_PAGE_LINES && (
                <nav className="diff-page-nav" aria-label="Diff 分页">
                  <button type="button" disabled={page.page === 0}
                    onClick={() => showPage(page.page - 1)}>上一页</button>
                  <span>{page.startLine + 1}–{page.endLine} / {page.totalLines} 行</span>
                  <button type="button" disabled={page.page + 1 >= page.pageCount}
                    onClick={() => showPage(page.page + 1)}>下一页</button>
                </nav>
              )}
              <div className="diff-table">
                {page.sections.map((s, si) => (
                  <div className="diff-file" key={si}>
                    <div className="diff-file-h" title={s.file}>
                      <Icon name="edit" size={13} />
                      <span className="diff-file-nm">{s.file}</span>
                    </div>
                    {s.hunks.map((h, hi) => (
                      <div className="diff-hunk" key={hi}>
                        <div className="diff-hunk-h">{h.header}</div>
                        {h.lines.map((l, li) => (
                          <div className={"drow " + l.type} key={li}>
                            <span className="dno">{l.oldNo ?? ""}</span>
                            <span className="dno">{l.newNo ?? ""}</span>
                            <span className="dline">{l.text || " "}</span>
                          </div>
                        ))}
                      </div>
                    ))}
                  </div>
                ))}
              </div>
            </>
          )
        ) : artifact.kind === "diff" ? (
          <pre className="diff-pre">
            {artifact.diff?.map((l, i) => (
              <span key={i} className={"diff-" + l.type}>{(l.type === "add" ? "+" : l.type === "del" ? "−" : " ") + " " + l.text + "\n"}</span>
            ))}
          </pre>
        ) : artifact.kind === "html" ? (
          canPreviewHtml ? <HtmlFile key={`${artifactKey}:${original ?? ""}:${artifact.size}`}
            artifactKey={artifactKey} mode={mode} original={original} artifact={artifact} machineId={machineId}
            theme={theme} requestAsset={requestAsset} onAuthorizePreview={onAuthorizePreview} />
          : <>
            <div className="preview-truncated" role="status">
              {htmlOverLimit
                ? <>HTML 超过 {MAX_PREVIEW_SOURCE_BYTES / (1024 * 1024)} MiB，{original ? "请下载原文件查看。" : "请在源设备上打开。"}</>
                : "无法获取完整的原文件，仅显示开头源码。请重新读取文件。"}
            </div>
            {!htmlOverLimit && <SourceFile content={artifact.content || ""} artifactKey={artifactKey} />}
          </>
        ) : artifact.kind === "spreadsheet" ? (
          <Suspense fallback={<div className="diff-empty">读取表格…</div>}><SpreadsheetPreview key={artifactKey} content={artifact.content || ""} /></Suspense>
        ) : artifact.kind === "presentation" ? (
          <Suspense fallback={<div className="diff-empty">正在准备幻灯片预览…</div>}>
            <PresentationPreview key={artifactKey} data={artifact.data} title={title} />
          </Suspense>
        ) : artifact.kind === "image" ? (
          <ImageArtifactPreview data={artifact.data} mediaType={artifact.mediaType}
            title={title} />
        ) : artifact.kind === "document" ? (
          <Suspense fallback={<div className="diff-empty">正在准备文档预览…</div>}>
            <WordArtifactPreview key={artifactKey} data={artifact.data} title={title} />
          </Suspense>
        ) : artifact.kind === "stl" ? (
          <Suspense fallback={<div className="diff-empty">正在准备三维预览…</div>}>
            <StlArtifactPreview key={artifactKey} src={original} size={artifact.size} title={title} />
          </Suspense>
        ) : artifact.kind === "pdf" ? (
          <PdfArtifactPreview data={artifact.data} title={title} />
        ) : artifact.kind === "audio" ? (
          <AudioArtifactPreview key={artifactKey} data={artifact.data}
            mediaType={artifact.mediaType} title={title} size={artifact.size}
            streamUrl={artifact.data ? undefined : original} />
        ) : artifact.kind === "video" ? (
          <VideoArtifactPreview machineId={previewMachineId} mediaId={artifact.mediaId}
            title={title} size={artifact.size} />
        ) : artifact.kind === "file" ? (
          <>
            {artifact.truncated && <div className="preview-truncated">文件共 {artifact.size?.toLocaleString()} 字节，仅预览前 512 KiB。</div>}
            {mermaidFile && mode === "preview" && !artifact.truncated
              ? <MermaidBlock source={artifact.content || ""} />
              : <SourceFile content={artifact.content || ""} targetLine={artifact.line}
                  artifactKey={artifactKey} />}
          </>
        ) : artifact.kind === "md" ? (
          <>
            {artifact.truncated && <div className="preview-truncated">文件共 {artifact.size?.toLocaleString()} 字节，仅预览前 512 KiB。</div>}
            {artifact.saveError && <div className={"markdown-save-error " + (artifact.saveStatus || "error")}>
              {artifact.saveError}
            </div>}
            {mode === "source"
              ? <textarea ref={editorRef} className="markdown-editor"
                  aria-label="Markdown 源码编辑器" value={editor.draft}
                  readOnly={!canSave}
                  spellCheck={false}
                  onChange={(event) => setEditorState({
                    key: artifactKey,
                    draft: event.currentTarget.value,
                    baseline: editor.baseline,
                  })} />
              : <div className="prose markdown-preview">
                  <MarkdownPreviewAssets.Provider value={{
                    markdownPath: artifact.file, assets: artifact.assets, observeImage, onOpenFile,
                    onAuthorizePreview: visible ? onAuthorizePreview : undefined,
                  }}>
                    {markdown}
                  </MarkdownPreviewAssets.Provider>
                </div>}
          </>
        ) : null}
      </div>
    </PanelFrame>
  );
}
