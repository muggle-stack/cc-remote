# Wrapper history scheduling and resource counters

Each Wrapper process owns one history scheduler. The budget covers Claude and Codex page builders, their image and native agent reads, Codex cursor seeding and native navigation, Claude resume preloads and plan recovery, DSH history snapshots, and Gemini native history and agent detail reads. A separate Gemini service runs its own scheduler. Sharing across processes would require a separate coordination mechanism.

The scheduler admits up to four concurrent reads, at most two per engine and one per engine/session pair. Gemini keeps its previous single native reader. Navigation, background refresh and speculative work share one active slot. The scheduler queue holds up to 128 requests, including up to 16 background requests. With a full queue, an unrelated session can still use a free slot. A busy page request gets a non-authoritative error without overwriting existing turns.

All four engines use background priority for navigation indexes, selected navigation pages and archives. When no slot or queue position is available, the Wrapper returns a requester-scoped `TurnNavigation` error. Ordinary `GetHistory` requests keep foreground priority. Only bounded internal producers can wait outside the queue.

Eligible foreground reads go first. A queued background read joins foreground FIFO priority after two seconds. Running reads finish normally. Queued cancellations leave the queue immediately. A cancelled client cannot free an active slot while a thread continues reading. Wrapper shutdown cancels queued requests and drains the scheduler before closing history providers.

A full queue admits bounded producers in FIFO order within each priority class. Only the first producer in each class listens for capacity. Admission resumes at the native read, preserving earlier catalog work. The Wrapper coalesces updates to a pending refresh and retains at most 128 distinct refresh tasks. It logs extra keys and counts them in `totals.refresh_overflow`. A superseded pagination cursor expires. Speculative prefetch starts only when readers are idle.

Live Claude plan events continue to update the store when a reader is busy. One deferred native reconciliation per affected session checks the source when capacity returns. Invalidation cancels it. Plan queries, dismissals and rollback queue the actual projection under the resolved session ID with both locks released. Publication checks session identity, history continuity, the source fingerprint and the input plan. Recording a client-message alias preserves continuity. A destructive history change breaks it.

Claude and Codex ownership probes finish their state updates under the watch lock and publish mirrors after releasing it. A successful manual takeover folds any change observed during its ownership scan into one history update after the final control state. Pending or failed takeovers still publish changes observed by the scan. A busy mirror leaves a coalesced background refresh. The watch retries on its next pass if the refresh backlog is full. Queued takeover notices follow the corresponding authoritative history. Mirror saturation preserves the outcome of an accepted takeover and the native terminal result of a Broker turn.

## Large Claude transcripts

The bounded page reader and the ancestry graph share one scan at a time per
resolved path within a history store. Each reader still selects its own
snapshot and builds its own result. A changed file requires reading the
entire indexed prefix again. Only new complete records need parsing on a
verified append. An interior rewrite forces a rebuild.

For prefixes of at least 256 MiB, a high-performance Claude page request can
use one extra thread when it is the sole admitted read, the queue is empty,
the scheduler has spare capacity, and Python reports at least four CPUs and
supports positioned reads. The first refresh of a provisional summary for
that viewer can use the same optimization at background priority. Prefetch,
watch mirrors, ordinary background reads and the other two profiles keep
serial verification. The process permits at most one helper at a time.

An in-memory copy of the SHA-256 state near the midpoint lets the helper read
the second range while the caller verifies the first. Both the midpoint and
the original full checksum in SQLite must match, and the source must remain
stable. The first verification after a restart or a large size change seeds
the midpoint serially. The index format and total bytes checked are unchanged.

## Codex rollout fallback

When looking for a page boundary in reverse, the reader can identify a legacy
user message from the immediately preceding complete line in the same chunk.
It falls back to the existing byte-offset lookup when that line crosses the
chunk boundary. Blank lines still break adjacency. Both plain and compressed
rollouts use decoded byte offsets. This saves repeated reads during a scan.
The first distant lookup can still require walking back from the tail.

On older-page misses in task-based rollouts of at least 32 MiB, that scan
also records the cursor and alias hashes it actually observed. It seals an
index range after at least 8 MiB at the start of a complete native task.
Later reads, including after a restart, can skip consecutive ranges known
not to contain the requested cursor. The usual reverse reader still resolves
the matching range, steering order, automatic continuations and byte limits.
The per-session index is capped at 1 MiB within the existing Codex readout
budget, including checksums. There is no extra background scan or index
work on the latest page.

For plain rollouts of at least 256 MiB, an interactive older-page scan in
high-performance mode can hash the raw chunks it is already reading. This
uses the same single helper permit as Claude verification, requires four
available CPUs and spare scheduler capacity, and queues at most two 1 MiB
chunks. Without that permit the scan can still index an exact snapshot.

