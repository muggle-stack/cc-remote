// HTML and STL can use the authenticated original without putting a large
// base64 payload on the chat socket. Downloads have their own, higher limit.
export const MAX_PREVIEW_SOURCE_BYTES = 32 * 1024 * 1024;

export async function readPreviewSource(src: string, size: number, signal: AbortSignal) {
  if (!Number.isSafeInteger(size) || size <= 0 || size > MAX_PREVIEW_SOURCE_BYTES) {
    throw new Error("Invalid preview size");
  }
  const response = await fetch(src, { signal, redirect: "error", mode: "same-origin" });
  if (response.status !== 200 || !response.body) {
    await response.body?.cancel().catch(() => {});
    throw new Error("Preview read failed");
  }
  const bytes = new Uint8Array(size);
  const reader = response.body.getReader();
  let offset = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      if (offset + value.length > size) throw new Error("Preview size changed");
      bytes.set(value, offset);
      offset += value.length;
    }
    if (offset !== size) throw new Error("Incomplete preview");
    return bytes;
  } catch (error) {
    await reader.cancel().catch(() => {});
    throw error;
  } finally {
    reader.releaseLock();
  }
}
