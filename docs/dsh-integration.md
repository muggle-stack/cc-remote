# DSH integration on the current cc-remote architecture

## Baseline and ownership

DSH integration ships in cc-remote **v5.0.0**. Development started from
`v4.0.29` (`fb60c7ef9348`) without merging the historical DSH branch.
Supported `@deepseek-ai/dsh` versions are `0.2.2-rc.1`, `0.3.0-rc.4` and `0.4.0-rc.2`.
The Wrapper checks metadata contract 3 and the exact version on each new API
Peer. A version change within one connection or an unknown version fails closed.

DSH owns model credentials, Agent execution, plugins, native session storage,
and native message admission. cc-remote owns device-scoped routing, its current
history projection and UI. Detaching a client or restarting a Wrapper must not
cancel an Agent. Unknown outcomes of mutations must not be retried.

## Required integration and acceptance

| Area | Required behavior |
| --- | --- |
| Connection | Authenticated local official API, bounded HTTP/mux streams, generation-scoped event answers, explicit disconnect and compatibility errors |
| Sessions | Current engine selector and new-chat composer, native presets and model catalog, list/search/rename/pin/archive/fork, native identity preservation |
| History | Read-only cold pages, V4 messages and surfaces, lazy process detail and images, exact live replay and replacement boundaries |
| Input | Text, images and files; native commands and Skills; steering, queue edits and explicit cancellation |
| Questions | Current multi-question UI, single/multiple selection and free text, collapse/restore without answering, native cancellation, timed waits and continued answers |
| Workspaces | Registered project order, confirmed archive of idle members, session-scoped file search and change notifications |
| MCP | Live server state, optional connector setup, selective import, enable/disable, probe and restart |
| Permissions | Native permissions/approval choices, exact session and event ownership, no implied approval |
| Execution | Native model/effort/defaults, context/compaction, goals and plans; no fabricated account quota or token-budget controls |
| Background work | Native subagent/job status in the shared background-task UI, details and supported continuation/control |
| Deliverables | Current Artifacts and preview interfaces, native declared output files, exact historical changed-file records |
| Extensions | Native effective commands/Skills/plugin inventory and supported native management; capability absence is explicit |
| UI | Current desktop/mobile and theme system, engine marks, keyboard navigation, side panels, completion state |
| Compatibility | Existing Claude/Codex behavior, device authorization, queue ownership, no model turn for read-only operations |

Completion requires behavioral tests against the pinned native runtime in an
isolated home with a deterministic model fixture, plus the repository's complete
gate. Production DSH homes and model credentials are never used for migration
tests. A feature is not complete merely because its button renders or an RPC
accepts a request. Unsupported upstream capabilities must be documented rather
than emulated by writing native files.

## Verified upstream contracts

- The Gateway retains named-argument unary requests and `/api/remote.mux`.
  `/connect` provides a dedicated API Peer with a socket-owned lifetime; event
  answers require the current `$events` `clientId` and exact `eventId`.
- `session/list` takes `_request`. `session/projections` returns an exact
  `asOfSeq` for current-format cold sessions, or `migration-required` hints.
  Read through that cursor with `session/events` on 0.4 or `session/page` on older
  Hosts without creating an Agent.
- On 0.4 the sidebar requests one expanded page from `session/searchStream`.
  It filters out private sessions and subagents before showing up to 20 hits.
  Only a further visible hit triggers the truncation hint. Older Hosts can
  return a smaller native page, so filtering may leave fewer than 20 hits. A title
  hit opens the session. For prompts, responses, thinking and tool calls the
  metadata plugin matches field, snippet and UTF-16 highlight ranges before
  returning an event sequence. Identical excerpts may be indistinguishable.
  The Host controls indexing. The two older versions use their original query
  index and do not require the new `sessionSearch` service.
- `session/follow` is passive by default. cc-remote does not set
  `activate`. Cold history remains bounded projection/page I/O, and reading
  a prepared session or subscribing to it must not create an Agent or model turn.
- Control projection frames contain one atomic `changes: [{key, val}]` batch
  at a native sequence, including null values. Attachment reads take the full
  native image reference, retained privately from that exact session history;
  browser-supplied attachment references are never accepted.
- Session logs use the current V4 message contract. Projection-cache hints are
  not proof of live lifecycle or message ownership.
- Models are provider/model pairs with native reasoning choices. Never limit
  the catalog to a model hard-coded by an old adapter. The old Host uses
  `session/modelCatalog` and the new Host uses `models/catalog`.
- The new Host accepts `subagents/prompt` using a child ID and delivery mode.
  It uses `subagents/interruptByUser` for a user stop. Check the native catalog
  and direct parent before either operation. On the old Host keep the original
  parent-addressed calls. A child fork can inherit parent history. Read from
  the native child descriptor and show the initial delegated task only once.
