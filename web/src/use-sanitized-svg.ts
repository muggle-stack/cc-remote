import { useEffect, useState } from "react";
import { sanitizeSvgMarkup } from "./safe-svg.ts";

function decodeBase64Utf8(data: string): string {
  const binary = window.atob(data);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return new TextDecoder("utf-8", { fatal: true }).decode(bytes);
}

export function useSanitizedSvgUrl(
  data?: string,
  mediaType?: string,
): { url: string | null; error: string | null; loading: boolean } {
  const [state, setState] = useState<{
    source: string;
    url: string | null;
    error: string | null;
  } | null>(null);
  const source = mediaType === "image/svg+xml" ? data : undefined;

  useEffect(() => {
    setState(null);
    if (!source) return;
    let cancelled = false;
    let objectUrl: string | null = null;
    const prepare = async () => {
      try {
        const { default: DOMPurify } = await import("dompurify");
        if (cancelled) return;
        const safe = sanitizeSvgMarkup(decodeBase64Utf8(source), DOMPurify);
        objectUrl = URL.createObjectURL(
          new Blob([safe], { type: "image/svg+xml" }),
        );
        setState({ source, url: objectUrl, error: null });
      } catch {
        if (!cancelled) {
          setState({ source, url: null, error: "SVG 安全处理失败" });
        }
      }
    };
    void prepare();
    return () => {
      cancelled = true;
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [source]);

  if (!state || state.source !== source) {
    return { url: null, error: null, loading: !!source };
  }
  return { url: state.url, error: state.error, loading: false };
}
