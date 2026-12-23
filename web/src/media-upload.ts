import type { ChatMediaType, QueryFile } from "./protocol";

const CHUNK_BYTES = 1024 * 1024;
const VIDEO_BYTES = 512 * CHUNK_BYTES;
const AUDIO_BYTES = 50 * CHUNK_BYTES;
const VIDEO_NAME = /\.(webm|mp4|mov)$/i;
const AUDIO_NAME = /\.(wav|mp3|m4a|ogg)$/i;
const RESUME_STORAGE = "cc-remote.chat-media-resumes.v1";
const RESUME_LIFETIME = 24 * 60 * 60 * 1000;
const MAX_RESUMES = 32;
const UPLOAD_ID = /^[0-9a-f]{32}$/;
export const CANCEL_CHAT_MEDIA_UPLOAD = Symbol("cancel-chat-media-upload");

export interface MediaUploadTarget { machineId: string; sid: string | null }
export interface MediaUploadProgress { filename: string; offset: number; size: number }
export interface MediaUploadOptions {
  target: MediaUploadTarget;
  signal: AbortSignal;
  onProgress: (progress: MediaUploadProgress) => void;
}

type UploadStatus = { upload_id: string; offset: number; media_type?: ChatMediaType; prefix_digest?: string };
type ResumeRecord = { id: string; expires: number };
let resumeCache: Map<string, ResumeRecord> | undefined;

class UploadError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export function mediaUploadTarget(draftKey: string): MediaUploadTarget | undefined {
  try {
    const [machineId, space, engine, sid] = JSON.parse(draftKey);
    if (typeof machineId === "string" && machineId && space === "code" && engine === "codex"
        && typeof sid === "string" && sid && !sid.startsWith("btw:")) {
      return { machineId, sid: sid === "new" ? null : sid };
    }
  } catch { /* Embedded composers may have a non-session draft key. */ }
  return undefined;
}

export function isChatMedia(file: File): boolean {
  return VIDEO_NAME.test(file.name) || AUDIO_NAME.test(file.name);
}

function uploadUrl(target: MediaUploadTarget, id?: string): string {
  return `/api/chat-uploads/${encodeURIComponent(target.machineId)}${id ? `/${id}` : ""}`;
}

export async function removeMediaUpload(target: MediaUploadTarget, id: string): Promise<void> {
  if (!UPLOAD_ID.test(id)) return;
  try { await fetch(uploadUrl(target, id), { method: "DELETE", credentials: "same-origin" }); }
  catch { /* Incomplete uploads expire on the target device. */ }
}

function resumes(): Map<string, ResumeRecord> {
  if (resumeCache) return resumeCache;
  resumeCache = new Map();
  try {
    const records: unknown = JSON.parse(sessionStorage.getItem(RESUME_STORAGE) ?? "[]");
    if (Array.isArray(records)) for (const entry of records.slice(-MAX_RESUMES)) {
      if (Array.isArray(entry) && typeof entry[0] === "string" && /^[0-9a-f]{64}$/.test(entry[0])
          && typeof entry[1]?.id === "string" && UPLOAD_ID.test(entry[1].id)
          && typeof entry[1]?.expires === "number" && entry[1].expires > Date.now()) {
        resumeCache.set(entry[0], entry[1] as ResumeRecord);
      }
    }
  } catch { /* Browsers can disable session storage. In-page retries still work. */ }
  return resumeCache;
}

function saveResume(key: string | undefined, id: string, forget = false) {
  if (!key) return;
  const records = resumes();
  if (forget && records.get(key)?.id !== id) return;
  records.delete(key);
  if (!forget) records.set(key, { id, expires: Date.now() + RESUME_LIFETIME });
  for (const [recordKey, record] of records) {
    if (record.expires <= Date.now() || records.size > MAX_RESUMES) records.delete(recordKey);
  }
  // A tab stores only opaque IDs and hashes. File data and draft text stay out.
  try { sessionStorage.setItem(RESUME_STORAGE, JSON.stringify([...records])); }
  catch { /* Keep the in-page record if storage is disabled. */ }
}

export function clearChatMediaResumes() {
  resumeCache?.clear();
  try { sessionStorage.removeItem(RESUME_STORAGE); }
  catch { /* Storage may be disabled. */ }
}

function hex(bytes: Uint8Array): string {
  return Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
}

async function prefixDigest(file: File, offset: number, signal: AbortSignal): Promise<string> {
  const hashes = new Uint8Array(Math.ceil(offset / CHUNK_BYTES) * 32);
  for (let start = 0, index = 0; start < offset; start += CHUNK_BYTES, index += 32) {
    signal.throwIfAborted();
    const block = await file.slice(start, Math.min(start + CHUNK_BYTES, offset)).arrayBuffer();
    hashes.set(new Uint8Array(await crypto.subtle.digest("SHA-256", block)), index);
  }
  signal.throwIfAborted();
  return hex(new Uint8Array(await crypto.subtle.digest("SHA-256", hashes)));
}

function retryableUploadError(error: unknown): boolean {
  return error instanceof UploadError ? [429, 502, 503, 504].includes(error.status)
    : error instanceof TypeError || error instanceof SyntaxError;
}

