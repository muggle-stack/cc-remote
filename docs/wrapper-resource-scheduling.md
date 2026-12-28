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

## Claude idle observation

The local `wrapper resources` sample includes `claude_idle` for regular Claude
Code sessions. All profiles keep `observe_only` true. Changing the profile
does not enable a timeout. The existing capacity limit and explicit close
operations are unchanged.

- `blocked` counts one protection reason per excluded resident. Examples include
  `viewed`, `question`, `queued`, `background`, `goal`, `plan`, `unread`,
  `message`, `ownership` and `service_unconfirmed`. Work, private side chats
  and broker-owned terminal processes are outside the candidate pool.
- `observing` counts residents currently passing the checks, grouped by
  `direct` SDK and independent `service`. Sampled idle time starts at zero.
- `candidates.low_memory` counts those observed idle for at least 15 minutes.
  `candidates.balanced` counts those observed idle for at least 60 minutes.
  Both estimates are collected in every profile. A 60-minute candidate also
  appears in the 15-minute count. Missing counts mean zero. An `unavailable`
  sample has no estimate. These counts do not predict RSS savings.

Web and terminal clients report the current session in the existing Hello
and Ping `sid` field. On these two client frames, `view:none` means the client
has no session open (for example, New Chat). It neither renews nor cancels
any lease. A missing or null hint from an older client conservatively protects
all residents for 90 seconds. Cached replay cursors do not signal visibility.

Selecting a resident at startup, on creation or when switching sessions gives
it a 90-second lease. Each view hint renews only the reported resident's lease.
After the last lease expires the next eligible sample starts the idle clock,
even if the Wrapper still targets that session for commands without a session ID.
These hints have no effect on replay, Pong routing or capacity eviction.

The observer uses a monotonic clock tied to the resident context. Activity,
client replacement, loss of connectivity, a sample gap over 135 seconds or
an inconclusive check restarts observation. One worker pass checks pending
plans, unread completions and unsettled message deliveries. The observer
uses the latest ownership scan and never reads conversation transcripts.
It requests one activity inventory per relevant service socket without taking
a controller lease. Older services can return their normal inventory. No
session IDs, paths or content are included in the aggregate log.

Sampling is approximate. An inactive tab may suspend its heartbeats and a
short operation may occur between observations. Never use logged counts to
authorize a close.

### Isolated Claude sleep and resume exercise

Only `tests/test_claude_idle.py` initiates `claude_sleep.try_sleep`. No timer,
profile change or client command invokes it. Tests advance the observation
clock while the pinned SDK runs temporary CLI processes directly or through
a private service socket. The production observer stays passive.

The exercise requires a completed idle window for the selected budget. It
checks ownership and pending work again outside the query lock, then checks
the original resident, transcript, account, client generation and activity
under the query lock and SDK message routing barrier. The independent service
can refuse the conditional close if the controller, journal position or
worker activity has changed. Older services keep their worker.

A confirmed close leaves the resident context, routing key, SDK settings,
sequence and replay ring intact. A normal or queued prompt resumes the same
native session in its original directory and rechecks ownership before send.
Replay and view reports alone do not start a client. A failed startup permits
a subsequent attempt only after cleanup. An unconfirmed exit blocks resume
and eviction. Recovery of uncertain exits and other CLI-dependent commands
remain prerequisites for any automatic rollout.

## Codex idle observation

The same local sample includes `codex_idle`. It measures shared app-server
**subscriptions** held by the Wrapper for regular Code sessions. All profiles
keep `observe_only` true. The two windows, 90-second view leases and
interruption rules are shared with Claude. One idle hour contributes to both
`candidates.low_memory.shared` and `candidates.balanced.shared`.

A subscription enters `observing.shared` only when the bound account, thread,
working directory, native idle status and rollout agree. Work, side chats,
private stdio handles and uncertain proxy generations stay outside the pool.
An interactive owner, competing private process, approval, turn, background
job, pending delivery, unread completion, unresolved goal or queued input
blocks observation. A local-only app-server holding the rollout is recognized
only by the bound process ID **and** start time. This check never grants
write access or changes ownership records.

The observer uses existing ownership, async task and native subagent snapshots
up to 30 seconds old. When the scheduler cannot admit an agent scan, retain
the last check for the same account and thread without extending its lifetime.
Retry at the next regular poll, even during the 15-second idle backoff. A gap
over 30 seconds restarts the clock even if polling recovers before sampling.
A read failure or an incomplete inventory invalidates the check immediately.
A check for selected sessions may read the whole account but updates only
those sessions. Only a scan covering all residents can extend the account's
15-second backoff.

The aggregate counts distinguish stale checks (`agent_scan_stale`), a partial
read (`agent_scan_incomplete`), too many children (`agent_catalog_limit`) and
a missing rollout (`agent_file_missing`). A missing file still blocks its
parent even when the child has been archived. It does not create a new task.
A worker checks persisted turn leases, message state and native SQLite metadata
per account. Missing or incompatible `goals_1.sqlite` or `queue_1.sqlite`
blocks that account as `metadata_unavailable`. Sampling adds no app-server
RPC, transcript scan or tool call. Logs omit IDs, paths and content.

A second subscriber can keep a thread loaded after the Wrapper disconnects.
Even the last disconnect may take time to unload the thread. A candidate
count therefore says nothing conclusive about native process exit, freed
memory or wake latency. Keep existing capacity eviction separate. No timer
disconnects a proxy, evicts a session or restarts the shared server.

### Isolated Codex unsubscribe and resume exercise

Only tests initiate `codex_sleep.try_sleep`. High performance has no idle
window. Tests advance the observation clock by 15 minutes for low memory or
60 minutes for balanced mode. No profile enables automatic unsubscribe.

After a verified window, the exercise refreshes tasks, subagents, ownership,
native turn status and pending work. It rechecks the resident, account, rollout
and activity under the query and daemon generation locks. It then calls
`thread/unsubscribe` for this proxy only. The Wrapper keeps the status socket,
session, sequence and replay ring. A successful receipt confirms removal of
one subscription. Check `thread/loaded/list` separately to verify unloading.

Before the RPC leaves the Wrapper, the session is marked as requiring a new
subscription. A timeout or cancellation keeps this requirement in place.
Browsing history or checking status does not resume the thread. The next
prompt replaces the proxy and must receive an idle bind for the original
thread. The Wrapper verifies ownership, account and working directory before
allowing the ordinary send path to proceed. A failed bind rejects the prompt
without submitting it. The resume operation never retries user input.
If opening the replacement proxy failed after closing the old one, a later
explicit retry can still recognize the original server holding the rollout.
This exception requires a fresh match of both PID and process start time
from the account's daemon manager and no additional private holder.

If the resident or account changes during the bind, or verification is
cancelled, the failed attempt closes only the proxy it opened. It checks
both the process object and the connection generation before cleanup.
An unfinished Goal still blocks a remote clear. On failure, the Wrapper
rechecks the same session's metadata before suggesting the original Codex
client. A queue entry or missing metadata alone cannot produce this hint.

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
