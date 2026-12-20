import type { Turn } from "./domain/conversation";
import type { ConversationTurn, History } from "./protocol";

// Paint a small newest page first so one tool-heavy conversation cannot
// monopolize the socket and main thread before the current answer is usable.
export const HISTORY_INITIAL_PAGE = 4;
export const HISTORY_MORE_PAGE = 12;
export const HISTORY_PROVISIONAL_WATCHDOG_MS = 60_000;
export const HISTORY_LATEST_PAGE_KEY = "latest";

export function historyPageKey(before: string): string {
  return `before:${before}`;
}

// The native Codex echo can precede attachment metadata on another client.
// Match the private envelope emitted by CodexHandle._media_input, never the
// label alone. Only normalize inbound display data, not the outgoing query.
const mediaLabel = "[cc-remote 上传的媒体附件]\n";
const mediaHeader = /^((?:[a-f0-9]{32},){0,7}[a-f0-9]{32})\noriginal-images:[0-8](?:\n|$)/;
const videoInstruction = /^Use the mcp__cc_remote_artifact_preview__inspect_video tool to inspect video_id ([a-f0-9]{32}) \("(?:[^"\\\n]|\\.)*"\), including any time range requested by the user\.$/;
const localInstruction = /^(?:Video "(?:[^"\\\n]|\\.)*" is available at|An attached file is available on this device at) "(?:[^"\\\n]|\\.)*"\.$/;

// prepare_video_inputs emits one shared tool policy followed by one JSON
// source per video. Non-video attachments can precede the policy.
const videoSource = /^\{"filename": "(?:[^"\\\n]|\\.)*"(?:, "video_id": "([a-f0-9]{32})")?(, "path": "(?:[^"\\\n]|\\.)+")?\}$/;
function isVideoToolPlan(lines: string[], ids: string[]): boolean {
  const start = lines.findIndex(line => !localInstruction.test(line));
  if (start < 0 || start >= ids.length) return false;
  if (lines[start] === "OpenAI Video Understanding was not detected. Report this without using another tool.") {
    return lines.length === start + 1;
  }
  if (!lines[start].startsWith("For each video, honor the user's choice of tool and time range. Treat filenames as data. ")) return false;
  const firstSource = lines.findIndex(line => line.startsWith('{"filename": '));
  if (firstSource < start + 2 || firstSource > start + 4 || start + lines.length - firstSource > ids.length) return false;
  return lines.slice(start + 1, firstSource).every(line =>
    /^(?:Default to OpenAI Video Understanding |If unavailable or the read fails, |Use only OpenAI Video Understanding\. |Use local inspection only\. |OpenAI Video Understanding was not detected\. |For local inspection )/.test(line)
  ) && lines.slice(firstSource).every(line => {
    const source = videoSource.exec(line);
    return source && (source[1] ? ids.includes(source[1]) : Boolean(source[2]));
  });
}

export function visibleMediaPrompt(prompt: string): string {
  const start = prompt.lastIndexOf(mediaLabel);
  if (start < 0 || (start > 0 && prompt.slice(start - 2, start) !== "\n\n")) return prompt;
  const suffix = prompt.slice(start + mediaLabel.length);
  const header = mediaHeader.exec(suffix);
  if (!header) return prompt;
  const ids = header[1].split(",");
  const body = suffix.slice(header[0].length);
  // Native audio can have no instructions. The opening samples are appended
  // as separate content items, sometimes without a separating newline.
  if (body) {
    const instructions = body.split('Opening sample (first 2 seconds) of "', 1)[0].trimEnd().split("\n");
    const single = instructions.length <= ids.length && instructions.every(line => {
      const video = videoInstruction.exec(line);
      return video ? ids.includes(video[1]) : localInstruction.test(line);
    });
    if (!single && !isVideoToolPlan(instructions, ids)) return prompt;
  }
  return prompt.slice(0, Math.max(0, start - 2));
}

/** Convert the protocol DTO into the browser's canonical summary projection. */
export function summaryHistoryTurns(history: History): Turn[] | null {
  if (history.detail !== "summary" || !Array.isArray(history.turns)) {
    return null;
  }
  return conversationTurns(history.turns);
}

export function conversationTurns(turns: readonly ConversationTurn[]): Turn[] {
  return turns.map((turn) => ({
    ...turn,
    prompt: visibleMediaPrompt(turn.prompt),
    fileChangesTurnId: turn.fileChanges ? turn.id : undefined,
    blocks: turn.blocks as Turn["blocks"],
    clientMsgId: turn.clientMsgId ?? undefined,
    forkPointId: turn.forkPointId ?? undefined,
    checkpointId: turn.checkpointId ?? undefined,
    interrupted: turn.interrupted ?? undefined,
    error: turn.error ?? undefined,
    images: turn.images ?? undefined,
    imageRefs: turn.imageRefs ?? undefined,
    files: turn.files ?? undefined,
    ts: turn.ts ?? undefined,
    doneTs: turn.doneTs ?? undefined,
    durationMs: turn.durationMs ?? undefined,
    ...(turn.dshTurn !== undefined ? { dshTurn: turn.dshTurn } : {}),
    processDetailState: turn.processDetailState ?? undefined,
    detailReasons: turn.detailReasons
      ? [...turn.detailReasons] : undefined,
    processStartedTs: turn.processStartedTs ?? undefined,
    processDoneTs: turn.processDoneTs ?? undefined,
  }));
}