function retryDelay(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    const abort = () => {
      window.clearTimeout(timer);
      reject(signal.reason);
    };
    const timer = window.setTimeout(() => {
      signal.removeEventListener("abort", abort);
      resolve();
    }, ms);
    signal.addEventListener("abort", abort, { once: true });
    if (signal.aborted) {
      signal.removeEventListener("abort", abort);
      abort();
    }
  });
}

async function uploadRequest(url: string, init: RequestInit, signal: AbortSignal): Promise<UploadStatus> {
  for (let attempt = 0; ; attempt++) {
    signal.throwIfAborted();
    try {
      const response = await fetch(url, { ...init, signal, credentials: "same-origin", cache: "no-store" });
      if (!response.ok) {
        const message = response.status === 507 ? "会话设备的附件存储空间不足"
          : response.status === 400 ? "文件格式或上传分块不符合要求"
          : response.status === 401 || response.status === 403 ? "设备会话认证已失效，请重新连接"
          : response.status === 501 ? "请先更新会话设备的 Wrapper，再上传大音视频"
          : "会话设备暂时无法上传，请检查连接";
        throw new UploadError(response.status, message);
      }
      return await response.json() as UploadStatus;
    } catch (error) {
      if (signal.aborted || attempt >= 12 || !retryableUploadError(error)) throw error;
      await retryDelay(Math.min(5000, 500 * (attempt + 1)), signal);
    }
  }
}

function validateStatus(state: UploadStatus, id: string, size: number) {
  if (state.upload_id !== id || !Number.isInteger(state.offset) || state.offset < 0 || state.offset > size) {
    throw new Error("会话设备返回了无效的上传进度");
  }
}

async function resumeUpload(file: File, url: string, id: string, signal: AbortSignal) {
  const state = await uploadRequest(url, { method: "GET" }, signal);
  validateStatus(state, id, file.size);
  return state.prefix_digest === await prefixDigest(file, state.offset, signal) ? state : undefined;
}

export async function uploadChatMedia(file: File, options: MediaUploadOptions): Promise<QueryFile | undefined> {
  const { target, signal, onProgress } = options;
  const videoContainer = VIDEO_NAME.test(file.name);
  const max = videoContainer ? VIDEO_BYTES : AUDIO_BYTES;
  if (!file.size || file.size > max) throw new Error(`${file.name} 的大小需在 1 B 至 ${max / CHUNK_BYTES} MiB 之间`);
  onProgress({ filename: file.name, offset: 0, size: file.size });
  const identity = new TextEncoder().encode(JSON.stringify([target.machineId, target.sid, file.name, file.size]));
  const key = crypto.subtle ? hex(new Uint8Array(await crypto.subtle.digest("SHA-256", identity))) : undefined;
  const saved = key ? resumes().get(key) : undefined;
  let id = saved && saved.expires > Date.now() ? saved.id : undefined;
  let activeId: string | undefined;
  try {
    signal.throwIfAborted();
    let state: UploadStatus | undefined;
    if (id) {
      try { state = await resumeUpload(file, uploadUrl(target, id), id, signal); }
      catch (error) {
        if (!(error instanceof UploadError && error.status === 404)) throw error;
      }
      if (state) activeId = id;
    }
    if (!id || !state) {
      id = hex(crypto.getRandomValues(new Uint8Array(16)));
      activeId = id;
      saveResume(key, id);
      try {
        state = await uploadRequest(uploadUrl(target), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ upload_id: id, filename: file.name, size: file.size, sid: target.sid }),
        }, signal);
      } catch (error) {
        if (error instanceof UploadError && [404, 405, 501].includes(error.status)) {
          saveResume(key, id, true);
          return undefined;
        }
        throw error;
      }
      validateStatus(state, id, file.size);
      if (state.offset !== 0) throw new Error("会话设备返回了无效的上传起点");
    }
    const url = uploadUrl(target, id);
    onProgress({ filename: file.name, offset: state.offset, size: file.size });
    while (state.offset < file.size) {
      const offset = state.offset;
      const end = Math.min(offset + CHUNK_BYTES, file.size);
      const body = await file.slice(offset, end).arrayBuffer();
      state = await uploadRequest(`${url}?offset=${offset}`, {
        method: "PUT", body,
        headers: { "Content-Type": "application/octet-stream" },
      }, signal);
      validateStatus(state, id, file.size);
      if (state.offset > end && crypto.subtle) {
        const resumed = await resumeUpload(file, url, id, signal);
        if (resumed && resumed.offset >= end) {
          state = resumed;
          onProgress({ filename: file.name, offset: state.offset, size: file.size });
          continue;
        }
      }
      if (state.offset !== end) throw new Error("会话设备返回了无效的上传进度");
      onProgress({ filename: file.name, offset: state.offset, size: file.size });
    }
    if (!state.media_type || state.upload_id !== id || state.offset !== file.size) throw new Error("会话设备未确认文件完整性");
    saveResume(key, id, true);
    return { filename: file.name, upload_id: id, media_type: state.media_type, size: file.size };
  } catch (error) {
    if (activeId && signal.aborted && signal.reason === CANCEL_CHAT_MEDIA_UPLOAD) {
      saveResume(key, activeId, true);
      void removeMediaUpload(target, activeId);
    } else if (!signal.aborted && key && retryableUploadError(error)) {
      throw new Error("上传已暂停。连接恢复后，重新选择同一文件可继续上传。");
    }
    throw error;
  }
}
