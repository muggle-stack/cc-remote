import type { ServerEvent } from "./protocol.ts";

// Hello and switch_session run concurrently. A live frame can reach the new
// socket before the Wrapper gets to this session's ring. Don't let it advance
// the durable cursor across a gap. A gap *outside* Hello is normal (some
// frames have a different audience), so never wait for contiguous seqs there.
interface Catchup {
  through?: number;
  early: ServerEvent[];
  chars: number;
}

export class ReplayCatchup {
  private readonly waiting = new Map<string, Catchup>();
  private chars = 0;
  private count = 0;
  private progressAt = 0;

  reset(cursors: Record<string, number> = {}): void {
    this.waiting.clear();
    this.chars = this.count = 0;
    this.progressAt = Date.now();
    for (const sid of Object.keys(cursors)) {
      // Private chats have their own SyncBtw snapshot, not a Hello replay.
      if (!sid.startsWith("btw-")) this.waiting.set(sid, { early: [], chars: 0 });
    }
  }

  forget(sid: string): void {
    const pending = this.waiting.get(sid);
    if (!pending) return;
    this.chars -= pending.chars;
    this.count -= pending.early.length;
    this.waiting.delete(sid);
  }

  rekey(from: string, to: string): void {
    const old = this.waiting.get(from);
    if (!old || from === to) return;
    this.waiting.delete(from);
    for (const frame of old.early) frame.sid = to;
    const target = this.waiting.get(to);
    if (target) {
      target.through ??= old.through;
      target.early.push(...old.early);
      target.chars += old.chars;
    } else this.waiting.set(to, old);
  }

  get overLimit(): boolean {
    // One bound across all sessions. Reconnect from the last applied cursor
    // instead of dropping just one frame on an overloaded socket.
    return this.count > 256 || this.chars > 4 * 1024 * 1024;
  }

  // Nonresident sessions get no Hello response. Retire their unused guards
  // once recovery is quiet. If we actually withheld data, retry from the
  // committed cursor instead of guessing that a late replay will never come.
  stalledBefore(cutoff: number): boolean {
    if (!this.waiting.size || this.progressAt >= cutoff) return false;
    if (this.count || [...this.waiting.values()].some(p => p.through != null)) return true;
    this.waiting.clear();
    return false;
  }

  receive(
    frame: ServerEvent, chars: number, cursors: Readonly<Record<string, number>>,
    deliver: (event: ServerEvent) => void,
  ): void {
    if (!this.waiting.size) return deliver(frame);
    const sid = frame.sid ?? (frame.type === "snapshot" ? frame.cc_session_id : null);
    const pending = sid && this.waiting.get(sid);
    if (!pending) return deliver(frame);
    const lastSeq = cursors[sid] ?? 0;
    if (frame.type === "replay_start") {
      this.progressAt = Date.now();
      if (frame.rebuild) {
        // Discard broadcasts from the old sequence domain, but still hold
        // new live frames beyond the rebuild boundary until replay_end.
        this.forget(sid);
        this.waiting.set(sid, { through: frame.to_seq, early: [], chars: 0 });
      } else pending.through = frame.to_seq;
      return deliver(frame);
    } else if (frame.type === "replay_end"
        || (frame.type === "snapshot" && frame.seq == null && pending.through == null)) {
      // Hello's standalone snapshot is unsequenced. Cached command replies
      // and ring snapshots are ordinary events. Once a replay starts, its
      // end alone establishes which buffered broadcasts were covered.
      this.progressAt = Date.now();
      this.forget(sid);
      deliver(frame);
      const through = frame.type === "replay_end" ? frame.to_seq : lastSeq;
      for (const queued of pending.early.sort((a, b) => a.seq! - b.seq!)) {
        if (queued.seq! > through) deliver(queued);
      }
      return;
    } else if (frame.seq != null && frame.seq > lastSeq
        && (pending.through == null
          ? pending.early.length > 0 || frame.seq > lastSeq + 1
          : frame.seq > pending.through)) {
      if (!this.count) this.progressAt = Date.now();
      pending.early.push(frame);
      pending.chars += chars;
      this.chars += chars;
      this.count++;
      return;
    }
    if (pending.through != null && frame.seq != null) this.progressAt = Date.now();
    deliver(frame);
  }
}
