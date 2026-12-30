# Wrapper history scheduling and resource counters

Each Wrapper process owns one history scheduler. The budget covers Claude and Codex page builders, their image and native agent reads, Codex cursor seeding and native navigation, Claude resume preloads and plan recovery, DSH history snapshots, and Gemini native history and agent detail reads. A separately hosted Gemini service keeps its own queue and shares active read permits with the Wrapper through the owner's private state directory.

The scheduler admits up to four concurrent reads, at most two per engine and one per engine/session pair. Gemini keeps its previous single native reader. Navigation, background refresh and speculative work share one active slot. Each process queues up to 128 requests, including up to 16 background requests. With a full queue, an unrelated session can still use a free slot. A busy page request gets a non-authoritative error without overwriting existing turns.

On a device with a separate Gemini service, both processes must run a version
that supports shared permits. During a rolling upgrade an older peer still
uses process-local admission. An in-process deployment needs no lock files.
In shared mode, nonblocking file locks in `history-slots/` enforce the four
active reads and the one background read across both processes. The files
contain no session identifiers or history. Keep them in place while either
process is running. Process exit releases the locks. A waiting process can
reserve the next free permit, so a busy peer cannot immediately refill every
slot. One timer per waiting scheduler retries after 20 ms. Queue priority,
per-engine checks and counters remain local to each process.

All four engines use background priority for navigation indexes, selected navigation pages and archives. When no slot or queue position is available, the Wrapper returns a requester-scoped `TurnNavigation` error. Ordinary `GetHistory` requests keep foreground priority. Only bounded internal producers can wait outside the queue.

Eligible foreground reads go first. A queued background read joins foreground FIFO priority after two seconds. Running reads finish normally. Queued cancellations leave the queue immediately. A cancelled client cannot free an active slot while a thread continues reading. Wrapper shutdown cancels queued requests and drains the scheduler before closing history providers. In shared mode, shutdown interrupts DSH snapshot and baseline RPCs and Codex history RPCs at their call boundaries. A mixed read retains its permit through the current disk operation. Once shutdown starts it cannot enter another RPC.

A full queue admits bounded producers in FIFO order within each priority class. Only the first producer in each class listens for capacity. While the queue is full, those two heads participate in shared permit reservations without taking queue space. Cancelling a head withdraws its reservation. Admission resumes at the native read, preserving earlier catalog work. The Wrapper coalesces updates to a pending refresh and retains at most 128 distinct refresh tasks. It logs extra keys and counts them in `totals.refresh_overflow`. A superseded pagination cursor expires. Speculative prefetch starts only when readers are idle.

Live Claude plan events continue to update the store when a reader is busy. One deferred native reconciliation per affected session checks the source when capacity returns. Invalidation cancels it. Plan queries, dismissals and rollback queue the actual projection under the resolved session ID with both locks released. Publication checks session identity, history continuity, the source fingerprint and the input plan. Recording a client-message alias preserves continuity. A destructive history change breaks it.

Claude and Codex ownership probes finish their state updates under the watch lock and publish mirrors after releasing it. A successful manual takeover folds any change observed during its ownership scan into one history update after the final control state. Pending or failed takeovers still publish changes observed by the scan. A busy mirror leaves a coalesced background refresh. The watch retries on its next pass if the refresh backlog is full. Queued takeover notices follow the corresponding authoritative history. Mirror saturation preserves the outcome of an accepted takeover and the native terminal result of a Broker turn.

## Session eviction and startup

Within one Wrapper generation, all four engines resume event numbering
after the last sequence for up to 4,096 recently retired session IDs.
This covers capacity eviction, local Claude release, Codex archive and
retirement of a stale Codex recovery proxy. The old context stops emitting
before disconnection. A failed connection also preserves any sequence
already issued. A fresh conversation gets its own replay buffer and sequence.
A viewer behind the cursor receives a truncated replay and can fetch the
missing history. The cursor map stores no transcript content.

Startup defers an automatic Claude resume when the saved transcript exceeds
`HISTORY_SOURCE_MAX_BYTES` (64 MiB by default). The saved route remains
available for an explicit switch. When automatic resume is deferred, focus
stays unset even if another directory has a recovered session.
An explicit `CC_RESUME_SESSION_ID` and
recovery of sessions already running in the Claude service take precedence.

If the saved route no longer resolves or the native resume fails, automatic
startup first looks for an unused Claude Code prewarm already recovered for
that account and working directory. This preserves its temporary routing key
without changing the saved route. An older Wrapper may have left an unmarked
blank worker. With no journal events, submitted turn or pending work it can
supply startup focus, but it cannot authorize automatic shutdown.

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

