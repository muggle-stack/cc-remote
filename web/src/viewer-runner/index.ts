import { PROTOCOL_VERSION } from "../protocol";
import { PREVIEW_ROOT_ATTRIBUTE } from "../html-preview";
import { Compiler } from "./compiler";
import { Resources, VIRTUAL_ORIGIN } from "./resources";
import { installPreviewEscape, installPreviewShortcutRelay } from "../preview-keyboard";
import { installImages } from "./images";
import { installMedia } from "./media";
import { installViewerZoom } from "../viewer-zoom";

function clickedHref(event: MouseEvent) {
  if (!(event.target instanceof Element)) return;
  return event.target.closest("a[href]")?.getAttribute("href")?.trim();
}

function fragmentTarget(name: string) {
  return document.getElementById(name)
    ?? Array.from(document.getElementsByName(name)).find(node => node instanceof HTMLAnchorElement);
}

// Native fragment links resolve against the virtual resource base. Even changing
// location.hash can reload the sandbox in WebKit, so scroll the existing DOM.
function followFragment(event: MouseEvent) {
  if (event.defaultPrevented) return;
  const href = clickedHref(event);
  if (!href?.startsWith("#")) return;
  event.preventDefault();
  let name = href.slice(1);
  let target = name ? fragmentTarget(name) : undefined;
  if (!target && name.includes("%")) {
    try { name = decodeURIComponent(name); } catch { return; }
    target = fragmentTarget(name);
  }
  if (target) target.scrollIntoView();
  else if (!name || name.toLowerCase() === "top") window.scrollTo(0, 0);
}

// Listen before mounting inline children. Deferred frames initially load
// about:blank while the parent scripts run, which must not signal readiness.
function trackInlineFrames(frames: HTMLIFrameElement[]) {
  const pending = new Set(frames);
  const controller = new AbortController();
  let finish: (() => void) | undefined;
  for (const frame of frames) {
    const loaded = () => {
      if (!frame.hasAttribute("srcdoc") || !pending.delete(frame)) return;
      if (!pending.size) finish?.();
    };
    frame.addEventListener("load", loaded, { signal: controller.signal });
    frame.addEventListener("error", loaded, { signal: controller.signal });
  }
  return async () => {
    // DOMContentLoaded handlers can remove or replace a frame. Lazy frames
    // do not block window.load, and a cancelled navigation may never finish.
    for (const frame of pending) {
      if (!frame.isConnected || !frame.hasAttribute("srcdoc") || frame.loading === "lazy") pending.delete(frame);
    }
    if (pending.size) {
      await new Promise<void>(resolve => {
        const timeout = window.setTimeout(resolve, 5000);
        finish = () => {
          window.clearTimeout(timeout);
          // A promise continuation can run between listeners of the same
          // load event. Let the page finish its own iframe handlers first.
          window.setTimeout(resolve, 0);
        };
      });
    }
    controller.abort();
  };
}

