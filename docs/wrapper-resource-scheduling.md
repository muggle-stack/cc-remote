# Wrapper history scheduling and resource counters

Each Wrapper process owns one history scheduler. The budget covers Claude and Codex page builders, their image and native agent reads, Codex cursor seeding and native navigation, Claude resume preloads and plan recovery, DSH history snapshots, and Gemini native history and agent detail reads. A separate Gemini service runs its own scheduler. Sharing across processes would require a separate coordination mechanism.

The scheduler admits up to four concurrent reads, at most two per engine and one per engine/session pair. Gemini keeps its previous single native reader. Navigation, background refresh and speculative work share one active slot. The scheduler queue holds up to 128 requests, including up to 16 background requests. With a full queue, an unrelated session can still use a free slot. A busy page request gets a non-authoritative error without overwriting existing turns.

All four engines use background priority for navigation indexes, selected navigation pages and archives. When no slot or queue position is available, the Wrapper returns a requester-scoped `TurnNavigation` error. Ordinary `GetHistory` requests keep foreground priority. Only bounded internal producers can wait outside the queue.

Eligible foreground reads go first. A queued background read joins foreground FIFO priority after two seconds. Running reads finish normally. Queued cancellations leave the queue immediately. A cancelled client cannot free an active slot while a thread continues reading. Wrapper shutdown cancels queued requests and drains the scheduler before closing history providers.

A full queue admits bounded producers in FIFO order within each priority class. Only the first producer in each class listens for capacity. Admission resumes at the native read, preserving earlier catalog work. The Wrapper coalesces updates to a pending refresh and retains at most 128 distinct refresh tasks. It logs extra keys and counts them in `totals.refresh_overflow`. A superseded pagination cursor expires. Speculative prefetch starts only when readers are idle.

Live Claude plan events continue to update the store when a reader is busy. One deferred native reconciliation per affected session checks the source when capacity returns. Invalidation cancels it. Plan queries, dismissals and rollback queue the actual projection under the resolved session ID with both locks released. Publication checks session identity, history continuity, the source fingerprint and the input plan. Recording a client-message alias preserves continuity. A destructive history change breaks it.

Claude and Codex ownership probes finish their state updates under the watch lock and publish mirrors after releasing it. A successful manual takeover folds any change observed during its ownership scan into one history update after the final control state. Pending or failed takeovers still publish changes observed by the scan. A busy mirror leaves a coalesced background refresh. The watch retries on its next pass if the refresh backlog is full. Queued takeover notices follow the corresponding authoritative history. Mirror saturation preserves the outcome of an accepted takeover and the native terminal result of a Broker turn.

## Adding a reader

- Perform permission checks before sharing work. Use the scoped wire session ID. Keep owner, revision and page parameters in the sharing key. Head and full event pages also require the same live sequence. Across live deltas only share authoritative older summaries with completed turns and verified source and projection receipts. Refresh control fields on a separate reply. Copy the page before adding recipient-specific fields. DSH and Gemini keep their native snapshot and ownership checks.
- Submit the actual read using a coroutine factory or the scheduler's thread helper. Keep revision retries within the same permit. Never recursively acquire the same session's permit, wait for a client ACK, or send an event inside a reader.
- Keep command ordering, native watchers and live state changes on their existing paths. Heartbeats retain their routing and do not require a session's emission lock or consume replay sequence numbers.
- Record sizes and times without including paths, session IDs, arguments or content. Preserve full prefix verification and the original byte ranges of indexed records.

## Reading the local sample

The Wrapper writes a `wrapper resources` log entry on startup and then every 60 seconds. The sample contains instantaneous queue, residency, cache, disk and memory gauges, plus cumulative counters and maxima since process start. Compare successive samples when investigating a particular time interval.

- `commands` measures admitted command work. History runs separately. `history` reports admitted reads, waiting time, occupancy, failures and saturation. `backpressure` counts producers waiting for queue space, `deferred` counts immediate reads handed off and `busy` counts rejected requests. `totals.pages` counts pages returned without an error. `totals.page_joins` counts callers sharing an in-flight page. `page_cache_hits` and `indexed_page_hits` refer to different cache layers.
- `claude_index_bytes` and `claude_verified_bytes` count logical bytes consumed during profiled page scans and strict prefix verification. `history_wire_bytes` measures serialized page replies. `preview_source_bytes` uses reported file sizes. None of these measures physical disk traffic.
- `ring_wire_bytes` counts serialized replay entries. DSH page and agent page counts cover the shared cache once. The history index and its WAL report separate file sizes. The process tree sums sampled RSS, including shared pages once per process. Independently hosted services are outside that tree. Never base eviction on this sum alone. Service ownership, external service usage, system pressure and cgroup headroom require separate checks. Linux reports host available memory and cgroup v2 counters where readable. macOS reports the native pressure level. Missing probes and unlimited cgroup limits are null.
- `sessions.capacity` describes the existing resident pool checks. A candidate can still be visible to another client. Observation does not close any session. Disconnect counters distinguish a returned SDK call from an unconfirmed outcome.

The existing session cap, replay budget, idle behavior and client settings remain unchanged.