## History index contention

When another session holds the SQLite writer lock, a page, turn detail,
agent detail or image cache hit skips its last-access update. The cached
entry may be evicted sooner. The next uncontended hit records its access
normally. Source validation, cache publication, invalidation and corrupt
row cleanup retain their existing checks and write timeouts.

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
- `history.shared_permits` reports local participation. `shared_contention` counts requests that encountered a busy shared permit at least once. The independent worker includes its own history counters and native cache usage in `antigravity_idle.history` when it supplies an idle sample.
- DSH cache weights count serialized event groups once on insertion. Detail and image requests can recover evicted groups using the original snapshot and page boundaries. An expired DSH snapshot resets the detail cursor. Temporary transport errors preserve the retry position. The Gemini native history cache charges projected transcript bytes. Only reuse validated by the native reader counts as a hit. These gauges exclude Python object overhead and live handles.
- `sessions.capacity` describes the existing resident pool checks. A candidate can still be visible to another client. Observation does not close any session. Disconnect counters distinguish a returned SDK call from an unconfirmed outcome.

## Claude Code idle release

The local `wrapper resources` sample includes `claude_idle` for regular Claude
Code sessions. New and upgraded devices start with observation only. Under
Settings → Performance and resources, turn on Claude Code idle release for
the device. Balanced waits 60 minutes and Low memory waits 15 minutes. High
performance suspends release and remembers the switch. Changing either the
device mode or the switch starts a fresh observation window. Disabling it
prevents further releases and leaves sleeping sessions available on demand.

- `blocked` counts one protection reason per excluded resident. Examples include
  `viewed`, `question`, `queued`, `background`, `native_work`, `goal`, `plan`, `unread`,
  `message`, `ownership` and `service_unconfirmed`. Work, private side chats
  and broker-owned terminal processes are outside the candidate pool.
- `observing` counts residents currently passing the checks, grouped by
  `direct` SDK and independent `service`. Sampled idle time starts at zero.
- `closed` and `recovered` count transitions in this pass. `sleeping` counts
  residents retaining their replay buffer without a running CLI. A nonzero
  `unconfirmed` count indicates an unresolved shutdown. The service must
  support both conditional close and exit verification. Eligible workers
  hosted by an older service stay active and count as `unsupported_service`.
- `candidates.low_memory` counts those observed idle for at least 15 minutes.
  `candidates.balanced` counts those observed idle for at least 60 minutes.
  Both estimates are collected in every profile. A 60-minute candidate also
  appears in the 15-minute count. Missing counts mean zero. An `unavailable`
  sample has no estimate. These counts do not predict RSS savings.

Web and terminal clients report the current session in the existing Hello
and Ping `sid` field. On these two client frames, `view:none` means the client
has no visible session (for example, New Chat or a hidden tab). A tab keeps
sending heartbeats while hidden and announces its view immediately on return.
An empty view neither renews nor cancels
any lease. A missing or null hint from an older client conservatively protects
all residents for 90 seconds. Cached replay cursors do not signal visibility.

Selecting a resident at startup, on creation or when switching sessions gives
it a 90-second lease. Each view hint renews only the reported resident's lease.
After the last lease expires the next eligible sample starts the idle clock,
even if the Wrapper still targets that session for commands without a session ID.
These hints have no effect on replay, Pong routing or capacity eviction.

The observer uses a monotonic clock tied to the resident context. Activity,
client replacement, a sample gap over 135 seconds or an inconclusive check
restarts observation. While disconnected no release is allowed. A short
interruption preserves the interval through the last successful check if
the next sample validates the same binding within 135 seconds. Offline
time earns no credit. Reconnection gives clients 90 seconds to reassert
their views before a close is allowed. One worker pass checks pending
plans, unread completions and unsettled message deliveries. The observer
uses the latest ownership scan and never reads conversation transcripts.
It requests one activity inventory per relevant service socket without taking
a controller lease. Older services can return their normal inventory. No
session IDs, paths or content are included in the aggregate log.

Sampling is approximate. An inactive tab may suspend its heartbeats and a
short operation may occur between observations. Never use logged counts to
authorize a close.

### Native timers and detached tools

