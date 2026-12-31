import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { Recording } from "./voice-stream";
import captureWorklet from "./voice-capture.worklet.js?url&no-inline";

const HOLD_MS = 220;
export type VoiceInputStage = "idle" | "starting" | "recording" | "finishing";
export type VoiceInputGesture = "hold" | "held" | "toggle";

declare global {
  interface Window {
    ccRemoteHarmonyRecordingHaptic?: () => void;
  }
}

export function voiceInputAvailable() {
  return window.isSecureContext && typeof AudioContext !== "undefined"
    && typeof AudioWorkletNode !== "undefined" && !!navigator.mediaDevices?.getUserMedia;
}

function candidateError(error: unknown) {
  if (error instanceof DOMException && error.name === "NotAllowedError") return "请允许麦克风访问后再试。";
  if (error instanceof DOMException && error.name === "NotFoundError") return "找不到可用的麦克风。";
  return "实时转写暂不可用。";
}

function playRecordingHaptic() {
  try {
    if (window.ccRemoteHarmonyRecordingHaptic) window.ccRemoteHarmonyRecordingHaptic();
    else navigator.vibrate?.(25);
  } catch { /* Feedback is optional on browsers and devices without vibration. */ }
}

export function useVoiceInput(
  enabled: boolean, scope: string, onDraft: (text: string) => void, onError: (message: string) => void,
) {
  const recordingRef = useRef<Recording | null>(null);
  const [stage, setStage] = useState<VoiceInputStage>("idle");
  const [transcript, setTranscript] = useState("");

  const cancel = useCallback(() => {
    const recording = recordingRef.current;
    if (!recording) return;
    recordingRef.current = null;
    window.clearTimeout(recording.timer);
    recording.stream?.getTracks().forEach((track) => track.stop());
    if (recording.node) {
      recording.node.port.onmessage = null;
      recording.node.port.close();
      recording.node.disconnect();
    }
    if (recording.socket) {
      recording.socket.onopen = null;
      recording.socket.onmessage = null;
      recording.socket.onerror = null;
      recording.socket.onclose = null;
      recording.socket.close();
    }
    void recording.context?.close().catch(() => {});
    setStage("idle");
    setTranscript("");
  }, []);

  useLayoutEffect(() => {
    if (!enabled || recordingRef.current?.scope !== scope) cancel();
  }, [cancel, enabled, scope]);
  useEffect(() => {
    const visibility = () => { if (document.hidden) cancel(); };
    document.addEventListener("visibilitychange", visibility);
    return () => {
      document.removeEventListener("visibilitychange", visibility);
      cancel();
    };
  }, [cancel]);

  const finish = (recording: Recording, text: string, error?: string) => {
    if (recordingRef.current !== recording) return;
    cancel();
    if (text.trim()) onDraft(text.trim());
    if (error) onError(error);
  };

  const start = (gesture: VoiceInputGesture) => {
    if (!enabled || recordingRef.current) return false;
    // Direct presses can unlock Web Audio synchronously. An append starts
    // from a timer, so wait for active mic capture before creating its context.
    let context: AudioContext | undefined;
    if (gesture !== "held") {
      try {
        context = new AudioContext();
        void context.resume().catch(() => {});
      } catch (error) {
        onError(candidateError(error));
        return false;
      }
    }
    const recording: Recording = {
      scope, context, timer: 0, ready: false, pending: [], bytes: 0, sent: 0,
      released: false, committed: false, transcript: "",
    };
    recordingRef.current = recording;
    const unavailable = () => finish(recording, recording.transcript, "实时转写暂不可用。");

    const connect = async () => {
      setStage("starting");
      try {
        const stream = await navigator.mediaDevices.getUserMedia({
          audio: { channelCount: 1, echoCancellation: true }, video: false,
        });
        if (recordingRef.current !== recording) {
          stream.getTracks().forEach((track) => track.stop());
          return;
        }
        recording.stream = stream;
        recording.timer = window.setTimeout(unavailable, 15000);
        const audio = recording.context ??= new AudioContext();
        const [{ streamVoice }] = await Promise.all([
          import("./voice-stream"), audio.audioWorklet.addModule(captureWorklet), audio.resume(),
        ]);
        if (recordingRef.current !== recording) return;
        streamVoice(recording, stream, {
          current: () => recordingRef.current === recording,
          started() {
            setStage("recording");
            if (gesture !== "toggle") playRecordingHaptic();
          },
          setTranscript, finish: text => finish(recording, text), unavailable,
        });
      } catch (error) {
        finish(recording, recording.transcript, candidateError(error));
      }
    };
    if (gesture === "hold") recording.timer = window.setTimeout(() => void connect(), HOLD_MS);
    else void connect();
    return true;
  };

  const release = () => {
    const recording = recordingRef.current;
    if (!recording) return;
    if (!recording.node || !recording.stream) { cancel(); return; }
    if (recording.released) return;
    recording.released = true;
    setStage("finishing");
    recording.stream.getTracks().forEach((track) => track.stop());
    window.clearTimeout(recording.timer);
    recording.timer = window.setTimeout(() => finish(
      recording, recording.transcript, "未收到实时转写的最终结果。",
    ), 16000);
    recording.node.port.postMessage("flush");
  };

  return { stage, transcript, start, release, cancel };
}