After growth, the reader parses the newest range again, including partial
records and new steers. It must find the same user task boundary within
32 MiB. It rechecks every skipped chunk against its SHA-256 digest and
checks the line cut before using earlier ranges. The helper can verify
half of a large range. All profiles can use existing checksums serially.
Only revalidated ranges and newly parsed ranges may be saved, after the
usual stable snapshot and revision checks. This saves parsing time, but
the verification still reads the skipped bytes. Missing coverage, a new
file identity, an ambiguous boundary or a failed check falls back to the
ordinary reverse scan. Compressed rollouts use exact snapshots only.
The counter `totals.codex_verified_bytes` counts successfully verified
chunk bytes, excluding normal parsing reads.

When Codex's own navigation projection catches up, the reader retrieves
item counts and last mutation ordinals for the thread in one SQL statement.
Late updates to earlier turns still invalidate their individual projections.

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

## Resource profiles

Choose a mode for the running device and a separate mode for the current browser
under Settings → Performance and resources. Both start in high performance.
These are cache targets. The default 20-session resident pool, native process
lifetimes, history retention, maximum file sizes and scheduler admission limits
stay the same. RSS also depends on active work and external services.

| Scope and target | High performance | Balanced | Low memory |
| --- | ---: | ---: | ---: |
| Device · replay per session, all engines | configured ceiling (default 24 MiB) | 12 MiB | 8 MiB |
| Device · Codex details per account | 64 MiB | 32 MiB | 16 MiB |
| Device · speculative Codex history reads | on | on | off |
| Browser · history and inline images | 48 + 24 | 24 + 12 | 12 + 6 |
| Browser · session runtimes | 64 | 24 | 10 |
| Browser · parked previews | 8 | 3 | 1 |
| Browser · pages per agent detail window | 3 | 2 | 1 |
| Browser · serialized events per agent detail window | 16 MiB | 8 MiB | 4 MiB |
| Browser · older page prefetch | on | on | off |

The Wrapper persists only the mode and schema in `resource-profile.json` in
its state directory. A successful write applies to resident and new sessions,
then notifies clients connected to that device. A separately hosted Gemini
worker checks its owner's setting every five seconds. An older Wrapper can
still chat during an upgrade. Device settings require wire protocol v107.
The Relay does not store preferences. Device settings use an ordered lane in
the bounded command scheduler, independent of the focused engine and session
startup. Pending writes count as device activity during update admission.
During maintenance only the device controls are disabled. When the device
is available again the browser reads the confirmed mode without resubmitting
a previous write.

An operator's replay ceiling always wins. A single newest frame can exceed
the soft target if it fits under that ceiling. Lowering a target discards older
frames first, preserving sequence numbers and normal replay gap reporting.
The Codex detail cache retains source locators so discarded events can be read
again. Explicit history requests continue to work with prefetch off.

The browser saves its mode per origin in local storage and synchronizes tabs.
If storage is blocked, the current page can still switch modes. Active work,
outstanding sends and in-flight image requests may temporarily exceed the
targets. The current preview stays open. Navigation, budget changes and
background replies use the same eviction order for parked previews. Idle
previews leave first. If all eight slots hold pending work, a new pending
preview replaces the oldest read before a save or authorization. If all
are awaiting save or authorization results, the oldest slot leaves first.
A cache miss may require reloading the content from the device.

### Agent detail

The browser evicts whole pages from the edge opposite the requested direction.
One complete page can exceed the byte target. Both edges retain their own
cursor and snapshot revision. Reading older pages pauses automatic refresh.
The panel opens at the latest output with just the engine animation while
the first page loads. Scrolling up to the top requests one older page per
gesture, including on short pages. A delayed spinner occupies no layout space.
The previous first step stays in place when retained, even if a retry removes
an error banner. When adjacent classic tool groups merge, the open group and
its expanded calls stay open. A single-page window opens at the end of the
preceding page. Navigating toward newer steps preserves the page boundary
even when the browser clamps the scroll offset. Moving away during a request
discards the late page. A failed request leaves the existing events visible
for retry.

Codex activity and settings share a background scheduler key per account.
The activity reader still reads native bytes, but skips decoding recognized
response items. After catching up with no active children or running parents,
periodic checks can back off to 15 seconds. Explicit refreshes bypass the delay.

Opening a Codex agent builds a temporary index of public display groups.
The Wrapper retains at most two idle indexes, each with at most 200,000 groups
and 256 MiB of packed data. The translator uses a temporary SQLite database
during construction. These are separate from the official turn detail cache.
Paging reuses the index for the same verified prefix. An updated latest view
can require a fresh build. Closing the Wrapper releases the temporary files.