`native_work` protects Claude's scheduled wakeups, cron jobs, monitors and
background Bash commands even when the ordinary background list is empty.
This also prevents capacity eviction and local release. The CLI owner tracks
native tool IDs, deadlines and command lifecycle receipts in memory. It keeps
no prompt or command text in this accounting. A started wakeup stays
protected until its own command finishes or is cancelled. Scheduling the
next wakeup keeps the process alive. A recurring job needs confirmed
cancellation or an empty native inventory.

The CLI may remove a one-shot before it starts without sending a delivery
receipt. For a single outstanding one-shot with a known deadline, the owner
allows one hour of lateness on both the wall and monotonic clocks. It then
requires two quiet checks at least 60 seconds apart, with no observed
intervening work, before lifting the timer guard. A queued command, an
unresolved call, running work, missing deadlines and overlapping schedules
block this timeout. The usual idle window and final close checks still apply.
For a single one-shot cron, a native start up to one second early counts
as delivery. Loop wakeups require an exact match on the scheduled timestamp.

The independent service retains this state when a controller disconnects or
the journal is pruned. It reports only a busy flag for this check. If an
older service already discarded events before reattachment, the Wrapper
cannot rule out a pending timer and keeps that worker resident. Starting a
new CLI gives it fresh tracking. These guards do not persist timers across
an explicit process stop or a machine restart.

Capacity eviction of a managed Code or Work session rechecks the worker's
identity, workspace and journal at the service. A retained session needs a
verified transcript path and file identity to resume after a concurrent
request or a lost close reply. An incomplete watch defers eviction. Work
sessions remain outside automatic idle release.

### Closing and waking a worker

An unused automatic startup worker has no transcript yet. The Wrapper marks
its origin at creation and applies the same opt-in idle windows and view
leases as for native sessions. This also lets redundant prewarms sleep one
at a time. A manual New Chat does not receive the marker. A service must
support conditional prewarm close and verify the exact temporary key, empty
journal and absence of submissions and pending callbacks. MCP initialization
can finish after reattachment and still blocks shutdown.

The first prompt or runtime control wakes the worker on its temporary route.
Model, permission, effort and auto-compaction changes all verify the previous
exit first. A new compaction threshold is validated and passed to the first
launch, avoiding a second restart. The first prompt binds the native ID as
usual. No placeholder transcript is created.

Startup events wait for the wake to commit. If a late update guard rejects
the command and the service explicitly vetoes closing the newly opened worker,
the Wrapper keeps the verified controller to drain its events. A lost reply
keeps the route blocked until the service confirms exit, using the temporary
key captured at shutdown even if a later event changed idle eligibility.

Once enabled, the Wrapper can release at most one eligible Claude worker
per resource sample. It starts with the longest completed idle window and
checks ownership and pending work again outside the query lock, then checks
the original resident, transcript, account, client generation and activity
under the query lock and SDK message routing barrier. The independent service
can refuse the conditional close if the controller, journal position or
worker activity has changed. Older services keep their worker.

A confirmed close leaves the resident context, routing key, SDK settings,
sequence and replay ring intact. A normal or queued prompt resumes the same
native session in its original directory and rechecks ownership before send.
Reading history, status or usage does not start a client. Controls needing
a live CLI (model, effort, permission, automatic compaction, Goal, manual
compaction and rewind) use the same ownership checks before proceeding.
Cold startup adds latency, particularly with large transcripts or MCP servers.

After a lost reply the Wrapper checks the exact child process handle or
asks the original service instance about the original worker. Only a proven
exit and unchanged identity permit recovery. An unverifiable worker, changed
service instance or competing writer blocks resume, eviction and takeover.
Both the resource sampler and the next write can retry verification.
If the open reply itself goes missing, the service can clean up only an
unclaimed new worker with the matching single-use opening ID, an empty
journal and no active work. Pending MCP initialization can be cancelled
only when it matches the original initialization message. Any tool call,
permission, dialog or another controller attaching blocks this cleanup.
The resident still counts toward the capacity limit after the child exits.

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

## DSH and Gemini idle observation

The same sample reports `dsh_idle` and `antigravity_idle` with the same view
leases and 15/60 minute observation windows. Both remain observation-only.
Counts measure subscriptions or sessions. They cannot predict how much memory
would be released by closing a shared process.

DSH checks connected subscriptions without calling the Host. Desktop ownership,
handoff, an active or blocked Goal, an armed activation, plans, terminal
attachments, diagnostic watches and unfinished exports prevent an idle claim.
At capacity, the Wrapper can detach an idle foreign Web subscription or a
closed, restorable native side chat without releasing its owner's Agent.
Completed export files remain available for retries until cache expiry.
`dsh_export_disk_bytes` counts these temporary files and partial downloads.

