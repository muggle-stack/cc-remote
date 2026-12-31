const MAX_BUFFERED_AUDIO = 240000;
const TRANSCRIPT_EVENT = "conversation.item.input_audio_transcription";
const UPDATE_SESSION = JSON.stringify({
  type: "session.update",
  session: {
    type: "transcription",
    audio: { input: {
      format: { type: "audio/pcm", rate: 24000 },
      transcription: { model: "gpt-live-transcribe" },
      turn_detection: null,
    } },
  },
});

export type Recording = {
  scope: string;
  context?: AudioContext;
  timer: number;
  stream?: MediaStream;
  node?: AudioWorkletNode;
  socket?: WebSocket;
  ready: boolean;
  pending: ArrayBuffer[];
  bytes: number;
  sent: number;
  released: boolean;
  committed: boolean;
  transcript: string;
};

// Loaded alongside the worklet, after mic permission. The hook keeps the
// stream and socket handles so cancelling or switching drafts stops both.
export function streamVoice(recording: Recording, stream: MediaStream, {
  current, started, setTranscript, finish, unavailable,
}: {
  current: () => boolean;
  started: () => void;
  setTranscript: (text: string) => void;
  finish: (text: string) => void;
  unavailable: () => void;
}) {
  const { context } = recording;
  if (!context) return unavailable();
  const url = new URL("/v1/realtime?intent=transcription", location.href);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(url);
  recording.socket = socket;

  const sendAudio = (audio: ArrayBuffer) => {
    const encoded = btoa(String.fromCharCode(...new Uint8Array(audio)));
    socket.send(JSON.stringify({ type: "input_audio_buffer.append", audio: encoded }));
    recording.sent += audio.byteLength;
  };
  const commit = () => {
    if (!recording.sent) {
      finish("");
      return;
    }
    socket.send(JSON.stringify({ type: "input_audio_buffer.commit" }));
  };
  socket.onopen = () => socket.send(UPDATE_SESSION);
  socket.onmessage = (event) => {
    let message;
    try { message = JSON.parse(event.data); } catch { unavailable(); return; }
    if (message?.type === "session.updated" && !recording.ready) {
      recording.ready = true;
      if (!recording.released) window.clearTimeout(recording.timer);
      for (const audio of recording.pending) sendAudio(audio);
      recording.pending = [];
      recording.bytes = 0;
      if (recording.committed) commit();
    } else if (message?.type === `${TRANSCRIPT_EVENT}.delta`) {
      if (typeof message.transcript === "string") {
        recording.transcript = message.transcript;
      } else if (typeof message.delta === "string") {
        recording.transcript += message.delta;
      }
      setTranscript(recording.transcript);
    } else if (message?.type === `${TRANSCRIPT_EVENT}.completed`) {
      finish(typeof message.transcript === "string" ? message.transcript : "");
    } else if (message?.type === "error") {
      unavailable();
    }
  };
  socket.onerror = unavailable;
  socket.onclose = unavailable;

  const node = new AudioWorkletNode(context, "cc-remote-voice-capture", {
    channelCount: 1, channelCountMode: "explicit",
  });
  recording.node = node;
  let captured = false;
  node.port.onmessage = (event) => {
    if (!current()) return;
    if (event.data.type === "audio") {
      const audio: ArrayBuffer = event.data.audio;
      if (!captured && !recording.released) {
        captured = true;
        started();
      }
      if (recording.ready && socket.readyState === WebSocket.OPEN) {
        if (socket.bufferedAmount > MAX_BUFFERED_AUDIO) { unavailable(); return; }
        sendAudio(audio);
      } else {
        recording.pending.push(audio);
        recording.bytes += audio.byteLength;
        if (recording.bytes > MAX_BUFFERED_AUDIO) unavailable();
      }
    } else if (event.data.type === "flushed") {
      recording.committed = true;
      if (recording.ready && socket.readyState === WebSocket.OPEN) commit();
    }
  };
  context.createMediaStreamSource(stream).connect(node);
  // The worklet's output is silence. A connected output keeps the graph
  // scheduled on browsers that suspend unconnected capture nodes.
  node.connect(context.destination);
}