- New plugin bundles advertise `update` in place of `updatable`. Git upgrades
  require an eligible pin from a configured market. Recheck the installed
  bundle, source, compatibility and exact pin before calling the Host.
- New recommendation cards arrive in assistant Markdown. Only a matching
  Host proposal with the same message, turn and contents replaces the fence.
  The old Host uses `propose_action` and its tool call ID.
- Native side chats (`origin: side`) and their descendants stay out of the
  session list, search, references and scheduling. The private panel accepts
  only Wrapper-created associations for the authenticated owner and source
  session. Side conversations created elsewhere stay in their own UI.
  Ordinary user forks remain visible.

## Official references

- [0.4 release](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.4.0-rc.2)
- [0.3 release](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.3.0-rc.4)
- [Previous release](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.2.2-rc.1)
- [Connection](https://github.com/deepseek-ai/deepseek-harness/tree/dsh-v0.3.0-rc.4/packages/client/connection)
- [Gateway](https://github.com/deepseek-ai/deepseek-harness/tree/dsh-v0.3.0-rc.4/packages/api/gateway)
- [Session Controller](https://github.com/deepseek-ai/deepseek-harness/tree/dsh-v0.3.0-rc.4/packages/api/session-controller)
- [Native Session](https://github.com/deepseek-ai/deepseek-harness/tree/dsh-v0.3.0-rc.4/packages/core/session)
- [SDK protocol](https://github.com/deepseek-ai/deepseek-harness/tree/dsh-v0.3.0-rc.4/packages/sdk/protocol)

## Local setup

On macOS, [installer-managed handoff](#installer-managed-handoff) can provision
the Web Host and its dependencies. For manual setup, install DSH separately.
Use Node 24.22.3 or newer within 24.x for both pins.
The newer DSH package specifies `^24.22.3 || >=26.13.1`. The Web build and
offline probes use Node 24.
Do not point migration experiments at an existing DSH home. DSH still owns its
provider login, API endpoints, credentials, presets, and plugin configuration.

Choose a connection mode for the Wrapper. With [standalone Web](#standalone-web-host)
you do not need Desktop. [Desktop sharing](#desktop-sharing) uses the official
app's own Host. [Automatic handoff](#automatic-handoff) adds an independent
Web Host for use while Desktop is closed. DSH permits just one writer per
session, even when idle.

### Installer-managed handoff

On macOS, run the [Wrapper installer](installation_en.md#3-connect-the-computer-running-codex-or-claude)
with `--dsh-handoff` or accept the first interactive pairing prompt when DSH
is detected. Enter `n` to skip it and retain a manual setup. Unattended installs
skip DSH unless explicitly requested. Native sign-in, sessions and Desktop
remain under the desktop user's control. The official side chat plugin is a
separate choice.

For a new Web service the installer probes the matching npm CLI, its required
modules and Node.js on PATH. If the probe fails (including when `dsh` launches
Desktop), it prepares a private runtime under `dsh-handoff/`. This uses the
official Node.js 24.23.0 macOS archive from nodejs.org with a pinned SHA-256
and `npm ci --ignore-scripts` with the shipped lock and registry.npmjs.org
tarball integrity checks. Failed downloads leave the existing configuration
intact. A validated runtime can be reused after rollback. No global install or
shell changes are needed.

The installer recognizes a same-user
cc-remote Web LaunchAgent with an explicit Node and DSH entry, `--profile web`,
optional absolute `--patch` files, and `--host 127.0.0.1 --port PORT --no-open`.
A running service must have its matching local Wrapper pairing and private
stdout log for rollback. Multiple candidates, unknown ownership, conflicting
manual sockets, incompatible versions and active work leave the setup unchanged.
For other layouts use the manual instructions below.

Both profiles must use the same native home, user and session store. Check
model access, permissions and presets in each profile. The installer appends a
Web overlay after existing patches and merges the Desktop profile only when a
compatible app is installed in Applications. Without Desktop, Web works alone.
Rerun the opt-in after installing Desktop later. An already running Desktop
loads its sharing plugin on the next full quit and reopen. The Wrapper uses
the Web Host in the meantime. See [handoff behavior](#automatic-handoff).

The private Wrapper state directory holds `dsh-handoff/` with versioned plugin
copies and local sockets. The installer writes `dsh-service.json` only after
the Web ownership and API probes succeed. A running Desktop plugin must also
pass the API probe. These checks never send model messages. Ordinary Wrapper
updates retain this binding without restarting Web. Explicit socket environment
settings take precedence as a pair.

For a custom activation, run the helper as the desktop user. Prepare dependencies
before stopping the Wrapper. Run the second command inside the normal activation
transaction with the Wrapper stopped. Pass the actual Wrapper plist and an
unused private backup directory.

```sh
"$release/.venv/bin/python" -IB "$release/deploy/install_dsh_handoff.py" \
  --wrapper-plist "$wrapper_plist" --prepare
# After the regular Wrapper stop barrier
"$release/.venv/bin/python" -IB "$release/deploy/install_dsh_handoff.py" \
  --wrapper-plist "$wrapper_plist" --backup "$backup"
```

Use `--check` with just `--wrapper-plist` for a read-only connection check.
The standard installer restores the DSH backup if activation fails. To undo a
custom activation, let work finish, quit Desktop, stop the Wrapper normally and
repeat the helper command with the original backup and `--restore`. Concurrent
profile changes stop automatic rollback. On rollback of a running legacy Web
job, the helper verifies the fresh launch token from newly appended private
stdout and refreshes the original local control pairing. Do not share the log
or the backup. The helper never restarts the Wrapper on its own.

For an offline install, repeat-install and rollback check, run
`python -m tests.dsh_native_install --installation /absolute/path/to/dsh-install`
on macOS with Node 24. The test uses a disposable home, real local Web
processes, a scripted model and a substitute for launchd.

### Standalone Web Host

Add this integration extension to the native DSH patch configuration, using the
absolute path in the active cc-remote source tree or Wrapper release:

```yaml
- insert:
    - id: cc-remote-metadata
      name: /absolute/path/to/cc-remote/integrations/dsh/cc-remote.mjs
```

Start DSH with that patch and its normal native configuration:

```sh
dsh --profile web --patch /absolute/path/to/patch.yml --no-open
python -m cc_remote.wrapper.dsh_pair --file ~/.config/cc-remote/dsh-connection.json
```

The pairing command prompts without echo for DSH's local login URL. It verifies
the pinned native contract without creating an Agent, then atomically saves a
mode-0600 control pairing file. Set `CC_REMOTE_DSH_CONNECTION_FILE` in the
Wrapper's external environment to that file's absolute path. Never put its
contents or the login URL in shell arguments, Git, browser state, or chat.
Use a literal loopback IP with an explicit port; pairing does not expose DSH to
the public network. Re-pair if DSH rotates its native control credential.

The metadata extension is required for this integration's command/Skill catalog,
full-text match location, and declared deliverables. It adds authenticated,
bounded read endpoints using metadata/catalog contract 3. Native schedules
use the official `schedule/create`, `schedule/edit`, and `schedule/run` APIs;
the old private schedule-creation shim is removed.
Session execution, native history, models,
questions, approvals, goals, jobs, subagents, and plugin toggles use official
DSH Remote APIs. The extension never performs model requests or mutates native
session files.

### Upgrading to 0.4

The Wrapper can run against either existing Host version. Upgrading cc-remote
alone does not migrate native data. For automatic handoff, install matching
Desktop, Web and optional side chat packages. The installer picks the exact
Desktop version or uses 0.4.0-rc.2 for a fresh Web-only install. It ships
separate npm locks for 0.3.0-rc.4 and 0.4.0-rc.2. If the existing store cannot
be identified, confirm its version before setting up another service.

1. Stop writes from all clients and back up the entire native store, profiles,
   overlays and plugin configuration. Keep the matching binaries.
2. On a private copy, review old model IDs, model overrides and auxiliary model
   settings. The installer checks the 0.4 Web layers with
   `dsh --profile web --dump-config` in an isolated home and discards the output.
   This tests composition only. Start the target version against a disposable
   copy to validate plugins and models. Check search, history, scheduled tasks
   and handoff before moving production data.
3. Move both Hosts together. If a previous managed overlay differs, restore
   the previous handoff setup before registering the new pair. Keep the backup
   until acceptance. To roll back, stop both Hosts and restore the full backup
   with its original versions. An older binary may not read events written by 0.4.

## Desktop sharing

This optional mode targets DeepSeek Harness Desktop 0.4.0-rc.2 or [0.3.0-rc.4](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/apps/desktop/README.md)
and a Wrapper running as the same user on macOS. Desktop owns the Host.
cc-remote opens an independent API Peer on that Host. Both clients see the
same native turns and can submit prompts, steer, answer questions and stop work.
Closing the window while the app stays running keeps the Host available.
Quitting the app stops its Host and can interrupt running work.

1. Before switching, finish existing work on any separate Web Host using that
   profile. A running Host can retain idle sessions. Shut it down normally
   before opening those sessions from Desktop. Never delete a writer lock.
2. Create a private directory on the Wrapper machine with
   `mkdir -m 700 -p "$HOME/.cc-remote/dsh-desktop"`. Use one directory per
   profile. The socket's absolute path must fit in 103 bytes.
3. With Desktop closed, add the following entry to
   `$DSH_HOME/profiles/desktop/cordis.patch.yml` (default
   `~/.dsh/profiles/desktop/cordis.patch.yml`). Keep existing unrelated entries.
   Use actual absolute paths. Keep both integration files together at a
   stable location owned by the user. This plugin includes the metadata
   extension, so load it only once in this profile.

```yaml
- insert:
    - id: cc-remote-desktop
      name: /absolute/path/to/cc-remote/integrations/dsh/desktop-shared.mjs
      config:
        socket: /absolute/home/.cc-remote/dsh-desktop/host.sock
```

4. Open Desktop and run the read-only preflight from the Wrapper installation.
   It checks the metadata contract, native presets, models and session list
   without activating an Agent, sending a prompt or saving a login URL.

```sh
python -m cc_remote.wrapper.dsh_pair --desktop-socket "$HOME/.cc-remote/dsh-desktop/host.sock"
```

5. Set `CC_REMOTE_DSH_DESKTOP_SOCKET` to that same absolute socket path in
   the Wrapper service environment and restart the Wrapper when idle.
   This takes priority over `CC_REMOTE_DSH_CONNECTION_FILE`. To revert, let
   work finish, quit Desktop, remove the Desktop patch entry and unset the
   socket variable. Restore the Web Host, pair it and restart the Wrapper.

The plugin uses the [Web login provider](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/packages/host/authentication-token/README.md)
on the Host's own loopback listener. Treat access to the socket as owner
access. Keep it private and never forward it. The Wrapper checks the enclosing
directory, socket permissions and OS peer identity. Each new connection
obtains the current local address and token in memory, exchanges the token
for an API Cookie and verifies the Host version before use. The plugin
does not access the Electron IPC credential or model login.

While Desktop is unavailable, the Wrapper waits for that profile and leaves
the standalone Web pairing unused. When Desktop reopens, the Wrapper follows
the new port and restores open sessions from native history. Reconnecting
does not resend a prompt or stop, or guarantee that an interrupted model task
resumes. Reconcile uncertain outcomes in the native session before retrying.

### Automatic handoff

For the manual equivalent of [installer-managed handoff](#installer-managed-handoff),
use two local Hosts on the same pin (0.3.0-rc.4 or 0.4.0-rc.2) on macOS and one
Wrapper running under the same user. Desktop keeps its normal window and quit
behavior. The Wrapper does not launch, quit, update or patch the Desktop app.
A separate Web service must already be running to continue work after a quit.

1. Set up [Desktop sharing](#desktop-sharing) first. Use the same native session
   storage for both profiles. Check that their models, login, presets, workspace
   paths and tool permissions suit the same work. Each Host uses its own
   configuration. Test with disposable profiles before enabling this for real work.
2. Create a second private socket directory with
   `mkdir -p -m 700 "$HOME/.cc-remote/dsh-web"`. Keep all three integration
   files together. In the **Web profile only**, replace the cc-remote metadata
   entry with the following entry, using absolute paths. The Web plugin includes
   metadata. Keep the original Desktop sharing plugin in the Desktop profile.

```yaml
- insert:
    - id: cc-remote-web-handoff
      name: /absolute/path/to/cc-remote/integrations/dsh/web-handoff.mjs
      config:
        socket: /absolute/home/.cc-remote/dsh-web/host.sock
```

3. Start the independent service with that patch. Use loopback only. Both sockets
   grant access to their Host and must stay private. Verify the Web plugin
   without creating or activating any session.

```sh
dsh --profile web --patch /absolute/path/to/web-patch.yml --no-open
# In another shell, from the Wrapper installation
python -m cc_remote.wrapper.dsh_pair --handoff-socket "$HOME/.cc-remote/dsh-web/host.sock"
```

4. Set both values in the Wrapper service environment and restart it when idle.

```sh
CC_REMOTE_DSH_DESKTOP_SOCKET="$HOME/.cc-remote/dsh-desktop/host.sock"
CC_REMOTE_DSH_HANDOFF_SOCKET="$HOME/.cc-remote/dsh-web/host.sock"
```

Only the second socket opts into automatic handoff. The ordinary Web pairing
file is ignored in both Desktop modes. A missing or refused Desktop socket
allows takeover. A timeout, invalid credentials or a version mismatch does not.
The installer records the Host version with the socket pair. Registrations
created before this field existed refer to 0.3.0-rc.4. For manually configured
sockets the Wrapper pins the first verified version for its lifetime. If
the first check sees two different versions, both Hosts must agree before
handoff can start. Taking one Host offline cannot clear that conflict.
The Wrapper follows the same stored conversation on Web and resumes its Agent
on demand. A quit can interrupt an in-flight turn. Check the last result before
sending a new prompt. The Wrapper never automatically resends that prompt.

After Desktop reopens, the Wrapper returns each eligible conversation separately.
It waits for pending input, queued work, active subagents, attached terminals and
jobs to finish. The official app may report an occupied conversation meanwhile.
Only the Web plugin's own ordinary Agents can be released. Other plugins' Agents,
private side chats and subagents are outside this transfer. The Wrapper checks
the history cursor and destination Agent before enabling writes again. It never
removes writer locks. To return to Desktop-only sharing, let work finish, stop
the separate Web service normally, unset `CC_REMOTE_DSH_HANDOFF_SOCKET` and
restart the Wrapper when idle.

For the offline integration check use Node 24 and run
`python -m tests.dsh_native_handoff --installation /absolute/path/to/dsh-install`
from the source tree. This uses two isolated native Web processes and a scripted
model. One process exercises the Desktop socket plugin. The test does not need
an Electron window or access to an existing profile.

## Product behavior and boundaries

- DSH uses the current cc-remote Code page, composer, history, multi-question
  cards, collapsible question UI, Artifacts, file previews and background tasks.
  Its light default is the former Codex white/blue palette; the current Claude
  and Codex defaults are retained. Appearance overrides are separate per engine
  and light/dark mode.
- New sessions select native agent presets, models, reasoning and permissions.
  `/` commands use native dispatch; selecting a Skill inserts DSH's native
  `/skill-name` syntax. Controls and metadata follow the selected preset.
  Existing DSH sessions show their actual native preset beside the Code page
  title, using the catalog's display name. Missing state never falls back to
  the default preset or the new-chat selection.
- Idle history, search, previews and catalogs never create a model turn. Native
  cold history requires V4; old sessions that require migration are reported
  explicitly and must be migrated by the official client first.
- DSH shares the resident session pool with Claude and Codex. Capacity reclaims
  eligible idle contexts across engines while preserving focus, side chats,
  queued input, pending questions and active work. New DSH sessions check
  capacity before native creation; invalid cold metadata does not evict a
  healthy resident.
- Model request admission, steering and termination are native. The existing
  Wrapper queue owns deferred messages. Closing the page or reconnecting never
  answers a question or stops an Agent. Ambiguous writes are not retried; an
  unanswered interaction must be confirmed again by native event delivery.
  Session creation, persistent forks, native slash commands and goal actions keep durable,
  device-local intent receipts before native I/O. After a Wrapper restart, a
  known created session is restored without resubmitting its initial prompt.
  An unresolved receipt requires inspecting native state instead of repeating
  the mutation. Receipts contain request hashes and bounded results, not prompts
  or attachments, and must be retained with Wrapper private state. Native
  controls, goal actions and child stops are excluded from the browser reconnect
  outbox. Goal receipts bind the action, session, exact revision and requested
  values; completed retries return the saved outcome without activating an
  Agent or issuing another goal mutation. Settings and plugin changes also
  require a live connection and are never automatically resubmitted.
  Fork receipts bind the stable request ID to its parent and completed turn.
  A known child is recorded before history/catalog reads; retries resume only
  those reads or replay the completed response. A lost native fork result never
  authorizes another fork. Side-chat creation uses a separate receipt namespace.
- Native jobs expose output and explicit stop. Continuable child agents expose
  queue/steer/stop only while their owning parent is available. One-shot and
  unavailable descendants remain read-only. ZIP exports and process output are
  private bounded reads, not part of replayed chat history.
- Running children use the existing composer task dock. When a child returns
  after the parent's answer, the existing continuation row gains a clickable
  `代理返回` link. Returns during an active response do not split or fold the
  response, and ordinary background jobs do not gain agent-return links.
  Claude, Codex and DSH keep their own execution lifecycles. The parent
  continuation label requires actual subsequent parent output, not merely a
  child notification. Summary history retains the return metadata, and the
  local projection cache is rebuilt at schema 50.
- DSH child details use the shared process side panel, including child prompts,
  folded reasoning, tool results and final answers. Nested children can be
  opened and navigated back through the same panel. Reads validate the exact
  native ancestry and never follow, activate or resume a child. PTC calls use
  native root/parent call identities, retaining the original prompt owner if a
  steering message arrives while the tool is running.
- DSH session tools include workflows, execution trajectory, automation,
  presets, runtime settings, plugin packages and terminals. Workflow pages show
  recorded phases and child identities, and retain newer terminal outcomes when
  earlier pages load. They do not invent future phases or start missing agents.
  Automation reads the global native catalog and filters private side-chat
  involvement. Tasks target an existing session, a new session reused after
  its first execution, or a fresh session each time. New targets accept a project
  directory; reserved session IDs are never treated as existing sessions.
  Create/edit preserves native once/interval/daily/weekly/cron/RRULE timing.
  Pause/resume/delete/edit use the observed `updatedAt` revision; conflicts
  retain drafts. Run-now respects native admission and delivery floors. History
  shows the actual delivered-to session, never claiming task completion.
  On 0.4 the editor shows the Host's `schedule/deliveryLimits` minimum interval
  only for a fresh session on every delivery. The Host enforces the limit.
  Management mutations have durable intent receipts and never replay an unknown
  write after disconnect or Wrapper recovery. Conversational creation remains available. Preset creation stages a native
  conversational request for the user to review and send.
- Performance statistics use native turn/step records without activating an
  agent. The existing tools panel shows wall/model/tool durations, weighted
  cache hit rate, tokens, per-step rows and inner PTC calls. Overlapping tool
  intervals are counted once; missing measurements remain unknown. Earlier
  turns are paged and oversized detail is explicitly marked as truncated.
- Automation's overflow menu opens a centered confirmation for bulk cleanup.
  It reads the complete catalog, checks the observed eligible set again, then
  deletes only those confirmed identities with native `schedule/edit` revision
  checks. Newly ended tasks and private side-chat tasks cannot enter the batch.
  Ongoing tasks and conversation history remain intact. A conflict or uncertain
  write stops the remaining batch, reports the confirmed deletion count, and
  persists that result without automatically replaying partial cleanup.
- On 0.3.0-rc.4 and 0.4.0-rc.2, Session tools → Presets offers a session-specific switch
  only while the Host reports `agentPresetSelectable` and the session is idle.
  The Wrapper checks both facts again at submission. Choosing the default
  preset for future sessions remains a separate action.
  On 0.4 a running session can supply its current preset name through
  `agentPresets/label`. Idle sessions use the projection and preset list so
  opening the panel cannot start a cold agent. Missing presets are read-only.
- Questions respect the Host's configured tool mode. Blocking timeouts close
  the question on expiry. Timed asks can continue without a reply. Editing
  pauses the countdown through the native hold or foreground claim. Dismissing
  the timed sheet releases the viewer's claim. Only questions still marked
  `continued` and without a queued reply may receive a later answer. No
  approval can be granted by this route. The default question mode stays intact.
- Session tools → Workspace reorders registered directories. Adding the
  current directory is explicit. Future sessions in an exact, unique registered
  directory use its native workspace ID. On 0.4, choose a workspace explicitly
  when multiple projects have the same main directory. Schedule edits retain
  that ID. The 0.4 Host checks visible main directories with `workspace/checkResources`.
  The chooser marks unavailable roots and the Wrapper rechecks the destination
  before creating a session or scheduling a workspace target. If the probe times
  out, normal Host validation still applies.
  File lookup and watches stay within the session's working directory.
  Additional roots, remote execution Hosts and editing environments are outside
  this integration. Existing sessions stay put. Bulk
  archive revalidates the confirmed idle member set and requests each archive
  with `stopActivity: false`. It skips busy, queued, delegated and private
  sessions. A failure stops the batch and reports confirmed progress. Search
  uses the selected session's root and respects Git ignore rules. Watching a
  selected file reports changes without streaming its contents.
- Session tools → MCP connectors shows native connection state. On installations
  with the optional connectors bundle disabled, enablement is a separate
  machine-wide action. Add a trusted stdio command or HTTPS endpoint
  (HTTP is limited to loopback), or select local Codex and Claude Code entries
  to import. The Wrapper rechecks import digests and configuration revisions.
  Imported commands, environment, credentials and raw diagnostics stay on the
  device. The browser can probe, restart or enable/disable a selected server.
- These live views use bounded, per-browser subscriptions on the existing
  private DSH read channel. Unmounting releases a subscription. An abandoned
  browser lease expires after 50 seconds. Connection recovery resubscribes
  views without replaying mutations.
- Runtime settings expose only simple execution preferences from an allowlist
  of native namespaces. Writes use the observed native revision. Provider
  configuration and credential fields stay in DSH's native manager.
- Plugin inventory and enable/disable reflect native application receipts,
  including restart-required outcomes. Package install/remove uses the native
  package manager; a restart-required result never restarts DSH automatically.
  The plugin-source tab reads only native configured indexes, without inventing
  a default market. Updatable registry packages expose native compatible version
  choices, with prerelease/deprecation labels. Updates verify native metadata
  again, report failed/cancelled installation and restoration separately, and
  retain restart-required/overridden outcomes. Native diagnostics and registry
  credentials are not forwarded. Installation/update RPCs have a bounded ten
  minute timeout and no automatic retry. Official bundles stay installation-owned.
  Native plugin graph changes refresh the open catalog. Cancellation belongs
  to the initiating browser and session. Preflight cancellation prevents
  installation. After the native operation starts, DSH reports whether it can
  still be cancelled. A compatibility exception requires explicit risk
  acceptance for one package version and one exact runtime version. Revoking
  an exception restores native checks. Granting one never installs a package.
  Plugin sources can be added/removed with an observed-list revision, then
  searched and installed through native market APIs. The optional native market
  bundle must be enabled; no index URL is supplied by cc-remote. Installation
  resolves the selected source, version and compatibility again on the device.
  Rich Markdown details are loaded on expansion; raw HTML, local-resource links
  and automatic image fetching are disabled. Source and registry secrets stay
  local. Optional official-plugin recommendation cards use the native
  action-card projection and exact originating turn. Enable and conversation
  dismissal use native action receipts; reading or viewing a card cannot enable
  a plugin. Generated personalized-page hosting is not part of this adapter.
  External OAR subagents remain native-owned: their status and returned results
  are shown, without inventing a DSH child history or follow-up controls.
  Structured `ABORTED`/`ABORTED_BEFORE_DISPATCH` results render as cancelled.
  Native scheduler reminder inputs remain visible with a task receipt in both
  live and cold history; schedule-change notices stay hidden. Batched reminders
  share their native input/answer boundary. Consumed `tool-jobs` notices retain
  a compact source receipt, so autonomous replies show “DeepSeek 继续处理” after
  reload without creating a human prompt or a false child-agent link.
  On 0.3.0-rc.4 and 0.4.0-rc.2 the sidebar follows Host reading records. A focused browser
  acknowledges only a received turn and preserves explicit reminders while
  the session stays open. The optional session-auto-resume plugin supplies
  startup decisions and progress. Only the Host submits a continuation.
  Installing or enabling that plugin is an operator choice. Both streams
  share the local Host connection and exclude side chats and delegated sessions.
- In Session tools → Subagents the newer Host exposes the lead's Agent Team
  switch and read-only task board. Closing Team mode preserves children and
  existing tasks. Model changes apply to a verified, continuable direct child
  with a routable provider, model and supported effort. Old Hosts retain their
  existing subagent controls.
- Git-backed plugin indexes on the newer Host accept HTTPS or SSH repositories
  with an optional relative index path and branch or full commit SHA. Git
  authentication stays on the device. The legacy Host keeps direct HTTP(S)
  indexes only.
- Native `apply_patch` changes use the existing authoritative file-change pipeline;
  cc-remote does not enable optional tools or alter native permissions.
  No DSH Work mode, quota estimate, worktree
  migration, rollback or session deletion is synthesized. Unsupported actions
  are unavailable instead of silently falling back to Claude/Codex.
- The terminal is a lazily loaded xterm view of DSH's own PTY. Only explicit
  creation starts a shell; Ctrl+C interrupts the foreground command, while
  Close terminal ends the shell. Closing a panel,
  changing sessions or detaching the Wrapper only detaches the viewer. Each
  attachment belongs to one browser, native session and API Peer generation;
  keyboard input is ordered and pipelined within the native acknowledged input
  window, never stored in the recovery outbox or resent after an unknown result.
  Output is privately pushed over the existing control link, batched for xterm
  and bounded by browser render acknowledgements; there is no output polling.
  On Agent-owned terminals, user input takes control. Passive viewing, resize
  and terminal status reports do not. Hand-back is scoped to the current
  attachment and may require a second confirmation for a foreground program.
- DSH side chats require a 0.3.0-rc.4 or 0.4.0-rc.2 Host with the matching
  `@deepseek-ai/dsh-client-ui-sidechat` plugin enabled and active. The
  [official plugin](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.4/packages/experimental/client-ui-sidechat/README.zh.md)
  is opt-in. To enable it for an initialized Web profile, run
  `dsh plugin --profile web add @deepseek-ai/dsh-client-ui-sidechat@0.3.0-rc.4`
  for 0.3.0-rc.4, replacing the version with 0.4.0-rc.2 for that Host. Use an updated Wrapper and web client.
  Legacy Hosts and missing plugins leave the entry disabled.
- The menu opens the side panel. `/side`, `/btw`, Option+Command+S or
  Ctrl+Alt+S and the selection action open a new tab. Text supplied with
  the command or selected in the parent stays in the new draft. A completed
  side reply can be quoted back into the main draft without sending.
  The Host's `sidechat/fork` chooses the branch point even during a turn.
  The Wrapper stores owner, parent and the child cursor locally, and replays
  only the child's own steps. Closing a tab calls `sidechat/archiveUnused`.
  Unused tabs are archived by the Host. Used tabs remain private and can be
  reopened from the same parent's recent side chats. Hiding the panel keeps
  the tab open. No general session deletion endpoint is required.
- This adaptation uses existing protocol envelopes. Stage the selected DSH pin
  with this integration extension and Wrapper together. Pairing remains private,
  and an incompatible native version is refused. Back up the native home before
  activation; native persistence migration belongs to DSH. Installing this code
  alone does not upgrade or restart an existing DSH process.
- DSH 0.2.2 changes native defaults for read-before-write/external-modification
  checks and private-network WebFetch access. Existing explicit operator policy
  remains authoritative; cc-remote does not silently re-enable or disable those
  native policies. Full worktree/PR review UI remains out of scope.

## Verification

Unit tests: `pytest tests/test_dsh_*.py`. Frontend regression tests are included
in `npm --prefix web run test:reliability`. Desktop/mobile acceptance:
`cd web && npx playwright test -c playwright.dsh.config.ts`.

The explicit offline native probe uses an isolated installation and temporary
HOME/DSH_HOME, disables network model providers, and supplies a deterministic
model adapter. It starts and stops only its own temporary native process:

```sh
npm install --prefix /path/to/isolated/new @deepseek-ai/dsh@0.4.0-rc.2
npm install --prefix /path/to/isolated/previous @deepseek-ai/dsh@0.3.0-rc.4
npm install --prefix /path/to/isolated/old @deepseek-ai/dsh@0.2.2-rc.1
python -m tests.dsh_native --installation /path/to/isolated/new
python -m tests.dsh_native --installation /path/to/isolated/previous
python -m tests.dsh_native --installation /path/to/isolated/old
for name in old previous new; do
  python -m tests.dsh_native --installation "/path/to/isolated/$name" --compatibility-only
done
python -m tests.dsh_native --installation /path/to/isolated/new --recovery-only
python -m tests.dsh_native --installation /path/to/isolated/new --controls-only
python -m tests.dsh_native --installation /path/to/isolated/new --shared-only
python -m tests.dsh_native_handoff --installation /path/to/isolated/new
npm install --prefix /path/to/isolated/new @deepseek-ai/dsh-client-ui-sidechat@0.4.0-rc.2
python -m tests.dsh_native --installation /path/to/isolated/new --sidechat-only
```

**Known timing issue in 0.3.0-rc.4 and 0.4.0-rc.2.** Immediately pausing and clearing a newly
created Goal can leave its next turn blocked when a schedule delivers to the
same session. This was reproduced with direct Host calls and history reads
between Goal operations. The normal probe checks Goal lifecycle and schedule
delivery independently. Run the additional same-session check with
`--goal-schedule-only` on each pin before switching a service that uses both.
A schedule admission receipt alone does not confirm model execution.

The probe covers official authentication and API Peer lifetimes, cold catalogs,
streaming, native question/approval/multi-question reconnect, steering, queue
drain, interruption, file/image admission, Artifacts, jobs, delegated history,
plugin toggles, exact-revision goals, Plan commands and archive/unarchive. It
also reads management catalogs and completed child history and exercises native
PTY creation, resize, input, output, detach retention and explicit close. It also
exercises all three schedule destinations, repeated delivery and native revision
conflicts. A loopback npm fixture verifies real plugin installation, version
selection, update, and restoration after a deliberately broken package. No
provider credentials or arbitrary provider settings are used by the probe.
It must be run explicitly; ordinary pytest never calls a live model.
`--controls-only` runs the newer Host with an isolated home, a two-second
timed question fixture, a local stdio MCP server and a loopback plugin
registry. It exercises preset selection, workspace membership, sorting and
archive, file change delivery, connector import and control, plugin graph
events, cancellation during a package download, version exception grant
and revocation, Agent PTY takeover and return,
and a late answer after automatic continuation. No production profile or
provider credentials are used.

`--recovery-only` loads the optional recovery plugin into a temporary home,
interrupts a scripted turn, and starts a second Host in that home. It verifies
that a stale decision is rejected and a valid decision produces exactly one
native continuation with no duplicate human prompt.
`--product-only` runs the statistics, bulk cleanup, market/detail/update and
recommendation-card acceptance subset against the same isolated runtime.

The DSH mark in `web/src/assets/dsh-mark.svg` derives from the pinned upstream
`apps/web/public/favicon.svg`; it keeps the upstream geometry with a CSS mask
for light/dark legibility. Upstream's MIT license is retained at
[`integrations/dsh/LICENSE`](../integrations/dsh/LICENSE).