Gemini checks the resident ACP handle, login, pending subagent dispatches,
control restoration, prompt handoff, background work, unread receipts and
unsettled session messages. An unavailable saved setting blocks observation
but does not reserve a slot. On reopen the same selection must still be
confirmed before sending if the model or permission mode is unavailable.
Sessions with a mounted Computer Use server are excluded from candidates.
The observer distinguishes a resumed session awaiting its first prompt
(`browse`) from an interactive one.

An independent Gemini worker advertises optional sampling at attach time.
The controller sends remaining lease times over the existing local connection.
It retains visits until acknowledged, including visits whose leases expired
during a skipped sample. A view change during sampling invalidates that reply.
Missing view information blocks observation. An unknown viewer, a reconnect
or an uncertain RPC outcome resets the worker's observation window.
The sampler never attaches a worker or starts ACP.
Older workers report no sample. Their existing control protocol is unchanged.

With ACP resume support, switching to a saved session restores its controls
without creating MCP directories, sockets or processes. The first prompt
mounts tools and loads history. Failed loads revoke the entire mount before a
retry, even if no tools have connected yet. Load-only clients retain their
earlier behavior. A cold model picker uses the requested model when provided
and otherwise the saved selection. Each Gemini
desktop MCP watches a dedicated mount socket so it can exit when its session
closes even if the shared ACP process keeps stdin open.

### Gemini MCP bridges

The Wrapper mounts one stdio bridge per ordinary MCP server. Signed macOS
executables and Linux executables are built on the corresponding native
release runners. The Wrapper checks the bundled executable and its loader
before giving any server commands to ACP. If unavailable, it supplies the
isolated Python bridge for that mount. A missing binary is normal for source
installs and stays quiet. If an installed binary fails validation, the process
logs one warning per reason without paths or probe output. Each new mount
checks again. The check never replays a tool call.
Computer Use keeps its own helper and lifetime socket.

The Wrapper holds an exclusive lock on a private file for the duration of
the mount. Each bridge waits for a shared lock on that file independently
of the data connection. A slow reader or a half-closed input can still
receive the last reply. Explicit mount revocation or owner exit interrupts
even a blocked stdout write. Revoking one mount leaves other sessions of
the same ACP process alone. Browsing a resumed session creates no lock file.

## Resource profiles

Choose a mode for the running device and a separate mode for the current browser
under Settings → Performance and resources. Both start in high performance.
These cache targets leave the default 20-session resident pool, history
retention, maximum file sizes and scheduler admission limits unchanged.
The separate [Claude Code switch](#claude-code-idle-release) is off by default.
RSS also depends on active work and external services.

| Scope and target | High performance | Balanced | Low memory |
| --- | ---: | ---: | ---: |
| Device · replay per session, all engines | configured ceiling (default 24 MiB) | 12 MiB | 8 MiB |
| Device · Claude Code idle release when enabled | paused | 60 min | 15 min |
| Device · Codex details per account | 64 MiB | 32 MiB | 16 MiB |
| Device · speculative Codex history reads | on | on | off |
| Device · DSH main turns (up to 64) | 32 MiB | 16 MiB | 8 MiB |
| Device · DSH agent pages (up to 12) | 32 MiB | 16 MiB | 8 MiB |
| Device · Gemini native history (up to 2) | 48 MiB | 32 MiB | 24 MiB |
| Browser · history and inline images | 48 + 24 | 24 + 12 | 12 + 6 |
| Browser · session runtimes | 64 | 24 | 10 |
| Browser · parked previews | 8 | 3 | 1 |
| Browser · pages per agent detail window | 3 | 2 | 1 |
| Browser · serialized events per agent detail window | 16 MiB | 8 MiB | 4 MiB |
| Browser · older page prefetch | on | on | off |

Lowering a budget evicts the least recently used entries. An oversized result
is served directly without flushing unrelated entries. A small budget can
require extra reads when alternating between two large transcripts. DSH
handoff shares the same caches across both transports. Cache limits leave
the source history, live transcript and wire page sizes unchanged.

The Wrapper persists the mode, schema and `claude_idle_reclaim` boolean in `resource-profile.json` in
its state directory. A successful write applies to resident and new sessions,
then notifies clients connected to that device. A separately hosted Gemini
worker checks its owner's setting every five seconds. An older Wrapper can
still chat during an upgrade. Device modes require wire protocol v107 or
later. The opt-in switch requires v108 and defaults off for older records.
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
