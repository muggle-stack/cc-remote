/** Runs inside the preview realm. Keep this function self-contained: the HTML
 * runner embeds its source without granting access to the parent document. */
export function installPreviewEscape() {
  if (window === parent) return;
  window.addEventListener("keydown", (event) => {
    if ((event.metaKey || event.ctrlKey) && event.shiftKey && !event.altKey
        && event.key.toLowerCase() === "e" && !event.repeat && !event.isComposing && event.keyCode !== 229) {
      setTimeout(() => {
        if (!event.defaultPrevented) parent.postMessage({ type: "cc-remote-preview-chat" }, "*");
      }, 0);
    }
    if (event.key === "Escape" && !event.isComposing && event.keyCode !== 229) {
      // Give the preview's own handlers (including later window listeners)
      // their normal chance to consume Escape before asking its host to dock.
      setTimeout(() => {
        if (!event.defaultPrevented) parent.postMessage({ type: "cc-remote-preview-escape" }, "*");
      }, 0);
    }
  });
}

/** Only the outer HTML and Bridge runners relay shortcuts. Like the key
 * listener above, this must also work when serialized into the sandbox. */
export function installPreviewShortcutRelay() {
  window.addEventListener("message", (event) => {
    const type = event.data?.type;
    if (type !== "cc-remote-preview-escape" && type !== "cc-remote-preview-chat") return;
    const frame = document.activeElement;
    if (!(frame instanceof HTMLIFrameElement) || !frame.hasAttribute("srcdoc")
        || frame.getAttribute("sandbox") !== "allow-scripts" || event.origin !== "null"
        || !event.source || event.source !== frame.contentWindow) return;
    // Never forward a child payload or transferred ports to the host.
    parent.postMessage({ type }, "*");
  });
}
