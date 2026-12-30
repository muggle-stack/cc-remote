import { useLayoutEffect, useRef, useState, type RefObject } from "react";
import { useVoiceInput, type VoiceInputGesture } from "./use-voice-input";

// The recognizer sends cumulative snapshots, including corrections. A manual
// edit takes ownership of everything shown so far, even a deletion to "".
// A final snapshot can also change punctuation around the edited portion.
function afterEdit(frozen: string, next: string): string | null {
  if (next.startsWith(frozen)) return next.slice(frozen.length);
  // A shorter provisional result must not move the boundary backwards and
  // reintroduce words the user deleted when the recognizer expands it again.
  if (frozen.startsWith(next)) return "";
  const words = frozen.replace(/[\p{P}\s]/gu, "").toLowerCase();
  let matched = 0, index = 0;
  for (const ch of next) {
    index += ch.length;
    if (/[\p{P}\s]/u.test(ch)) continue;
    const lower = ch.toLowerCase();
    if (!words.startsWith(lower, matched)) return null;
    matched += lower.length;
    if (matched === words.length) return next.slice(index);
  }
  // All non-punctuation characters matched a prefix of the edited segment.
  return "";
}

export function useEditableVoiceDraft(
  enabled: boolean, scope: string, textarea: RefObject<HTMLTextAreaElement | null>,
  input: string, setInput: (value: string) => void, onError: (message: string) => void,
) {
  const recording = useRef<{
    scope: string; base: string; written: string; heard: string; frozen: string;
  } | null>(null);
  const selection = useRef<[number, number, "forward" | "backward" | "none"] | null>(null);
  const [composing, setComposing] = useState(false);
  const [final, setFinal] = useState("");
  const [alternative, setAlternative] = useState("");
  const voice = useVoiceInput(enabled, scope, setFinal, onError);
  const transcript = voice.stage === "idle" ? final : voice.transcript.trim();
  const start = (gesture: VoiceInputGesture) => {
    if (!enabled || voice.stage !== "idle" || final || !voice.start(gesture)) return;
    setAlternative("");
    recording.current = { scope, base: input, written: input, heard: "", frozen: "" };
  };

  useLayoutEffect(() => {
    const segment = recording.current;
    if (!enabled || segment?.scope !== scope) {
      recording.current = null;
      selection.current = null;
      if (final) setFinal("");
      return;
    }
    const el = textarea.current;
    if (selection.current && el && el === document.activeElement && !composing) {
      el.setSelectionRange(...selection.current);
    }
    selection.current = null;
    if (voice.stage === "idle" && !final && segment.heard) {
      recording.current = null;
      return;
    }
    // Never replace the IME's preedit text, even if the final packet arrives
    // during composition. Apply the newest snapshot after compositionend.
    if (composing || !transcript) return;
    if (input !== segment.written) {
      segment.base = segment.written = input;
      segment.frozen = segment.heard;
    }
    if (segment.heard !== transcript) {
      const tail = afterEdit(segment.frozen, transcript);
      if (tail === null) {
        // The provider rewrote the already edited words. Keep the visible
        // draft verbatim and resume appending from this new snapshot.
        segment.base = input;
        segment.frozen = transcript;
        setAlternative(transcript);
      } else {
        const value = segment.base + tail;
        if (value !== input) {
          if (el && el === document.activeElement && el.selectionStart < input.length) {
            selection.current = [el.selectionStart, el.selectionEnd, el.selectionDirection];
          }
          segment.written = value;
          setInput(value);
        }
      }
      // A second edit during a retraction must still protect the longer prefix.
      segment.heard = tail === "" ? segment.frozen : transcript;
    }
    if (final) setFinal("");
  }, [composing, enabled, final, input, scope, setInput, textarea, transcript, voice.stage]);

  useLayoutEffect(() => {
    setAlternative("");
    setComposing(false);
  }, [scope]);

  return { ...voice, start, setComposing, active: voice.stage !== "idle" || !!final,
    alternative, dismissAlternative: () => setAlternative("") };
}