const id = /^\/__cc_viewer\/bridge\/([a-f0-9]{32})$/.exec(location.pathname)?.[1];
let opaque = false;
try { opaque = parent !== window && !parent.document; } catch { opaque = true; }
// Never execute source when opened directly or when the HTTP sandbox is absent.
if (id && parent !== window && opaque) {
  installPreviewEscape();
  installPreviewShortcutRelay();
  let initialized = false;
  const ready = () => parent.postMessage({ type: "cc-viewer-bridge-ready", v: PROTOCOL_VERSION, id }, "*");
  const interval = window.setInterval(ready, 500);
  ready();
  const initialize = (event: MessageEvent) => {
    const value = event.data;
    if (initialized || event.source !== parent || value?.type !== "cc-viewer-bridge-init"
        || value.v !== PROTOCOL_VERSION || value.id !== id || event.ports.length !== 1
        || typeof value.nonce !== "string" || !/^[a-f0-9]{32}$/.test(value.nonce)
        || typeof value.entry !== "string" || !value.entry.startsWith("/") || value.entry.startsWith("//")
        || !Array.isArray(value.script_origins)) return;
    initialized = true;
    window.clearInterval(interval);
    window.removeEventListener("message", initialize);
    const base = new URL(value.entry, VIRTUAL_ORIGIN).href;
    const resources = new Resources(event.ports[0], value.nonce, base);
    const report = (message: string) => resources.send({ type: "error", message: message.slice(0, 400) });
    window.addEventListener("error", (error) => report(error.message || "预览脚本加载失败。"));
    window.addEventListener("unhandledrejection", (error) => report(error.reason instanceof Error ? error.reason.message : "预览脚本运行失败。"));
    document.addEventListener("securitypolicyviolation", (event) => {
      report(`页面使用了尚未支持的资源加载方式（${event.effectiveDirective}），请使用已验证的静态页面或 Isolated 模式。`);
    });
    window.addEventListener("pagehide", () => resources.dispose(), { once: true });
    // Request(relativeURL), used by Three.js FileLoader, resolves against this
    // logical base. Native network access remains blocked by response CSP.
    const logicalBase = document.createElement("base"); logicalBase.href = base;
    document.head.prepend(logicalBase);
    window.fetch = resources.fetch;
    void new Compiler(resources, new Set<string>(value.script_origins), base).document().then(async ({ doc, scripts, imports, media }) => {
      installImages(resources, report);
      // The compiler has already rewritten inline styles in the inert document.
      for (const { name, value } of Array.from(doc.documentElement.attributes)) {
        if (name === "style" || PREVIEW_ROOT_ATTRIBUTE.test(name)) {
          document.documentElement.setAttribute(name, value);
        }
      }
      // Keep the base in place: removing/reinserting it momentarily restores
      // the real document URL and triggers base-uri violations in Chromium.
      for (const child of Array.from(document.head.childNodes)) if (child !== logicalBase) child.remove();
      // A preceding module or external script can yield before the parent
      // installs its message listener. Keep the frame available to scripts,
      // but delay its first srcdoc navigation until they have all run.
      const frames = Array.from(doc.querySelectorAll<HTMLIFrameElement>("iframe[srcdoc]"));
      const waitForFrames = frames.length ? trackInlineFrames(frames) : undefined;
      const deferredFrames = new Map<HTMLIFrameElement, string>();
      if (scripts.some(item => item.type !== "inline")) {
        for (const frame of frames) {
          deferredFrames.set(frame, frame.srcdoc);
          frame.removeAttribute("srcdoc");
        }
      }
      document.head.append(...Array.from(doc.head.childNodes));
      document.body.replaceWith(doc.body);
      // WebKit may keep the empty resource selection made in DOMParser's inert
      // document, especially for nested <source>. Start selection only after
      // the rewritten sources are attached to the real sandbox document.
      document.querySelectorAll<HTMLMediaElement>("audio, video").forEach((media) => media.load());
      resources.onClose(installMedia(resources, media, message => resources.send({ type: "media-error", message: message.slice(0, 400) })));
      const map = document.createElement("script"); map.type = "importmap"; map.textContent = JSON.stringify({ imports });
      document.head.append(map);
      // Navigation/form submission is outside the static-preview contract.
      document.addEventListener("submit", (event) => { event.preventDefault(); report("远程预览不支持表单提交。"); }, true);
      document.addEventListener("click", (event) => {
        const href = clickedHref(event);
        if (href !== undefined && !href.startsWith("#")) {
          event.preventDefault(); report("远程预览暂不支持页面跳转，请从预览列表打开页面。");
        }
      }, true);
      // Handle fragments on bubble so page controls can cancel their own links.
      window.addEventListener("click", followFragment);
      for (const item of scripts) {
        const script = document.createElement("script");
        // A srcdoc child can post its initial state on the next task. Preserve
        // synchronous inline scripts so the page can register its listeners first.
        if (item.type === "inline") {
          script.textContent = item.source;
          document.body.append(script);
          continue;
        }
        await new Promise<void>((resolve, reject) => {
          if (item.type === "module") {
            script.type = "module";
            script.src = resources.blob(`import ${JSON.stringify(item.source)};`, "text/javascript");
          } else script.src = item.source;
          script.onload = () => resolve();
          script.onerror = () => reject(new Error("预览脚本加载失败，请检查已登记的 CDN 来源。"));
          document.body.append(script);
        });
      }
      for (const [frame, source] of deferredFrames) {
        if (frame.isConnected && !frame.hasAttribute("srcdoc") && !frame.hasAttribute("src")) frame.srcdoc = source;
      }
      document.dispatchEvent(new Event("DOMContentLoaded", { bubbles: true }));
      if (waitForFrames) await waitForFrames();
      window.dispatchEvent(new Event("load"));
      installViewerZoom();
      resources.send({ type: "loaded" });
    }).catch((error: unknown) => report(error instanceof Error ? error.message : "预览加载失败。"));
  };
  window.addEventListener("message", initialize);
}
