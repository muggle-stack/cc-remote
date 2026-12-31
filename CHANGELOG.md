# Changelog

[中文](CHANGELOG_zh.md)

## Unreleased

- Use DSH 0.4 alongside supported 0.2 and 0.3 installations. Choose the correct workspace when directories overlap and jump to matching search results.
- Select a Gemini gateway account when starting a Code session, and filter sessions by account. Existing Gemini sessions stay with the default account.

Wire protocol v109 adds DSH workspace and search selectors and Gemini account selection. Update Relay and Web together, then upgrade the Wrapper and any separate Gemini service before enabling additional accounts.

## v6.0.26

- Open up to eight side chats per parent session and manage hidden tabs. Edit a draft during voice input and jump between questions without losing your place.
- Drop images and files into a new chat. Keep dropped files out of other side chats. Claude and Codex can reuse saved Code uploads after an interruption.
- Interact with self-contained HTML prototypes in file and Bridge previews, including one level of sandboxed `iframe srcdoc` content.

Wire protocol v108 is unchanged. See the [release notes](docs/releases/v6.0.26.md).

## v6.0.25

- Set device and browser cache budgets independently. Claude Code idle release is off by default. When enabled, Balanced waits 60 minutes, Low memory waits 15 minutes and High performance pauses release.
- Page through long sessions and agent activity faster. Reduce Gemini tool and history cache memory use. Keep events in order when resuming a released session. Fix Claude sessions that stayed busy after subagent messages.
- Search settings, hover to switch engines and group tool calls. Fix shaking when scrolling back to the bottom on iOS. Preserve rejected Codex input and show plan and Fable limits when Claude provides them.

Wire protocol v108. Update Relay and Web together before updating Wrappers. See the [release notes](docs/releases/v6.0.25.md).

## v6.0.24

- Reduce Wrapper memory use when opening long Claude sessions and restoring plans. Page through tool-heavy turns, recover repeated records and parallel results, and keep resumed agents in their original cards.
- Show public Codex reasoning summaries in live and saved activity when available. Fix Fast selection after a model change in side chats opened from large sessions.
- Sync reviewed background task warnings across browsers on the same Relay account. Clear unread indicators for visible replies when returning to idle DSH sessions.
- Keep the composer in place during mobile home screen app restoration and exclude closing Chinese quotes from bold links.

Wire protocol v106 is unchanged. See the [release notes](docs/releases/v6.0.24.md) for upgrade order and index rebuilding.

## v6.0.23

- Antigravity now defaults to compact activity. Progress, reasoning and tool calls appear in order, with the final reply below. DSH shows clearer file reads and cancellation status.
- Fix a mobile scroll jump when swiping up at the bottom of both the activity pane and the conversation.
- Preview complete HTML files up to 32 MiB in chat. Larger files offer a download.
- Refill the video buffer during playback and allow a short recovery after repeated stalls. Preview MOV files and prevent managed Caddy from cutting off long responses after 30 seconds.

Wire protocol v106 is unchanged. See the [release notes](docs/releases/v6.0.23.md) for upgrade order and proxy settings.

## v6.0.22

- Claude and Codex default to compact activity and respect existing preferences. Scroll long timelines independently, search questions and jump to the original exchange. DSH shows elapsed time and the divider above the steps.
- Follow Codex Desktop work in read-only mode. Keep drafts and focus during ownership checks and recover shared input after consecutive turns, queued messages and thread unloads.
- Open Codex side chats from evicted parents and draft while they open. A pulsing `btw` indicator marks active side chats on idle parents. Background and completion alerts follow notification settings.
- Distinguish failed tasks from undelivered notifications. Expanding and closing a finished task dismisses only its alert.
- Codex main chats in Code support resumable MOV uploads up to 512 MiB per file. Keep previews and existing chunked media uploads working on v104 devices.

Wire protocol v106 requires updating Relay and Web before Wrappers. Wrappers on v100, v102, v103, v104 and v105 can still chat during the upgrade. See the [full release notes](docs/releases/v6.0.22.md).

## v6.0.21

- Drag the desktop session sidebar to resize it. The browser remembers the width. Double-click the divider to reset it.
- Share sessions with DSH Desktop on macOS and optionally let a local Web Host take over when Desktop exits. Fix overlapping text in the DSH working indicator.
- Keep the draft and error visible when opening a side chat fails. DSH now explains the state of the optional side chat plugin.
- Upgrade Claude Agent SDK to 0.2.201 and adapt startup for isolated accounts. Claude Code 2.1.354 or later lists Opus 5.6 and Sonnet 5.6 when available to the account.
- Update DOMPurify to 3.5.2 and skip stale SVG preview requests after switching or closing images.

Relay, Wrapper and Web use product version 6.0.21 and wire protocol v104. If you run a separate Claude service, upgrade it with the Wrapper when sessions are idle. See the [full release notes](docs/releases/v6.0.21.md).

## v6.0.20

- Support DeepSeek Harness 0.3.0-rc.4 alongside 0.2.2-rc.1. Inspect activity by step, manage workspaces and plugins, answer timed questions and take control of agent terminals. Native side chats require the optional plugin.
- Prevent repeated Codex steps and false incomplete replies after reconnects. Omit all-zero audio samples from video previews and identify upstream audio input errors.
- Refresh Claude’s native context window after the first successful reply in a resumed session. Preserve the native compaction policy.
- Restore embedded SVG masks in HTML file previews and preserve page themes in the Bridge preview.

Relay, Wrapper and Web use product version 6.0.20 and wire protocol v104. See the [full release notes](docs/releases/v6.0.20.md).

## v6.0.19

- Review unconfirmed messages and attachments after refreshing an existing session. The Web client waits for you to decide whether to retry.
- Keep older local messages in order when session navigation fills in history.
- Remove superseded Codex answer fragments after a successful retry. Keep partial answers when an async question or progress update arrives.
- The Chrome extension checks that form edits in background tabs stick after focus leaves the field. It also reconnects after an extension update or reload if the connection was enabled.

Relay, Wrapper and Web use product version 6.0.19 and wire protocol v104. See the [full release notes](docs/releases/v6.0.19.md).

## v6.0.18

- Claude subagent cards refresh after the first response and on model changes. They show the model used and the reasoning effort when available. Fields with no confirmed value stay hidden.
- Follow links in an HTML table of contents inside the preview without reloading the page or losing its state.
- Fix a Wrapper reconnect failure when HTML page discovery stalls on file access.

Relay, Wrapper and Web use product version 6.0.18 and wire protocol v104. See the [full release notes](docs/releases/v6.0.18.md).

## v6.0.17

- Codex now prefers OpenAI Video Understanding when available. You can choose a tool for each video. **The plugin uploads the original video to OpenAI.** To keep the original on your device, ask Codex to use only local tools and skip the upload.
- Fix jumps to older messages when the keyboard opens and empty space after it closes in the iPhone Home Screen web app.
- Fix transient process errors after steering Codex, empty process sections on direct replies, and internal media instructions briefly appearing in chat.
- Fix video inspection when the tool cannot find an installed copy of FFmpeg. Recover duplicate local file links with an extra leading slash when the same reply contains a valid match.

Relay, Wrapper and Web use product version 6.0.17 and wire protocol v104. See the [full release notes](docs/releases/v6.0.17.md).

## v6.0.16

- Restore long Codex Desktop sessions after the Wrapper restarts by using the provider saved with the session.
- Show a failure message and a retry button when a Codex session cannot resume. Keep the draft available for retry.

Relay, Wrapper and Web use product version 6.0.16 and wire protocol v104. See the [full release notes](docs/releases/v6.0.16.md).

## v6.0.15

- Return to the same paragraph after selecting text or scrolling up and switching sessions. You can keep scrolling while history loads.
- Keep existing navigation marks available for jumps, pins and unpins during a history refresh. Retry temporary Claude history index failures automatically.
- Fix misplaced, duplicated or unavailable images in Claude history after context compaction.
- Keep the original progress section and timer when Codex receives a background result before answering in the same turn.

Relay, Wrapper and Web use product version 6.0.15 and wire protocol v104. See the [full release notes](docs/releases/v6.0.15.md).

## v6.0.14

- Use the release installer to set up a server, pair a computer or try cc-remote locally. The update window explains when a device needs a manual upgrade and keeps the server update available.
- Child agent cards show each child's recorded model and reasoning effort. Large Codex histories load in batches. Codex counts queued and running tasks separately from results awaiting delivery.
- Stop an individual Claude background agent without interrupting the main conversation. Late progress no longer creates an unfinished reply.
- Restore the navigation rail on the first swipe when a session has a matching cache. Fix a process detail error during Codex context compaction after a background task completes.

Relay, Wrapper, and the bundled Web client use product version 6.0.14 and wire protocol v104. The Relay still supports chat with v100, v102 and v103 Wrappers. See the [full release notes](docs/releases/v6.0.14.md).

## v6.0.13

- When Claude finishes a reply while child tasks are still running, the header shows background activity and the session list shows the task count. You can keep typing. Completion notifications and unread badges wait for a final reply after the tasks finish.
- Send `/compact` while the main conversation is idle and Claude still has background work. The composer shows a single queued request that you can inspect or cancel. Compression starts automatically after the tasks and any follow-up response finish. If the request cannot be queued, the app explains why.

Relay, Wrapper, and the bundled Web client use product version 6.0.13 and wire protocol v103. See the [full release notes](docs/releases/v6.0.13.md).

## v6.0.12

The v6.0.12 tag did not produce a public release. The changes below ship in v6.0.13.

- Select message text to quote it in the current conversation or a side chat. Expand long quotes to read them in full. Existing drafts and attachments stay in place, and the quote is sent only when you submit the message.
- Track video downloads on iPhone and iPad with byte counts, average speed and progress when the file size is known. Cancel a transfer or retry after a failure. While the player stays open, you can reopen the share sheet without downloading the file again.
- Keep your reading position when older messages and the navigation rail arrive after you start scrolling. Reduce jumps during iOS momentum scrolling and when returning to the bottom. Expanded process sections stay open when you return to the latest message.
- Open process details for older messages that appear only in the navigation archive. Keep Codex task receipts and answers in order and preserve the full reply when expanding details. Fix a false missing-detail warning after steering during context compaction.
- Remove redundant image load prompts, retain audio and video playback metadata in history, recover file-only Codex messages and hide video frames extracted for the model.
- Reuse validated history and navigation snapshots when reopening Codex sessions. Keep reconnect replay off the session command queue, and prevent copied task notices from repeatedly triggering recovery in Claude forks.

Relay, Wrapper, and the bundled Web client use product version 6.0.12 and wire
protocol v103. See the bilingual [release notes](docs/releases/v6.0.12.md).

## v6.0.11

- Enable Conversation Navigator in Appearance to jump from the left rail to earlier questions and answers. Older history prefetches while you scroll. The view keeps its reading position while loading missing turns, and archived Codex and DSH turns retain their available image and file links. Codex Goal objectives also appear in the navigator.
- Reopen a session with its saved model, reasoning effort, permissions, and context readout visible while the current settings sync. Scroll wide Markdown tables horizontally and reach newly opened side chats even when their tabs are offscreen.
- Edit side-chat messages in the composer. Embedded HTML previews preserve page attributes and supported nested CSS.
- Keep Claude messages and attachments queued when fork recovery defers a send.
- Keep dismissed Codex async questions dismissed across devices and sign-ins. Use the catalog's current transcript when a session has multiple continuations, reconcile stale running states, and keep history readable when the workspace is unavailable.
- Fix a race during Relay WebSocket disconnect cleanup.

Relay, Wrapper, and the bundled Web client use product version 6.0.11 and wire
protocol v103. See the bilingual [release notes](docs/releases/v6.0.11.md).

## v6.0.10 (withdrawn)

- Prefetch older history as you approach the top and keep the current reading
  position steady when earlier messages arrive.
- Load the conversation navigator's question-and-answer index in advance. Select
  a mark to open its history page directly, even for early turns in long sessions.
- Allow the navigator to use paged history with older Relay or Wrapper versions.

Relay, Wrapper, and the bundled Web client use product version 6.0.10 and wire
protocol v103. See the bilingual [release notes](docs/releases/v6.0.10.md).

## v6.0.9 (withdrawn)

- Open the conversation navigator from Appearance to jump to earlier turns.
  The feature starts off. On phones, the rail fades in while scrolling, and
  tapping a mark opens an excerpt with jump and pin actions.
- Edit side-chat messages in the composer and send the revised message when ready.
- Preserve document attributes and supported nested CSS in embedded HTML previews.
- Reconcile stale Codex turns that still appear to be running. Keep history
  readable when a workspace is unavailable, and resume when it returns or
  move the session to a new directory explicitly.
- Preserve WebSocket disconnect cleanup when the Relay session expiry task is stopping.

Relay, Wrapper, and the bundled Web client use product version 6.0.9 and wire
protocol v103. See the bilingual [release notes](docs/releases/v6.0.9.md).

## v6.0.8

- Open sessions active in the past seven days from Recent in the Claude,
  Codex, Gemini, and DSH sidebars. Recent starts collapsed and scrolls
  independently when expanded, leaving room for project sessions on short screens.
- Render prices such as `$500` as text in Markdown chat and document previews.

Relay, Wrapper, and the bundled Web client use product version 6.0.8 and wire
protocol v103. See the bilingual [release notes](docs/releases/v6.0.8.md).

## v6.0.7

- Keep the reading position or bottom follow when switching back to a cached
  session. Load expanded turn details after the destination Wrapper reconnects.
- Reduce stutter when opening and closing the mobile session sidebar during
  a streaming response.
- Choose a connected device in Code Artifacts to preview delivered files.
  The session device is selected by default.

Relay, Wrapper, and the bundled Web client use product version 6.0.7 and wire
protocol v103. See the bilingual [release notes](docs/releases/v6.0.7.md).

## v6.0.6

- Show the remaining weekly Fable quota and its reset time in Claude when the
  SDK reports them.
- Remember the last harness and workspace for each device. Switching back
  restores the previous session and shows its cached content while it syncs.

Relay, Wrapper, and the bundled Web client use product version 6.0.6 and wire
protocol v103. See the bilingual [release notes](docs/releases/v6.0.6.md).

## v6.0.5

- Check the existing WebSocket when the mobile client returns to the foreground
  and keep it if data can still arrive.
- Reconnect a dropped connection with a direct handshake, then recover missed
  output. Repeated failures use backoff and expired sessions prompt for login.

Relay, Wrapper, and the bundled Web client use product version 6.0.5 and wire
protocol v103. See the bilingual [release notes](docs/releases/v6.0.5.md).

## v6.0.4

- Upload audio and up to 512 MiB of video from Codex Code chat. Resume an
  interrupted upload and play the original from chat or Artifacts.
- Send audio to models that advertise native audio input. Give Codex an
  opening sample of an attached video and let it inspect later time ranges.
- Accept the Persistent reasoning option and restore Codex conversation
  revert with the current App Server.
- Advance the source to wire protocol v103. The Relay can still bridge v100
  and v102 Wrapper chat during a staged upgrade.

Relay, Wrapper, and the bundled Web client use product version 6.0.4 and wire
protocol v103. See the bilingual [release notes](docs/releases/v6.0.4.md).

## v6.0.3

- Save pinned Q&A per account on the Relay, so pins are available across
  sessions and browsers after signing back in. Open the source from the
  same harness.
- Keep the mobile transcript at the live tail when opening or closing the
  session drawer. Show the completed Gemini turn's duration on its final
  process group when timing is available.
- Let v100 Wrappers continue chatting through a v102 Relay during staged
  upgrades while active sessions finish.
- Scope retention checks to dependencies of old releases eligible for
  cleanup, and rotate managed macOS Wrapper logs.

Relay, Wrapper, and the bundled Web client use product version 6.0.3 and wire
protocol v102. See the bilingual [release notes](docs/releases/v6.0.3.md).

## v6.0.2

- Apply Claude reasoning-effort changes to the running session when the CLI
  confirms them, and recognize the level a restarted session already uses.
  If the change requires a restart, the queue shows when it is waiting for
  Claude background tasks and clears the reason when it can resume.
- Choose a connected device you can access from the title of a Code file
  preview. The chat device is selected by default. Downloads, embedded
  images, and video playback follow the selected device.
- Open ASCII and binary STL models from chat links and Artifacts. Models
  above the preview limits remain available as original downloads.
- Use the Chrome browser extension with the Linux Wrapper. Browser reads
  that cannot find a requested section now suggest how to inspect the page
  and locate controls by name.

Relay, Wrapper, and the bundled Web client use product version 6.0.2 and wire
protocol v102. See the bilingual [release notes](docs/releases/v6.0.2.md).

## v6.0.1

- Keep Gemini selectable during device setup. Show installation guidance for
  missing Claude, Codex, and Gemini CLIs, and show DSH pairing guidance once.
- Keep streamed Claude replies in place while classifying process narration.
- Keep Gemini replies and process groups in source order, including in
  paged history. Add a thin divider after a reply that precedes a process
  group. Collapse automatically expanded details at turn completion and
  during confirmed waits for background subagents.

Relay, Wrapper, and the bundled Web client use product version 6.0.1 and wire
protocol v100. See the bilingual [release notes](docs/releases/v6.0.1.md).

## v6.0.0

- Add Gemini Code sessions through Antigravity CLI and ACP, with native model,
  permission and command discovery.
- Show Gemini account quota and the subscription tier, restore original history
  timestamps, and refine the reply footer and new session button.
- On macOS, optionally enable the background Chrome and Computer Use MCP tools.
- Page older history without a sudden scroll jump. Restore Codex history pages
  that contain background callbacks and load Markdown preview images on demand.
- Preserve HTML preview styling and add result thumbnails, retain live output
  and Codex composer controls when switching sessions, and add optional snow.

Relay, Wrapper, and the bundled Web client use product version 6.0.0 and wire
protocol v100. See the bilingual [release notes](docs/releases/v6.0.0.md).

## v5.3.63

Add pinned Q&A and keep pins through reauthentication. Improve Claude and
Codex message delivery, steering, and history restoration. Fix Claude background
agent details and clear quota notices when the same agent resumes. Wire protocol v98.

See the bilingual [release notes](docs/releases/v5.3.63.md).

## v5.3.62

Device updates can proceed when an accepted Codex side-chat callback has
an unconfirmed outcome and its temporary thread is inactive. The update
window shows what is holding up installation. Wire protocol v98.

See the bilingual [release notes](docs/releases/v5.3.62.md).

## v5.3.61

Codex shows its working indicator while reconnecting to a running session
and restoring its current turn. Bold URLs followed by a full-width opening
parenthesis render with the parenthetical text outside the link. Wire protocol v98.

See the bilingual [release notes](docs/releases/v5.3.61.md).

## v5.3.60

Codex Shared opens the updated macOS Codex App on the selected account's
shared daemon. Codex browser completions appear as finished activities in
live and restored chat. Codex side chats show their own background tasks,
including launch parameters and completion status. Wire protocol v98.

See the bilingual [release notes](docs/releases/v5.3.60.md).

## v5.3.59

Chat previews open local file links when an angle-bracket destination has
extra spaces before its absolute path. This also applies to saved replies,
and preserves spaces that belong to filenames. Wire protocol v98.

See the bilingual [release notes](docs/releases/v5.3.59.md).

## v5.3.58

Direct Codex sends reach the original thread when a background task receipt
wins the race. CC Remote uses the active receipt turn or starts a new turn
once app-server confirms the thread is idle. Wire protocol v98.

See the bilingual [release notes](docs/releases/v5.3.58.md).

## v5.3.57

Codex background task receipts retry when the server confirms a temporary
non-admission. The worker can recover a lost acknowledgment by matching the
receipt in the original thread and tracking its existing turn. Wire protocol v98.

See the bilingual [release notes](docs/releases/v5.3.57.md).

## v5.3.56

Codex background task counts update when the session finishes handling their
callbacks. Tasks that are still running stay visible. Wire protocol v98.

See the bilingual [release notes](docs/releases/v5.3.56.md).

## v5.3.55

Bridge previews display authorized local images assigned by page scripts. Image
completion follows the browser once the file is transferred, and failed reads
show the resource path. Wire protocol v98.

See the bilingual [release notes](docs/releases/v5.3.55.md).

## v5.3.54

HTML previews fit narrow panels and retain zoom across refreshes. File previews
add PDF zoom and text search, improve mobile slide navigation, and support
DOCX, WebM video, more image formats, and paged spreadsheets. Long CSV and TSV
cells are shortened for display while the rest of the table remains visible.
Original downloads preserve the file bytes. Wire protocol v98.

See the bilingual [release notes](docs/releases/v5.3.54.md).

## v5.3.53

Expand a Codex background task to see its launch command and arguments, working directory, and timeout. Task details load from the current account and session, and the preview masks common credentials in command arguments and shell headers. Wire protocol v97.

See the bilingual [release notes](docs/releases/v5.3.53.md).

## v5.3.52

Disable deletion while a session is active and show why a fork or an unavailable Codex daemon blocks deletion. Preserve drafts when deletion fails. The sidebar refreshes automatically after archive, restore, or permanent deletion in Codex App. Wire protocol v97.

See the bilingual [release notes](docs/releases/v5.3.52.md).

## v5.3.51

Desktop dictation starts and stops with clicks. Touch clients show recording status with haptics on supported Android browsers and HarmonyOS. The HarmonyOS app adds microphone permission for the configured chat. Wire protocol v97.

See the bilingual [release notes](docs/releases/v5.3.51.md).

## v5.3.50

Add opt-in live dictation and streamed reply narration to Web/PWA. Relay configuration keeps voice controls hidden until a Doubao Voice project key is set. Wire protocol v97.

See the bilingual [release notes](docs/releases/v5.3.50.md).

## v5.3.49

The Claude quota panel shows the current account's saved subscription plan while active quota queries are off. Wire protocol v97.

See the bilingual [release notes](docs/releases/v5.3.49.md).

## v5.3.48

Restores the in-app upgrade path for older Wrappers using Claude Agent SDK 0.2.174. This compatibility release uses SDK 0.2.174 and wire protocol v97.

- Devices using the 0.2.174 SDK can install this release and adopt the new migration flow.
- When a later update changes the SDK, the installer waits for active work, switches the managed Claude service with the Wrapper, and rolls back both on failure. Idle resident sessions can pass upgrade admission.
- Regression coverage checks idle Claude, Codex and DSH sessions, Claude migration and release package contents.

See the bilingual [release notes](docs/releases/v5.3.48.md).

## v5.3.47

Inspect workspace files in the background and improve account display and Claude plan approval. Wire protocol v97 and Claude Agent SDK 0.2.184.

- Add background document and image inspection for Claude Code and Codex, with range previews and cell data for spreadsheets.
- Show verified Claude plans and Fable usage. Fix Codex subscription labels and explain known status diagnostics.
- Apply the selected Claude plan permission mode to the current session and simplify both model pickers.

See the bilingual [release notes](docs/releases/v5.3.47.md).

## v5.3.46

Keep Codex model controls with each thread's provider and disable both subagent generations in Work. Wire protocol v97 and Claude Agent SDK 0.2.174.

- Disable both native Codex subagent generations in Work mode.
- Scope model catalogs, reasoning levels and speed validation to the original provider when restoring or forking a thread.
- Keep Web and TUI catalog responses separate by account and session, including failed refreshes.

See the bilingual [release notes](docs/releases/v5.3.46.md).

## v5.3.45

Add browser-rendered PPTX previews with mobile continuous reading. Wire protocol v96 and Claude Agent SDK 0.2.174.

- Browse slides with navigation, thumbnails, zoom and original-file downloads.
- Use rounded cards and controls with an anchored zoom menu on mobile and desktop.
- Render in an isolated browser frame, validate package limits and release resources when closing previews.

See the bilingual [release notes](docs/releases/v5.3.45.md).

## v5.3.44

Align Codex and Claude context controls and confirm native context settings. Wire protocol v95 and Claude Agent SDK 0.2.174.

- Confirm shared Codex context preferences from fresh native runtime records, including restoring defaults.
- Show read-only usage details from the context ring and open settings with bare `/autocompact`.
- Display Claude model window limits separately from the configured window and effective compaction threshold.
- Reject oversized Claude settings in the UI and before saving, launching or applying them.

See the bilingual [release notes](docs/releases/v5.3.44.md).

## v5.3.43

Use official Codex model and reasoning metadata. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Display native model names, descriptions, ordering and reasoning capabilities.
- Remove static Codex model lists and local effort rankings, and follow native defaults for stale choices.
- Let Codex side chats inherit official fork settings.
- Preserve account-scoped catalogs through failed reads, provide retry controls and clear removed defaults after successful refreshes.

See the bilingual [release notes](docs/releases/v5.3.43.md).

## v5.3.42

Revert the recent iOS chat keyboard layout changes after a page-displacement regression. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Restore the v5.3.39 mobile viewport positioning and chat composer spacing.
- Remove document-scroll compensation and cover repeated panning without accumulated offsets.
- Preserve DSH terminal single-step history gestures, scrolling, selection, clipboard controls and keyboard toggling.

See the bilingual [release notes](docs/releases/v5.3.42.md).

## v5.3.41

Fix DSH terminal command history navigation and iOS chat keyboard positioning. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Send one arrow key per held terminal gesture, including when the finger remains down or changes direction.
- Remove repeat-speed feedback while preserving scrolling, selection, clipboard controls and double-tap Tab.
- Account for iOS document panning so the chat composer remains aligned with the visible area above the keyboard.
- Cover gesture jitter, repeated viewport offsets, Chinese input and keyboard dismissal with browser regressions.

See the bilingual [release notes](docs/releases/v5.3.41.md).

## v5.3.40

Improve DSH mobile terminal gestures and keyboard handling. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Scroll output directly, hold and drag for arrow keys with three repeat speeds, and double-tap for Tab.
- Select text with a stationary long press and drag selection handles using the terminal's actual coordinates.
- Add a horizontally scrollable shortcut row and an explicit keyboard toggle, preserving dismissal across terminal activity.
- Retain desktop trackpad scrolling, mouse selection and full-screen terminal input.
- Reduce keyboard-open chat composer spacing and cover selection, focus and layout regressions on desktop, WebKit and Android.

See the bilingual [release notes](docs/releases/v5.3.40.md).

## v5.3.39

Adapt DSH terminal controls to small phones and desktop panels. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Keep copy, paste, Ctrl+C and the overflow menu on a single row with 44px-high buttons.
- Show reconnect directly in wider panels and keep terminal termination in the overflow menu.
- Move connection status beside the shell selector and remove the duplicate footer to give terminal output more space.
- Preserve input focus during interruption, keep controls visible above the mobile keyboard and maintain menu focus when the panel width changes.
- Add small-screen, panel-width and keyboard-layout coverage alongside terminal clipboard, scrolling and reconnect regressions.

See the bilingual [release notes](docs/releases/v5.3.39.md).

## v5.3.38

Fix Claude side-chat compaction status and add mobile DSH terminal controls. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Clear completed compaction indicators when Claude continues through a side-chat input or an intermediate response boundary.
- Keep compaction state associated with its native response so concurrent background tasks retain independent status.
- Swipe up at an idle terminal prompt to recall command history, and hold a blank area before swiping right to accept shell suggestions.
- Support long-press text selection and add copy and paste controls, including a text sheet when browser clipboard access is unavailable.
- Preserve terminal scrolling and selection during active commands and release gesture and clipboard state when the terminal closes or reconnects.

See the bilingual [release notes](docs/releases/v5.3.38.md).

## v5.3.37

Restore Linux deferred cleanup and refine systemd service dependency inspection. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Generate a valid scalar WorkingDirectory for the retention service, including spaces and special characters.
- Validate generated systemd units before reloading the manager and confirm that the cleanup timer is active.
- Parse service descriptions, documentation and calendar expressions in their sections, while retaining dependency checks for environment variables with matching names.
- Add regression coverage for runtime dependency protection and native systemd unit validation.

See the bilingual [release notes](docs/releases/v5.3.37.md).

## v5.3.36

Unify server and device upgrades, refine Claude model fallback dialogs and restore Codex historical image previews. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Upgrade the server and current device from one action, with durable progress and recovery across page closure, service restarts and device reconnection.
- Preserve access to server-only updates for offline or unsupported devices and allow cancellation of a queued device update while its shared server upgrade continues.
- Refresh installation capabilities after administrator authentication, support mixed installation methods and fall back to the release redirect when GitHub's anonymous API is rate limited.
- Align Claude model fallback dialogs with ordinary question cards and remove duplicate fallback notices from the transcript.
- Restore images returned by Codex batch tools in completed history, cached details and long-turn pages. Load original image bytes on demand through the existing authenticated image route.

See the bilingual [release notes](docs/releases/v5.3.36.md).

## v5.3.35

Improve side-panel continuity and DSH terminal interaction, and reduce Python test overhead. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Preserve mounted side chats, file previews and videos across harness switches, including drafts, reading positions and playback progress.
- Release panel resources on explicit close, device changes and content invalidation, with a bounded number of retained panels.
- Pause hidden media, automatic reads and popup interaction, and route concurrent panel replies by session and request identity.
- Preserve fine Mac trackpad scrolling in the DSH terminal and batch pending keystrokes and output to reduce interaction delays.
- Consolidate test execution items while retaining parameter coverage, and remove unnecessary waits from simulated network retries and test-server shutdown.

See the bilingual [release notes](docs/releases/v5.3.35.md).

## v5.3.34

Fix updates that remain blocked after Codex sessions become idle and allow more time for Wrapper restart recovery. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Retire pending Codex input identities when the matching record is already durable, including repeated confirmations and history backfill.
- Reconcile previously accepted identity proofs after turn ownership is released, preserving pending records on persistence failure or identity mismatch.
- Allow up to 120 seconds for the Wrapper control connection to recover before activation, with cancellation and timeout checks.

See the bilingual [release notes](docs/releases/v5.3.34.md).

## v5.3.33

Fix Claude process-detail loading and incomplete Codex replies. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Preserve the original Claude turn identity on every detail page, including compacted history without an explicit user marker.
- Reconcile complete Codex replies with streamed text and settled history, while preserving process details and rejecting stale turn updates.
- Preserve replacement boundaries when compacting replayed text, preventing partial and complete replies from being concatenated after reconnect.

See the bilingual [release notes](docs/releases/v5.3.33.md).

## v5.3.32

Recover deferred deployment cleanup and improve Codex's initial session-list response. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Retry deferred cleanup through installation-scoped systemd timers and macOS LaunchAgents, with fresh dependency and service checks.
- Track new deployment staging by activation generation and directory identity, and retire it after verified acceptance.
- Rebuild disappearing runtime service inputs and validate installer-generated service definitions against exact templates.
- Support administrator-authorized, bounded macOS system plist reads through `cc-remote cleanup --authorize-system-scan`.
- Show specific cleanup reasons and refresh completed update receipts when maintenance finishes.
- Return indexed Codex sessions before background native catalog reconciliation, preserving concurrent-read ordering and failed-profile caches.

See the bilingual [release notes](docs/releases/v5.3.32.md).

## v5.3.31

Fix timezone environment parsing that could defer old deployment cleanup after a successful upgrade. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Accept geographic and POSIX timezone values in systemd and launchd service environments.
- Track TZDIR, timezone files, zoneinfo aliases and posixrules as retention dependencies.
- Recheck timezone dependencies during cleanup and restore quarantined generations when a new reference appears.
- Require explicit inventories for unresolved timezone directories and inherited timezone settings.

See the bilingual [release notes](docs/releases/v5.3.31.md).

## v5.3.30

Fix device selection and live reading restoration, and improve Codex question submission. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Bind chat connections to the authorized selected device, including Default while offline.
- Restore paused live reading across Claude, Codex and DSH switches with current tools, processing status and working marks.
- Wait for bookmarked message rows to mount and retain saved history windows when a live row is evicted.
- Close Codex question dialogs immediately after submission while retaining delivery confirmation and failed-answer drafts.
- Clear the selected option when the custom answer gains focus.

See the bilingual [release notes](docs/releases/v5.3.30.md).

## v5.3.29

Unify Codex asynchronous questions and connect live question notifications. Wire protocol v94 and Claude Agent SDK 0.2.174.

- Use the shared rounded question dialog with the Codex icon and heading across desktop and mobile.
- Support per-question dismissal, postponement, independent drafts and navigation, with the question disclosure retained in submitted replies.
- Include loaded history pages alongside live questions and reconcile answers received from other clients.
- Keep page updates available after empty or externally answered drafts and restore keyboard access to unselected options.
- Deliver live asynchronous-question notifications through Web Push and Harmony Push with device-scoped privacy and deduplication.

See the bilingual [release notes](docs/releases/v5.3.29.md).

## v5.3.28

Improve managed upgrades and interrupted-download recovery. Wire protocol v93 and Claude Agent SDK 0.2.174.

- Upgrade newer releases across chat-protocol versions through the independent maintenance channel, with durable offline device requests.
- Resume interrupted downloads, verify complete archives and reuse bounded download caches across retries.
- Retire abandoned extraction directories and settle downloads whose OS jobs have ended, preserving usable cached bytes for retries.
- Preserve cancellation intent through status polling, timeouts and reconnects, with desktop and mobile waiting states.

See the bilingual [release notes](docs/releases/v5.3.28.md), including the one-time transition for older updaters.

## v5.3.27

Improve device restoration, notification navigation and Claude model-fallback interaction. Wire protocol v93 and Claude Agent SDK 0.2.174.

- Restore device-scoped session views immediately when switching devices and center generated-image loading text.
- Revalidate notification targets after transient connection failures and deduplicate repeated notification clicks.
- Add native Claude model-fallback confirmation with collapsible pending requests, account-scoped automatic-switch opt-in, and live model recovery.

See the bilingual [release notes](docs/releases/v5.3.27.md), including the coordinated protocol and Claude session-service upgrade requirements.

## v5.3.26

Improve deployment storage retention and multi-device history and notifications. Wire protocol v90 and Claude Agent SDK 0.2.174.

- Reclaim incomplete Wrapper environments after failed or interrupted staging and retire verified obsolete deployment generations.
- Use immutable-release Wrapper entrypoints and protect live processes, services, native account configuration and symlink dependencies during cleanup.
- Support owner-aware administrator cleanup and show deferred retention in the update UI.
- Retain device-scoped history projections and pagination caches when switching devices. Legacy unscoped browser caches rebuild once.
- Keep Web Push and Harmony subscriptions bound to every authorized device for background completion and question notifications, with atomic updates and scoped revocation.

See the bilingual [release notes](docs/releases/v5.3.26.md).

## v5.3.25

Improve Claude history recovery and native question interactions across harnesses. Wire protocol v90 and Claude Agent SDK 0.2.174.

- Recover canonical Claude history after Wrapper restarts and rebuild browser caches containing stale incomplete replies or internal task notifications.
- Group asynchronous progress notices with the working process and preserve final-answer completion boundaries.
- Retain question input, selections, page and reading position when switching harnesses, and retire drafts after successful answers.
- Use DSH headings for its native questions and close pointer-opened harness menus with Escape while restoring focus.

See the bilingual [release notes](docs/releases/v5.3.25.md).

## v5.3.24

Match session selection to the device center's soft left-edge glow. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Use subtle backgrounds and borders in compact and comfortable session lists, following each engine's theme colors.
- Preserve card geometry, account labels, session status and menu interactions; the glow does not intercept clicks.

See the bilingual [release notes](docs/releases/v5.3.24.md).

## v5.3.23

Update the server independently of the selected chat device. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Separate server and device update permissions, progress and pending requests across reloads and device changes.
- Add an explicitly authorized server maintenance endpoint for full-scope browser logins, without requiring SSH access on each Wrapper.
- Reuse durable OS jobs and installation recovery, preserving device admission checks and authorization boundaries.

See the bilingual [release notes](docs/releases/v5.3.23.md).

## v5.3.22

Keep mobile terminal status close to its header button. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Open terminal status beneath its trigger on phones as well as desktops, with viewport edge bounds and internal scrolling on short screens.
- Cover narrow phones, landscape and desktop layouts for both Claude and Codex, including header stability after reload.
- Correct an obsolete keyboard-layout assertion and isolate the presentation-state test runner so reliability failures report and exit instead of hanging.

See the bilingual [release notes](docs/releases/v5.3.22.md).

## v5.3.21

Unify Web panel controls and keep session status indicators stable during loading. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Use consistent icon-only refresh and close buttons, with loading feedback and keyboard-accessible row menus.
- Refine device pairing commands, copy and expiry feedback, and highlight the current device along its left edge.
- Add artifact type filters and file metadata, and simplify file browsing, terminal status, previews and usage activity.
- Use compact, fixed-width Chinese idle/running labels with the running indicator; reserve the terminal icon's space during session restoration to prevent header jumps after refresh.

See the bilingual [release notes](docs/releases/v5.3.21.md).

## v5.3.20

Recover interrupted in-app updates without stranding healthy sessions, and repair long-running conversation history. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Share original-transaction recovery between CLI and UI updates after lost connections, installer termination or startup failure, restoring matching configuration and private state when needed.
- Fix previous-release health checks, same-release reinstall recovery and retries replacing unfinished receipts; release session admission after confirmed recovery.
- Bound retries for transient network failures, distinguish TLS, certificate, authentication and protocol errors, and preserve new-chat drafts across authentication reconnects.
- Fix repeated opening text and missing human messages during Codex background/history merging, one-row history hydration, and Claude tool-first identity/question recovery.

See the bilingual [release notes](docs/releases/v5.3.20.md).

## v5.3.19

Recover in-app updates after a lost submission acknowledgement instead of leaving the dialog stuck confirming the previous request. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Look up the original request, including historical receipts, without starting an installer; restore progress or offer an explicit retry when no record is found.
- Reuse the same request identity on retries and reloads, preserving submission errors and ignoring stale or mismatched responses.
- Distinguish an unconfirmed request from an update that has not started, with a same-request retry fallback for older devices.

See the bilingual [release notes](docs/releases/v5.3.19.md).

## v5.3.18

Allow in-app updates while independently owned, recoverable tasks continue running. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Verify independent Claude service ownership, exact recovery records for shared Codex turns, and connected DSH native tasks instead of waiting for every session to become idle.
- Continue waiting for Wrapper-owned queues, private tasks, in-flight operations, temporary attachments, pending Codex/DSH questions and activity whose ownership cannot be confirmed.
- Defer automatic Claude compaction during installation and clarify the update dialog's waiting state.

See the bilingual [release notes](docs/releases/v5.3.18.md).

## v5.3.17

Fix session recovery after updates and consolidate global warnings in the header. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Replay background and historical reads without switching sessions; require a known engine and Work/Code route for recovery.
- Restore the focused session before replaying live file diffs, previews and other reads that require a resident context.
- Move global warnings, conversation notices, version differences and prolonged DSH connection errors into the header status entry, retaining details and update actions.

See the bilingual [release notes](docs/releases/v5.3.17.md).

## v5.3.16

Fix session recovery during application updates and simplify the update dialog. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Show maintenance progress instead of a generic failure when signing in during an update; recover the currently viewed session after readiness is confirmed.
- Preserve drafts, attachments and rejected messages for manual retry while keeping history readable.
- Check automatically when the update dialog opens, show concise release highlights with expandable details, and remove manual check controls and backup notices.
- Replace native mobile tap overlays with themed feedback while retaining keyboard focus.

See the bilingual [release notes](docs/releases/v5.3.16.md).

## v5.3.15

Add administrator-enabled in-app updates and fix Claude continuation details and release retention. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Show release versions, notes and progress under the header's update action; move bold text into Appearance.
- Run authorized updates as durable OS jobs, wait for active work, and preserve unresolved Relay outcomes without duplicate installation.
- Preserve Claude tool/reasoning details when background returns overlap a pending question and a later answer.
- Recognize Chromium Singleton markers during retention while protecting actual runtime dependencies.

See setup requirements and known limitations in the bilingual [release notes](docs/releases/v5.3.15.md).

## v5.3.14

Move compatible device/server version differences into the header status slot. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Show a compact version-sync indicator beside the session status, with version details and the update command in its popover.
- Keep connection and command feedback prioritized, and retain prominent banners for incompatible protocols.
- Close details on outside click, Escape or scope changes; clear the indicator when versions align without reopening stale details later.

See the bilingual [release notes](docs/releases/v5.3.14.md).

## v5.3.13

Refine file-preview headers and engine working indicators. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Size rounded filename controls to their text, keep actions aligned to the right, and group the full path and reload action in a dismissible popover.
- Separate navigation from preview/source controls, keep image headers on one row, and preserve preview state and return navigation.
- Keep download and editing controls in place while reading files; disable unavailable actions and revoke stale download URLs on reload.
- Use each harness’s theme accent for shimmer words instead of applying Claude orange to every engine.
- Fix cumulative horizontal drift in Claude’s running animation at fractional zoom without changing its shapes, timing or completed-click replay.
- Retain the verified HarmonyOS preview.6 HAP with each release.

See the bilingual [release notes](docs/releases/v5.3.13.md).

## v5.3.12

Complete DSH 0.2.2-rc.1 integration, refresh live working indicators, and improve release retention. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Add native schedule destinations, editing, run-now and confirmed cleanup with per-task revision checks; preserve private tasks and durable unknown-write receipts.
- Add DSH performance statistics, configured plugin markets, compatible package updates and optional recommendations.
- Restore scheduled prompts and autonomous continuation boundaries, correct archive pagination, and align DeepSeek continuation receipts with Claude.
- Use the application's centered confirmation for session deletion.
- Share orange shimmer working words across Claude, Codex and DSH and remove input/output token counters. Update only Claude's live breathing sequence; preserve completed click replay and the other engines' sparks.
- Give Relay an isolated entrypoint and reusable reviewed retention inventories. Rediscover literal service paths and symlink dependencies before retiring old releases.
- Retain the verified HarmonyOS preview.6 HAP with each release.

See the bilingual [release notes](docs/releases/v5.3.12.md).

## v5.3.11

Adapt to Codex app-server 0.167.0. Wire protocol v90 and Claude Agent SDK 0.2.174 are unchanged.

- Preserve native command/network approval decisions and show provider-mismatch recovery guidance.
- Synchronize native Code pins and exact read receipts, including live completion acknowledgements and stale-cache unpins.
- Keep Work completion state local across catalog refresh and pending-binding recovery, with account isolation.
- Render safe question Markdown and recognize current daemon PID records and Desktop CLI paths. Tab still queues; predictions remain disabled.
- Retain the verified HarmonyOS preview.6 HAP with each release.

See the bilingual [release notes](docs/releases/v5.3.11.md).

## v5.3.10

Stabilize Claude continuation history and reading position, add Work permissions and directory actions, and improve page previews and HarmonyOS downloads. Wire protocol v90 requires coordinated Relay, Wrapper and Web updates; Claude Agent SDK remains 0.2.174.

- Keep a background continuation expanded when cold history detail arrives, retain response boundaries when restoring cached process, and preserve reading position when completion coincides with touch release.
- Preserve the reading paragraph when Claude confirms message IDs, completes an answer, or refreshes background continuation summaries; keep live-tail following separate from reading-position recovery.
- Retain queued Claude prompts and attachments when background work blocks a required reconnect; resume once safe without repeating rejected turns or blocking failed-child recovery.
- Add native HarmonyOS downloads for generated images/documents and authenticated media, with a system save picker and cancellation feedback. Native app preview.6 requires an in-place HAP update.
- Dismiss directory menus on outside clicks/taps and keep mobile file-preview actions aligned to the right.
- Reconcile the Codex context popover and settings panel with native runtime capacity, so a matching saved limit no longer says it is waiting to take effect. Keep configuration receipt uncertainty separate from real application errors.
- Add confirmed Code directory archive/delete actions and move New Session into the directory menu. Codex deletion uses native `thread/delete` directly for active or archived threads; project files are retained. Wire protocol v90 requires coordinated Relay, Wrapper and Web updates.
- Refresh Codex archive changes from the native index without repeated catalog repair, and read compressed child-agent lifecycles without resurrecting completed tasks during a cold scan.
- Add zoom, fit-to-width and reset controls to HTML page previews, including trackpad/touch gestures, while retaining page state and the isolated preview boundary.
- Preserve per-response process counts and native clocks in Claude history summaries, so fresh login, detail expansion and collapse keep the same original/continuation headers.
- Add Code-equivalent permission controls to Work, including per-session persistence and side-chat inheritance.
- Preserve Claude background tasks when sending another message after the foreground reply ends; task bookkeeping no longer triggers an unintended reconnect.
- Keep Claude continuation tools before their final answer when a history refresh adds background-task return metadata, avoiding a duplicate empty continuation after switching sessions.
- Preserve native tool completion times when expanding Claude history, and reload evicted process detail instead of treating a return receipt as a complete detail page.

See the bilingual [release notes](docs/releases/v5.3.10.md).

## v5.3.9

Improve Claude input, question notifications, media galleries and side-chat feedback. Wire protocol v87 requires coordinated Relay, Wrapper and Web updates; Claude Agent SDK remains 0.2.174.

- Allow consecutive Claude steering inputs with independent acceptance tracking and exact native-echo reconciliation.
- Send system notifications when a live Claude question needs an answer, with replay deduplication and no additional in-app popup.
- Load media galleries on demand instead of rejecting pages with more than eight audio/video elements, while bounding active players and buffered data.
- Keep read BTW completion reminders dismissed across session switches, and show background task details within the active side chat in both docked and centered layouts.
- Accept Linux process start ticks in Claude's session registry so unrelated sessions are not incorrectly made read-only.
- Preserve native `/goal` turn identities through history refreshes, and show provider errors as progress when Claude continues the same response. Rebuild derived Claude history caches without changing native transcripts.

See the bilingual [release notes](docs/releases/v5.3.9.md).

## v5.3.8

Improve remote media playback, retain page previews, and recover Web updates safely. Wire protocol v86 requires coordinated Relay, Wrapper and Web updates; Claude Agent SDK remains 0.2.174.

- Add authenticated MP4/M4V previews with byte-range playback (protocol v86).
- Render remote pages before audio/video finishes loading, with bounded range streaming and seeking for supported MP4/M4A media.
- Preserve up to three recently visited page previews across session and engine switches, and simplify the preview header and page picker.
- Avoid creating preview entries from reasoning or unqualified HTML filenames, and keep Chinese sentence punctuation outside bare URL links.
- Validate cached preview runner assets by content to avoid stale Harmony App previews.
- Offer a guarded page update and invalidate outdated local history projections when a new Web build is available. Relay restarts continue to require signing in again.
- Show limited file rollback as compact header feedback with an expandable reason.
- Keep page updates available after an incompatible handshake and restore connections after server rollback, while protecting unsaved edits and pending mutations.

See the bilingual [release notes](docs/releases/v5.3.8.md).

## v5.3.7

Restore SVG animation previews, add explicit local handoff for idle Claude sessions, and include a verified HarmonyOS package with every release. Wire protocol v85 and Claude Agent SDK 0.2.174 are unchanged.

- Preserve declarative SVG animations, local references, and gradient/pattern transforms while retaining the preview security boundary.
- Let a local Claude process request release of an idle Remote session; confirm the native process has exited before granting handoff, and reject busy or unconfirmed releases.
- Require every release to include the validated unsigned HarmonyOS HAP, native build metadata and mobile checksums. Reuse the existing native build only while its inputs remain unchanged.

See the bilingual [release notes](docs/releases/v5.3.7.md).

## v5.3.6

Make file previews easier to read and avoid accidental path tooltips. Wire protocol v85 and Claude Agent SDK 0.2.174 are unchanged.

- Show file path tooltips after 500 ms of hover; preserve immediate keyboard focus and file opening.
- Open tall images at panel width from the top, without briefly flashing a smaller image first.
- Increase trackpad pinch response while preserving touch zoom and protection against duplicate Safari gestures.

See the bilingual [release notes](docs/releases/v5.3.6.md).

## v5.3.5

Enable pinch zoom in centered and docked image file previews on trackpads and touchscreens. Wire protocol v85 and Claude Agent SDK 0.2.174 are unchanged.

- Pan enlarged images and keep zoom when switching between centered and docked views.
- Avoid applying overlapping Safari gesture events twice; reset the view when opening another image.

See the bilingual [release notes](docs/releases/v5.3.5.md).

## v5.3.4

Restore compressed Codex sessions and agent details, stabilize history merging and scrolling, and simplify chat controls and the mobile session list. Wire protocol v85 and Claude Agent SDK 0.2.174 are unchanged.

- Preserve compressed histories, pins, native activity and subagent results without blocking the control loop.
- Prevent history-cache lock contention and keep the reading position when a response finishes.
- Add compact/comfortable session layouts and compact header feedback; refine mobile long-press menus.
- Remove the steer/queue switch; desktop Tab queues the current input while a turn is running.

See the bilingual [release notes](docs/releases/v5.3.4.md).

## v5.3.3

Align Claude native controls, ownership and terminal activity; fix side-chat reconnects, rewind history and duplicate prompts after switching engines. Wire protocol v85 and Claude Agent SDK 0.2.174 are unchanged.

- Close successful rewind dialogs and preserve the active history branch across subsequent CLI use.
- Let keyboard navigation leave streaming output and resume following at the bottom.
- Change Linux desktop engine shortcuts to Alt+1/2/3.

See the bilingual [release notes](docs/releases/v5.3.3.md).

## v5.3.2

Restore Claude file diffs after refreshing or reopening a session. Wire protocol v85 and Claude Agent SDK 0.2.174 are unchanged.

- Read native Edit/Write patches from the transcript envelope and preserve exact file paths.
- Rebuild cached Claude history so existing sessions recover their saved diffs, while preserving native transcripts, binary assets and other engines' caches.
- Keep missing, failed or discontinuous changes unavailable instead of inventing a cumulative diff.

See the bilingual [release notes](docs/releases/v5.3.2.md).

## v5.3.1

Keep Codex question/reply order and supplemental-answer bubbles stable across refresh, session switches and paged history. Upgrade Claude Agent SDK to 0.2.174; wire protocol v85 is unchanged.

- Preserve corrected native timestamps and interleave partial history around shared message identities.
- Render complete supplemental answers before their earlier question page loads, while keeping answered-state matching tied to the native question.
- Align the account-isolated transport with the new SDK session-state handshake and retain explicit settings.

See the bilingual [release notes](docs/releases/v5.3.1.md), including the independent Claude service upgrade boundary.

## v5.3.0

Add Claude Code rewind from historical user messages or `/rewind`, with explicit
conversation, file, and combined restore choices. Wire protocol v85 requires a
coordinated Relay, Wrapper and Web upgrade.

- Bound long prompts and keep rounded confirmation buttons visible on phones.
- Check native capability and file checkpoints, reject stale/busy confirmations,
  preserve drafts, and report partial results without repeating a mutation.
- Follow durable native rewind anchors across refresh and other clients,
  including returning to an empty conversation before the first message.

See the bilingual [release notes](docs/releases/v5.3.0.md).

## v5.2.2

Fix Claude child-agent return links being attached to an earlier reply when several results arrive close together. Wire protocol v84 is unchanged. See the bilingual [release notes](docs/releases/v5.2.2.md).

- Attach each return link when Claude consumes the result, keeping task completion status independent.
- Correct stale link positions and progress titles from older live/cache data, including refresh, session switches and detail expansion.

## v5.2.1

Fix the brief “Retry loading details” message when sending a new Claude message. Wire protocol v84 is unchanged. See the bilingual [release notes](docs/releases/v5.2.1.md).

- Wait for live output on new turns instead of reading history before the native transcript exists, including the transition from reply completion to idle.
- Preserve automatic detail recovery for historical turns and Claude continuations after refresh or device switches.

## v5.2.0

Add persistent Claude plans and conversation image navigation, and repair permission and continuation recovery. Wire protocol v84 replaces v83; Relay, Wrapper and Web must upgrade together. See the bilingual [release notes](docs/releases/v5.2.0.md).

- Keep approved plan documents and native task progress across refresh, device changes and restarts. Manual completion dismisses the monitor across clients while retaining the plan in history; document-only plans keep manual completion.
- Synchronize native permission changes and provide a styled, keyboard-accessible permission picker during plan approval. Preserve pending tool requests until answered or explicitly closed.
- Restore running Claude continuations and child-agent return links after refresh and device switches without reopening completed human responses or sending another model prompt.
- Browse uploaded and generated images with mobile swipes, keyboard and navigation buttons; preserve zoom panning and expose original-image retry controls over cached thumbnails.
- Preserve plan identity, checklist and dismissal state through replay, native mirroring and rollback; include the plan database in activation snapshots and refresh canonical plans in the TUI.

## v5.1.1

Explain update failures, recover undelivered Relay update submissions, and report rollback state accurately. Wire protocol v83 is unchanged. See the bilingual [release notes](docs/releases/v5.1.1.md).

- Identify DNS, TLS, timeout, SSH authentication and sudo failures without changing the user's network configuration or exposing credentials.
- Reuse the original remote update job with durable launch receipts; preserve uncertain and legacy transactions for explicit reconciliation.
- Distinguish preflight failures that leave the existing service unchanged from completed or incomplete rollback.

## v5.1.0

Add opt-in account quota windows and keep cross-session delivery receipts with their send tools. Wire protocol advances from v82 to v83. See the bilingual [release notes](docs/releases/v5.1.0.md).

- Add optional monthly account quotas alongside 5-hour and weekly windows, with
  per-account active usage queries disabled by default. Native Claude quota
  events continue without a helper or model request. Wire protocol v83 requires
  Relay, Wrapper and Web to upgrade together.
- Wrap long inline hashes and keep permission labels readable on narrow screens.
- Show message delivery status, recipient, account and copyable content inside the originating MCP tool call; preserve receiving-session navigation and collapse raw tool data.

## v5.0.1

Repair legacy Desktop compatibility, refresh the bilingual feature guides, and preserve Claude background continuations in history. Wire protocol v82 is unchanged. See the bilingual [release notes](docs/releases/v5.0.1.md).

- Stage a signed repair for the known macOS Desktop shell so it loads the configured Relay UI instead of stale bundled assets; preserve cookies, settings and native integrations.
- Keep Claude continuation identity, timeline order and terminal outcomes consistent across live events, refreshed history and browser caches; retain original provider errors without marking successful continuations incomplete.
- Rebuild derived Claude history pages once when the history cache advances from schema 50 to 51; preserve native transcripts, indexes and binary assets.
- Document Claude/Codex/DSH capabilities and current boundaries in both READMEs, with 13 sanitized Desktop screenshots and a local demonstration fixture.

## v5.0.0

Add optional DSH integration alongside Claude/Codex, stabilize session history and previews, and harden reconnect recovery. Wire protocol v82 requires a coordinated upgrade from v79. See the bilingual [release notes](docs/releases/v5.0.0.md).

- Reconcile streamed Claude text and thinking with canonical transcript message IDs to avoid duplicates after history refresh. Wire protocol v82 requires Relay, Wrapper and Web to upgrade together.
- Retain file previews, centered layout, preview mode and reading position when switching engines or sessions.
- Keep inline site icons visible in Markdown previews by excluding them from document image spacing.

- Show the current DSH session mode beside the Code page title. Replace the unavailable official plugin-market search with an explanation while retaining local plugin management.
- Stream DSH terminal output with bounded render acknowledgements, pipeline ordered input, and keep the final row visible when centering the panel. Use the shared terminal picker instead of a system dropdown.
- Restore touch scrolling through DSH terminal history; incoming output preserves the reading position and swipes never send shell input.
- Create native DSH schedules directly from a form. Keep the DSH side-chat implementation dormant until the official API supports session deletion: disable menu, shortcut and `/btw` entry points, block stale clients from creating forks, and preserve existing records. Claude/Codex side chats remain available.

- Add DSH 0.2.1-rc.2 on the current cc-remote UI, with a separate white/blue default palette. Wire protocol v82 requires Relay, Wrapper and Web to upgrade together. See [DSH integration](docs/dsh-integration.md).
- Reuse the background-task dock and process side panel for DSH, with nested child navigation, folded reasoning and native PTC tool hierarchy. History reads never activate an agent.
- Preserve clickable native agent-return receipts for Claude, Codex and DSH. Show parent continuation only after actual parent activity resumes.
- Add DSH workflow, trajectory, automation, preset, runtime settings, plugin package and native terminal panels. Closing a terminal view retains its process, and reconnect never resends keyboard input.
- Align DSH session cards, mode descriptions, permissions and appearance controls; hide setup-only commands and empty older-history pages from new sessions.
- Render bare Markdown `<br>` breaks in answers and tables without adding a leading blank line; keep code examples and other HTML literal.

- Hide the return-to-bottom button after an intentional downward gesture reaches the latest content, including clamped wheel and touch gestures.
- Ignore stale Codex child catalog entries whose source is missing, while retaining previously observed activity during temporary source failures.
- Register agent-detail requests before sending them and honor replacement text updates to avoid lost fast responses and duplicated content.

- Protect DSH creation, forks, uploads and controls against uncertain outcomes and reconnect replay; preserve queued work and shared resident capacity.
- Reduce regression overhead and default local/CI pytest to two workers, preserving serial diagnostics and CI timing reports.

## v4.0.29

Refresh the new-chat composer and make Claude/Codex controls usable before the first message. Wire protocol advances to v79. See the bilingual [release notes](docs/releases/v4.0.29.md).

- Use a compact, growing Code composer with current engine icons and consistent account, directory, attachment, model, effort, speed and permission controls.
- Route slash commands like active conversations; keep local controls local and preserve drafts for commands requiring an existing session.
- Configure Claude permissions before creation and apply the selected mode to the first message, preserving existing defaults and Work policy.
- Preserve explicit hidden/provider model IDs; share effort choices with validation so unavailable levels are not offered and supported selections survive catalog refresh.
- Open extension catalogs using the draft account and directory; recover scoped skill discovery after failures and reconnects without creating a model turn.
- Keep Work's private-directory boundary and reuse unchanged signed Android preview.2 and unsigned HarmonyOS preview.5 shells with original provenance.
- Web, Relay and Wrapper must upgrade together to wire protocol v79.

## v4.0.28

Restore delivered files in Artifacts and show native Codex agents in background tasks. Wire protocol v78 is unchanged. See the bilingual [release notes](docs/releases/v4.0.28.md).

- Discover explicit local paths and directory-introduced filenames in assistant lists and tables, including Markdown tables with optional outer pipes.
- Restrict table discovery to the filename/path column; preserve file access boundaries and avoid directory crawling.
- Track native Codex child agents through their own turn boundaries, including legacy completion markers, and show their activity beside MCP background tasks.
- Preserve known task state during partial refreshes or source failures, isolate inventory limits per parent, and retain reconnect synchronization.
- Reuse the unchanged signed Android preview.2 and unsigned HarmonyOS preview.5 shells from v4.0.27 with their original build provenance; existing users need no native reinstall.

## v4.0.27

Restore link previews for larger site images and keep monochrome site icons readable across themes. Wire protocol v78 is unchanged. See the bilingual [release notes](docs/releases/v4.0.27.md).

- Accept bounded larger source images and multi-size favicons, including Hugging Face assets, then resize them to the existing static PNG output limits.
- Render transparent neutral single-color icons, such as GitHub's, in the theme's foreground color in message links and preview headers.
- Preserve colored and opaque artwork, image decoding limits, public-address validation and metadata-only fallback.
- Include unchanged signed Android preview.2 and unsigned HarmonyOS preview.5 shells; existing mobile users need no native reinstall.

## v4.0.26

Customize colors and fonts independently for each engine and appearance mode, with clearer preset content colors. Wire protocol v78 is unchanged. See the bilingual [release notes](docs/releases/v4.0.26.md).

- Add an Appearance panel with live accent, background, text and font editing; preserve legacy themes and sync edits across browser tabs.
- Save light/dark styles separately for each engine, follow the system mode, and reset only the visible style.
- Use themed palette/font menus with aligned samples and a touch/keyboard color picker with HEX input; derive custom status from actual color edits.
- Coordinate the Codex light default with its purple identity, and distinguish bold text, links, inline code and selections across all six presets.
- Keep settings controls readable for low-contrast custom colors and retain code's monospace font.
- Include unchanged signed Android preview.2 and unsigned HarmonyOS preview.5 shells; existing mobile users need no native reinstall.

## v4.0.25

Render Graphviz SVG exports correctly and open HarmonyOS external links in the system browser. Wire protocol v78 is unchanged. See the bilingual [release notes](docs/releases/v4.0.25.md).

- Accept complete SVG prolog comments around a DOCTYPE and self-closing SVG roots without relaxing file-access or size limits.
- Serialize sanitized SVG as XML so non-breaking spaces remain valid in file previews, Markdown and Mermaid images.
- Route user-initiated external HTTP(S) links and popup destinations from the HarmonyOS client to the system browser, preserving the mounted chat and drafts.
- Keep same-origin authenticated navigation in the app, settle popup handlers, and prevent duplicate browser launches with failure feedback.
- Include updated unsigned HarmonyOS preview.5 and the unchanged signed Android preview.2 shell; iOS, Android and shared Web link routing are unchanged.

## v4.0.24

Restore Claude MCP question tools and let users read the conversation before answering. Wire protocol v78 is unchanged. See the bilingual [release notes](docs/releases/v4.0.24.md).

- Advertise single and batched `ask_user` inputs with a compatible object schema, validating exclusive forms in the handler.
- Recover interrupted ask/message tool refreshes without replacing the native process; respect disabled routes and retain recovery intent until tool discovery succeeds.
- Collapse pending questions into a resume bar above the composer divider in main and side chats. Keep Claude waiting and preserve the question page, answers and scroll position.
- Clear a single-choice selection when the user clicks or edits a custom answer, while preserving choices during Tab traversal and programmatic focus. Multi-select supplemental answers remain supported.
- Include the unchanged signed Android preview.2 and unsigned HarmonyOS preview.4 shells; existing users need no phone reinstall for this release.

## v4.0.23

Add account-scoped Claude/Codex session messaging, durable delivery to busy recipients, and paginated user questions. Wire protocol advances to v78. See the bilingual [release notes](docs/releases/v4.0.23.md).

- Add an opt-in, device-local messaging MCP for Claude and Codex, with account-scoped caller identity, delivery receipts and retry deduplication.
- Open the exact source or destination conversation from message links, including across engines and accounts, while preserving session drafts.
- Present Claude native `AskUserQuestion` and cc-remote MCP `ask_user` batches in the same centered, paginated form, preserving edits between pages and submitting all answers together.
- Indicate selected options with themed card colors and use rounded Previous/Next controls without selection icons.
- Refresh old persistent Claude workers' message tools at an idle boundary without restarting the native process; retain messages for busy targets in a durable, deduplicated inbox.
- Wire protocol v78 requires Web, Relay and Wrapper to upgrade together; see [interactive questions](docs/user-questions.md) and [session messaging](docs/session-messages.md).

## v4.0.22

Preserve shared Codex daemons across Linux Wrapper restarts and preview raster
images whose file extension does not match their content. Wire protocol v76 is
unchanged. See the bilingual [release notes](docs/releases/v4.0.22.md).

- Launch native Codex lifecycle commands through an isolated systemd user service, preserving account environment and resource limits.
- Hold a process-bound launch barrier across upgrade inspection and stop, rejecting busy, changed or unverifiable service state without forcing a stop.
- Require a one-time maintenance stop before upgrading a running legacy Linux systemd Wrapper that cannot acknowledge the barrier.
- Detect supported raster formats from file contents in previews, Artifacts and Markdown images while retaining file-access and size boundaries.
- Include signed Android preview.2 and unsigned HarmonyOS preview.4 packages; native shell code is unchanged.

## v4.0.21

Add per-session Artifacts and preserve unfinished chat state across Claude/Codex
navigation. Wire protocol v76 requires Web, Relay and Wrapper to upgrade together.
See the bilingual [release notes](docs/releases/v4.0.21.md).

- Collect uploaded attachments and delivered files in a compact, date-grouped catalog with separate previews and bounded thumbnails.
- Validate cold-session account/Code/Work ownership before file access; cap durable upload storage and handle multibyte filenames safely.
- Reserve Cmd/Ctrl+Shift+E for centered side chat and add Cmd/Ctrl+1/2 engine switching while preserving questions, drafts and file previews.
- Center mobile question dialogs, use attributed engine icons and a replayable Claude completion animation, and refine notices.
- Remove native-only Harmony chat controls; publish the updated unsigned preview.4 HAP alongside the unchanged Android preview.2 shell.

## v4.0.20

Add preview Android and native HarmonyOS clients, optional Huawei Push Kit
notifications, and a Codex checkpoint correction. Wire protocol v74 is unchanged.
See the bilingual [release notes](docs/releases/v4.0.20.md).

- Keep chat and drafts mounted while browsing links inside either mobile client.
- Add opt-in HarmonyOS completion push without changing Web/PWA notifications.
- Recover from lazy notification adapter failures and revoke ambiguous native subscriptions before retrying.
- Allow unchanged pre-existing untracked files after a clean forward Git commit without a false checkpoint warning; committed turns still use conversation-only rollback.
- Publish a signed Android APK and an unsigned HarmonyOS HAP requiring the user's own device signing profile; retain preview acceptance limitations.

## v4.0.19

Speed up large-session history loading and fix Claude conversations that remain
marked as running after a steered reply finishes. Wire protocol v74 is unchanged.
See the bilingual [release notes](docs/releases/v4.0.19.md).

- Reuse bounded history pages and transcript metadata instead of repeatedly scanning and translating unchanged records.
- Reuse read-only Codex readers within one history request and prefetch one older summary page when idle.
- Validate cached pages against their source while keeping native turn identities, images and live activity current.
- Retire the matching implicit Claude background activity when the real steered human reply ends, including after journal replay.
- Existing independent Claude services need the documented drained owner upgrade for the steering fix; Wrapper-only updates preserve the old owner.

## v4.0.18

Simplify side-chat access and headers, keep empty mobile chats at their normal
height, and fix shared launcher compatibility on macOS. Wire protocol v74 is
unchanged. See the bilingual [release notes](docs/releases/v4.0.18.md).

- Open side chat from the session menu using the existing chat and composer focus behavior.
- Use a chat icon, short title and Codex/Claude badge in the side-chat header.
- Give empty and populated mobile chats the same sheet height while respecting the keyboard viewport.
- Compile new macOS shared launchers with an explicit macOS 13.0 target and matching bundle metadata, avoiding an unsupported toolchain default.

## v4.0.17

Add webpage previews and automatic site icons, refine file-path tooltips, and focus
explicitly opened side chats. Wire protocol v74 is unchanged.
See the bilingual [release notes](docs/releases/v4.0.17.md).

- Preview public links in chat, side chats and Markdown files without shifting the surrounding content.
- Discover site icons automatically; keep hover cards open while metadata loads and replace old popovers immediately when moving between links.
- Wrap local paths in compact rounded tooltips while preserving the exact copied path.
- Focus explicitly opened Claude/Codex side-chat composers without stealing focus when returning to a session.
- Restore the running indicator on the exact current Claude side-chat turn after reopening or refreshing, including when an older background response claim remains present.
- Bound source image dimensions and normalize the first frame to a static thumbnail; cap decoder concurrency and include Pillow in Relay packages.

## v4.0.16

Restore Claude input after completed background responses and include the centered
side-chat slash shortcut from the unpublished v4.0.15 tag. Wire protocol v74 is
unchanged. See the bilingual [release notes](docs/releases/v4.0.16.md).

- Preserve the original response owner when later task notifications join the same response, including journal replay after reconnect.
- Accept the next message after the real completion without confusing unrelated continuations or queued human input.
- Focus centered Claude/Codex side-chat input with `/`; keep main-chat focus when side chat is docked or hidden.
- Existing independent Claude services need the documented drained owner upgrade; updating only Wrapper does not activate the service fix.

## v4.0.15

Focus the correct composer with `/` when a side chat is expanded in the center.
Wire protocol v74 is unchanged. See the bilingual [release notes](docs/releases/v4.0.15.md).

- Focus the centered Claude/Codex side-chat composer; keep the main composer as the target when side chat is docked or hidden.
- Preserve normal slash typing in editable fields and focus within nested dialogs and menus.
- Keep read-only centered chats and other centered panels from redirecting focus behind themselves.

## v4.0.14

Expand side panels into a centered view and restore side-chat and Claude completion state reliably.
Wire protocol v74 is unchanged. See the bilingual [release notes](docs/releases/v4.0.14.md).

- Expand or dock side chats, files, diffs and previews while preserving drafts and reading state.
- Keep existing side-chat content visible during history synchronization; use paperclip attachment controls with cards above the input.
- Contain keyboard focus across menus, dialogs and preview frames; preserve UTF-16 HTML and correct HTTP framing.
- Keep Claude compaction summaries separate from human inputs so completed turns finish correctly.
- Clarify built-in Claude/Codex multi-account support for native OAuth and compatible API accounts.

## v4.0.13

Refine Goal dialogs and keep running indicators on the current Codex turn.
Wire protocol v74 is unchanged. See the bilingual [release notes](docs/releases/v4.0.13.md).

- Use a target icon, smaller objective text and compact metrics in the Goal dialog,
  preserving Codex budget controls and Claude check details.
- Keep mobile dialogs positioned correctly outside the transformed chat pane.
- Bind every automatic Codex turn before its first output so the running spark
  and process label move to the successor even without an idle gap.
- Preserve Stop state and reconnect ownership while allowing official user
  messages to refine the turn binding without duplicate rows.

## v4.0.12

Correct Codex Goal continuation and background callback state reporting.
Wire protocol v74 is unchanged. See the bilingual [release notes](docs/releases/v4.0.12.md).

- Keep automatic turns running across stream handoffs and recover an active Goal
  after reconnect by verifying its exact native turn on the shared daemon.
- Let the current native turn handle account switches, preserving a completed
  predecessor's result and its successor's separate lifecycle.
- Confirm callback failures across separated reads and reconcile later completion
  without resending callbacks or rerunning commands.
- Repair legacy failed/unconfirmed receipts with known callback IDs within one
  bounded tracking window; retain unresolved results for inspection.

## v4.0.11

Add optional Codex asynchronous tasks and restore Claude side-chat history reliably.
Wire protocol v74 is unchanged. See the bilingual [release notes](docs/releases/v4.0.11.md).

- Run commands or external agents through the shared official Codex daemon and
  return results to the originating account/thread without a provider-specific adapter.
- Show background activity above the composer and label resumed processing; track
  the exact callback turn before marking delivery successful and retain failed results.
- Enforce task deadlines at submission, classify native timeouts correctly and
  avoid replaying commands or callbacks whose outcome is uncertain.
- Refresh an enabled task MCP after upgrades without restarting its daemon.
- Display restored Claude BTW history at once, preserve completion markers and
  keep background continuations in order.
- Fix macOS Bash 3.2 installation and Supervisor preflight compatibility, and
  document recommended Release installations with one-command updates.

## v4.0.10

Add managed Linux migration, Supervisor installation/adoption and verified upgrade
backup retention. Wire protocol v74 is unchanged. See the bilingual
[release notes](docs/releases/v4.0.10.md).

- Register the CLI and actual service binding while preserving native login,
  pairing, external configuration and the independent Claude service.
- Support older Supervisor interfaces and remove newly registered groups when a
  fresh installation rolls back; preserve prepared Relay releases on backup failure.
- Retain the active release, one previous recovery set and referenced dependencies;
  clean only recorded generations after acceptance and revalidate before deletion.
- Discover dormant services, environment files and executable aliases. Unresolved
  indirect commands or incomplete visibility defer deletion and retain older files.
- Document one-command updates and explicit adoption for older custom installations.

## v4.0.9

Improve mobile sidebar gestures and preserve session-list momentum after opening.
Wire protocol v74 is unchanged. See the bilingual [release notes](docs/releases/v4.0.9.md).

- Reduce conversation and Markdown rendering during sidebar navigation and streaming.
- Preserve flick speed and repeated gesture reversals; make fade, blur and rounded
  corners follow drag progress in both themes.
- Keep mobile scroll layers stable and avoid interrupting a list fling started
  during the opening animation; cancel abandoned long presses.
- Preserve viewport positioning for image previews and paste editors.
- iPhone PWA testing confirms the immediate-scroll interruption is resolved;
  a small first-drag jitter remains.

## v4.0.8

Add native Codex cross-session message views and responsive mobile drawers;
fix session state, model restoration and deployment cleanup. Wire protocol v74
requires a coordinated upgrade. See the bilingual
[release notes](docs/releases/v4.0.8.md).

- Display native Codex cross-session messages and open their source conversations
  in a scoped read-only history view, preserving delivery outcomes and the
  original conversation's reading position.
- Reveal the mobile sidebar beneath a rounded foreground conversation, with
  theme-aware shading, optional opening feedback and responsive repeated swipes.
- Stabilize the main conversation layout when opening desktop BTW side chats.
- Preserve Claude continuation order during live history refreshes and prevent
  slow session-list reads from restoring a completed session's running badge.
- Restore the native Codex model and settings when resuming long sessions.
- Keep one complete previous deployment rollback generation, plus all active
  dependencies and unresolved recovery files. Trace retained artifacts' complete
  dependency chains and refuse cleanup when process visibility is incomplete.
- Start Codex daemon lifecycle commands from a stable home directory and add a
  read-only configuration check to deployment acceptance.

## v4.0.7

Add model-specific Codex speed selection and repair Claude recovery and private
side-chat cleanup. Wire protocol v73 requires a coordinated upgrade. See the
bilingual [release notes](docs/releases/v4.0.7.md).

- Read Codex speed options from the current account's native model catalog and
  offer them in a model-bound picker for Code, Work, and side conversations.
  Preserve exact native tiers across reconnects and clear unsupported tiers
  when changing models. Ultrafast appears only when the account/model offers it.
- Recover live Claude prewarm sessions before their first transcript exists and
  reuse recovered default-account residents instead of spawning extra workers.
- Retain private side-chat identity receipts after cleanup so late native writes
  cannot expose retired forks; hide proven metadata-only catalog entries.
- Jump to the latest message immediately when the bottom button is clicked.
- Use explicit HTTP proxy settings for the Relay connection while preserving
  environment bypass rules and direct loopback access.

## v4.0.6

Preserve session history and completion state, recover sessions safely, and add
optional active Claude quota reads. Wire protocol remains v72. See the bilingual
[release notes](docs/releases/v4.0.6.md).

- Preserve long-turn output, paged process details, side-chat user boundaries and
  Codex steering identities through history hydration and live replay.
- Match Claude terminal receipts to consumed human input and recover old sessions
  only after a proven service restart, without replaying accepted queries.
- Retain rejected prompts and attachments for manual retry; restore local file
  preview links and ignore cost-only Claude transcript growth.
- Refresh Claude quota on focus/reconnect, meter open/manual refresh and visible
  page polling through optional account-scoped, operator-owned usage helpers.
  Preserve valid cached readings on failure and distinguish missing configuration.

## v4.0.5

Improve Claude responsiveness, Stop recovery, and shared-control feedback.
Wire protocol remains v72. See the bilingual [release notes](docs/releases/v4.0.5.md).

- Keep slow session startup and context reads from blocking unrelated commands;
  preserve session ordering, bounded intake, and reliable command receipts.
- Isolate relay sends by device and move stalled browser cleanup off the forwarding path.
- Keep one Claude Stop recovery owner and its original deadline across background
  handoff; distinguish a stop timeout from a confirmed interruption.
- Fix Codex Shared launch and App discovery with protected native socket aliases,
  retaining account, ownership, and permission checks.
- Restore animated subagent activity and independent process expansion; initialize
  BTW model selection from the parent and unblock `/` when its settings are closed.

## v4.0.4

Discover Claude models from the installed CLI and improve inline code emphasis.
Wire protocol remains v72. See the bilingual [release notes](docs/releases/v4.0.4.md).

- Populate Web, side-chat and TUI model pickers with the native model catalog and
  supported effort levels, without sending prompts or resuming sessions.
- Refresh the catalog when opening model settings, scope its cache by account,
  directory and CLI build, and preserve explicitly selected historical models.
- Keep Work discovery within its runtime policy and inherit native Claude model
  and effort defaults instead of imposing a fixed Opus/max selection.
- Refresh Codex models on page reload, reconnect and picker open; share concurrent
  reads per account and retain that account's last good list on discovery failure.
- Support Codex 0.156's protected socket aliases while preserving account ownership
  checks and detecting replacement of the underlying app-server listener.
- Upgrade the verified Python Claude Agent SDK from 0.2.151 to 0.2.157. Wrapper
  upgrades across this SDK boundary require the documented drain/installer path.
- Render inline code in softer harness colors without a background badge; actual
  links retain their link styling and fenced code blocks retain their background.
- Expand Claude thinking text by default. Pressing `/` outside an editor focuses
  the composer without inserting a character; pressing it again types normally.

## v4.0.3

Fix duplicated and misplaced Claude messages when browsing overlapping history pages.
Wire protocol remains v72. See the bilingual [release notes](docs/releases/v4.0.3.md).

- Reconcile optimistic browser message IDs with their unique native user-message
  aliases across loaded and cached history pages.
- Keep established row order during partial cache updates, including when
  timestamps are missing or equal.
- Preserve expanded process details and native detail lookup IDs without changing
  live completion state. Keep distinct native messages even when their text matches.
- Repair duplicate copies when reading cached pages. Cover pagination and reloads
  with reliability tests and Chromium/iPhone WebKit regressions.

## v4.0.2

Fix stale Claude activity and coordinate device upgrades with their Relay.
Wire protocol remains v72. See the bilingual [release notes](docs/releases/v4.0.2.md).

- Retire anonymous activity received before the native human-input echo when
  that response ends. Preserve unrelated background tasks and support existing
  persistent Claude services without restarting them or resubmitting prompts.
- Check/update the paired VPS before activating a device update; skip an already
  current compatible Relay. Preserve the exact remote transaction across lost
  SSH connections. The downloaded installer also covers the first v4.0.1 upgrade.
- Show authenticated device/server version mismatches in the Web device list
  and active conversation without changing the wire protocol.
- Allow explicit registration of existing immutable Mac installations, retaining
  their root, LaunchAgent identity, environment and log paths.
- Initialize Work stores before optional Codex readiness checks so a slow probe
  cannot cause a false first-install migration failure.

## v4.0.1

Add managed release updates and verify Codex shared connections after activation.
The wire protocol remains v72. See the bilingual [release notes](docs/releases/v4.0.1.md)
for the one-time upgrade from v4.0.0.

- Add `cc-remote update` for installer-managed local Relay/Wrapper releases,
  with stable-version discovery, check-only and pinned-version modes, verified
  bundles, preserved service identity, exclusive activation and protocol-change
  guards. Reuse immutable installation and rollback; leave independent Claude
  services and custom deployments under their existing lifecycle.
- Preserve operator-provided macOS Wrapper environment settings during upgrades.
- Prepare account-scoped Codex daemons without restarting active native clients,
  check CLI and Wrapper transport readiness, and print the result after activation.
  Report unavailable shared connections instead of silently falling back to a
  private server; preserve explicit opt-outs and existing terminal tasks.

## v4.0.0

cc-remote v4 brings persistent Claude sessions, native steering, durable history
and per-turn diffs, richer side chats and previews, and a terminal workspace
preview to the Claude/Codex control plane. See the bilingual
[release notes](docs/releases/v4.0.0.md) for highlights and upgrade requirements.

### Final stability fixes

- Drain injected Claude background responses without blocking the human Result
  or the next prompt. Track actual native continuations independently of child
  task status, including when the CLI omits an internal user echo.
- Keep task results absorbed during an active response on that response's
  original timeline. Restore consumed queued human prompts from native JSONL
  and remove empty continuation process disclosures.
- Recover the original working directory from bounded native transcript reads
  when a large leading image hides it from the SDK catalog.
- Deduplicate manual compaction using the exact native boundary receipt.
- Yield live-output scroll corrections to touch/scrollbar gestures and keyboard
  viewport changes; suppress duplicate iOS keyboard paste deliveries while
  preserving deliberate repeated pastes.

### Changes since v3.0.0

- Track native Claude continuations and their live processing state under protocol v72.
- Combine terminal queue controls and session recovery under protocol v71.
  Upgrade Relay, Wrapper, Web and TUI together. TUI recovery replaces replayed
  text without duplicating existing output.

- Add an optional independent Claude session service: Wrapper reconnects recover
  accepted turns and pending questions without resubmitting prompts. Include a
  separate service installer and preserve account isolation.
- Support native Claude steering during active work, retaining message, attachment
  and token ownership. Reserve private BTW identities before launch, refresh live
  context without overwriting newer readings, and retry busy session-list reads.
- Replace replayed text prefixes and bound history summaries. Protocol v70
  requires Wrapper, Relay and Web to be upgraded together.

- Preview `.mmd` and `.mermaid` Work artifacts as diagrams, with a source view.

- Keep Claude's internal recovery prompts hidden after compaction and rebuild
  stale projections. Show autonomous replies after agent completion in separate
  live process sections, with their own thinking, tools and working indicator.
- Stream subagent text without waiting for whole messages. Recover agent-detail
  read errors and timeouts, refresh active source-backed agents, and show each
  agent's own running state.
- Use a subdued text shimmer for active process and tool summaries. Present
  readable command/search inputs and structured tool output, with raw data
  available on demand.

- Show native input/output token counts beside the working spark, with exact
  counts and cache usage on click or tap. Use subdued counters that show
  the latest readings directly. Keep per-turn ownership and
  replace-only recovery snapshots across reconnects (protocol v68).


- Request readable Claude thinking summaries in SDK sessions and show returned
  text in the existing thinking timeline. Preserve native thinking mode,
  token budget and effort across new sessions, resume and private forks.

- Accept provider-native Claude model ids (e.g. `glm-5.2` behind a custom
  `ANTHROPIC_BASE_URL` gateway) as explicit model selections: they are handed
  to Claude Code, persisted in the private session store, and restored across
  reconnect and cold resume. A model id merely *observed* in transcript or
  `/context` metadata still cannot replace an explicit selection, so a
  gateway's raw upstream name never masquerades as the model the user chose.
  Claude-branded observations keep working, including Vertex/enterprise forms
  such as `claude-sonnet-4-5@20250929`. Official `claude-*` selections and
  native takeover are unchanged.
- Add atomic server-owned queue reordering (protocol v67), with configurable
  TUI editing, cancellation and ordering controls. Reject stale queue snapshots
  and changes while a message is starting. Deploy Relay, Web, Wrapper and TUI
  together; protocol v66 clients cannot connect to protocol v67 services.
- Replace Claude's persistent background-task panel with a compact composer
  indicator. Open details above the trigger on desktop or in a centered mobile
  dialog; native task completion removes finished items and closes the indicator
  when no tasks remain, independently of the parent reply's completion.
- Track Claude compaction through native status and boundary events, preserve
  valid context readings during refresh failures, and show the applied automatic
  compaction threshold separately from model capacity. Hide internal command
  messages and keep completed-turn timestamps stable when rebuilding history.
  Require Claude Code 2.1.263 or newer for the verified control APIs.
- Keep account-specific Claude controls attached to the correct session and
  omit transient Codex thread notifications that have no readable history from
  the session list.
- Show explicit timed-message tags, a rounded moving session outline and the
  next scheduled send time. Tasks use account-scoped native queue receipts
  independently of Goals (protocol v67). Session menus and task popovers
  avoid the sidebar footer and the mobile visual viewport.

- Backport shared improvements from the DSH branch without adding a third
  engine (protocol v66): rounded Claude/Codex Goal dialogs with native save
  confirmation and mobile keyboard recovery; directory links open `/open`, and
  XLSX previews show saved cells, sheet tabs and original-file downloads.
- Keep streamed replies updating after steering, preserve manually expanded
  process details, and support Enter/Shift+Enter/Escape in assistant questions.
  Retain valid context readings during transient refresh failures, use a compact
  custom engine menu, and allow failed Skills reads to retry.
- Reorganize the bilingual setup documentation around source deployment and
  document shared Codex App, CLI and Wrapper daemons on macOS and Linux.

- Align the Codex context gauge with native compaction estimates (protocol v62).
  Match bounded local log reads to the account, thread and latest rollout sample;
  invalidate estimates after compaction and show recent request usage without a
  percentage when no matching estimate is available. Refresh active visible sessions.
- Set a per-session maximum usable Codex context (protocol v60), validated against
  the native model catalog. A 300k setting means a 300,000-token window, with
  compaction near 95% subject to native limits. Preserve existing saved numbers,
  report applied capacity separately from compaction, and apply window reductions
  only when the native thread can safely reload without disconnecting other clients.
- Add a session file browser through the folder button and `/open [path]`, with paged directories and the existing file preview sidebar.

- Play linked audio directly in desktop and mobile file previews (protocol v58),
  with native playback/seeking, speed selection, original-file download, and
  playback cleanup on close or file changes. Preserve the existing 8 MiB limit,
  exact-file authorization and requester-only transport; allow media Blob URLs
  in the application CSP without expanding script or network permissions.
- Speed up Codex history reads without changing wire/UI behavior: prefetch one
  older summary page after an explicit idle-session read, reuse bounded pages
  only while the exact rollout fingerprint is unchanged, and batch native
  detail-cursor skips. Keep live heads fresh, discard changed/invalidated
  snapshots, isolate accounts, and preserve normal errors on cache misses.
- Keep already-painted Codex history and reading position when a send/steer
  learns message-ID aliases. Separate additive projection continuity from
  rollback/restart invalidation, revoke stale page requests without closing the
  reading view, and route background summary refreshes through the same page
  provider as explicit history reads so older-page cursors remain usable.
- Restore per-turn changed-file summaries for idle and historical sessions across
  official Codex pagination, native rollout fallback and cached full-history
  reads. Recover both legacy patch records and current `FileChange` items without
  reading the worktree or expanding tool details. Distinguish file types with
  quiet badges, prominent filenames and shortened directory labels.
- Page each turn's changed files in batches of 64 with scoped load-more/retry
  actions and exact totals. Capture the native file index before tool-card
  clipping, store per-file patches separately and read only the requested diff.
  Session/version changes discard stale pages; later edits cannot alter a
  completed turn's revision. Resource limits remain explicit (4096 indexed files
  and bounded per-file/per-turn evidence), never fake load-more links.
- Preserve Codex patch truncation through live and historical diff archives.
  Never present clipped patches as complete; retain
  valid native diffs when only tool output was clipped. Rebuild affected derived
  caches and revalidate older per-tool captures without deleting native history,
  images or immutable archive rows.
- Add immutable, session-scoped per-turn file-diff revisions (protocol v57)
  in a private Wrapper archive independent of the history cache. Fold each
  turn's file list, compose repeated edits when native evidence is complete,
  and label missing/truncated history without substituting the current worktree.
  Preserve reading position on send, keep code-copy controls in the visible
  block, and remove the empty working-footer gap. Correct Claude task-terminal
  ownership and expose native model fallback notices in live and cached history.
  Clarify empty-system-content 400 errors without changing transcripts or retrying.
- Fix home-directory page discovery (protocol v55): explicitly referenced HTML
  and verified, user-owned Python static-server links become private session
  previews without per-project registration. Preserve manual publications,
  cloud links, no-follow file checks and the separate binary channel. Never
  crawl home or populate the global catalog with automatic pages. Support
  exact/longest-prefix import maps used by local Three.js addons.
- Add session-scoped page associations (protocol v54), persisted on the parent
  Wrapper. Confirm explicitly referenced/written HTML against existing source
  publications, surface compact "View page" actions outside process details,
  and make the global catalog an explicit secondary association picker. Keep
  cloud links native, preserve source-device identity, and never widen paths.
- Add registered static remote Viewer previews (protocol v53): default opaque
  Bridge frames reuse HTTPS or explicitly allowed HTTP/IP origins without extra
  DNS/TLS; optional Isolated mode keeps per-preview origins. Explicit device-local
  resource publications and separate pull-driven
  binary channel, desktop side panels and mobile full-screen viewing. Directory
  traversal, symlinks and unregistered resources fail closed. No browser engine,
  model call or arbitrary LAN HTTP proxy is introduced. See `docs/remote-viewer.md`.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v52. Codex native
  async questions retain their bounded structured metadata in live events and
  history, and render as nonblocking inline forms. Replies use the existing
  session-scoped query/steer outbox; they never masquerade as approval requests
  or mark a running turn complete. Rebuild older Codex history projections.
- Scope the BTW panel's open preference by device, surface, engine and parent,
  preserving background chats without opening empty panels on unrelated
  sessions. The legacy unscoped visibility flag is ignored; retained chats are
  untouched. Restore safe Markdown details/summary disclosures, and preserve
  native Mac drag-selection auto-scrolling through deferred layout updates.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v51. `/btw` now
  behaves as a resident side-chat workspace: the shortcut collapses instead of
  destroying it, each parent may own several explicitly closable chats, and an
  relay-authenticated owner catalog plus bounded ring replay restores them
  after reload or reconnect in any tab or device signed in as that owner.
  Page-scoped connection ids keep duplicated tabs independent. Codex side chats
  also use the Codex presentation path, hiding successful hook plumbing while
  retaining actionable failures. New side chats start at `xhigh` reasoning
  (clamped to the selected model's capabilities), and the compact Goal/Plan
  monitor yields while a mobile input method is open, then returns unchanged.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v49 and split the
  experimental Codex managed-browser/Computer Use stack into its own feature
  branch. The Claude runtime line no longer ships Playwright, browser control
  frames, dynamic browser tools, or the `/browser` UI; artifact image, PDF,
  GIF, SVG, Markdown, and HTML previews remain available.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v48. Codex
  ChatGPT accounts now expose earned rate-limit reset credits through the
  existing sanitized status surface and can redeem one with the official
  app-server API. Redemption is idle-only, explicitly confirmed, requester-
  scoped, and uses the reliable command id as the native idempotency key;
  paid credit balances and spend controls remain private.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v47. Managed
  Claude sessions delegate the default autocompact window to Claude Code so it
  follows the selected model, account, gateway, and native settings; v3 control
  records created with cc-remote's short-lived forced 500K default migrate back
  to that native behavior. Explicit reductions still compact and verify a
  native boundary before reconnecting, while crash-safe desired/applied state
  prevents restarts and forks from applying a smaller window early. Delayed SDK
  title metadata no longer triggers a false external reload, and genuine
  transcript reloads preserve the selected long-context model. cc-remote no
  longer intercepts or rewrites Claude's native
  image/PDF `Read` tools; model context limits, media handling, and automatic
  compaction stay owned by Claude Code.
- Expose the Codex Fast service tier in Work for both new and resident
  sessions while keeping Claude Work on its engine-neutral command surface.
- Upgrade the verified Claude Agent SDK pin to `0.2.151` (bundled Claude Code
  `2.1.258`) and replace the curated Fable 5 and Mythos 5 model cards with the
  official `claude-fable-5-1` and `claude-mythos-5-1` releases. Managed Code
  sessions select these through Claude Code's native `[1m]` context marker
  (which is stripped before provider routing); legacy unsuffixed curated aliases
  retain their family/version and are normalized to that marker, while other
  recorded model identities remain unchanged. The wrapper now rejects daily
  Claude Code releases older than `2.1.258` instead of silently launching
  without the native runtime controls this integration depends on.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v44 and add
  Claude account profiles. Each user-defined profile owns one explicit
  `CLAUDE_CONFIG_DIR`; Code, Work, schedules, models, Skills, extensions,
  history, external ownership, and forks remain bound to that account. Empty
  configuration preserves the original single-account IDs and UI. Profile
  topology changes migrate local ownership by resolved config-directory path,
  fail closed on ambiguity, and are covered by the same rollback-aware Work
  deployment transaction as Codex profiles. Claude's authoritative background
  task level now restores a native-style detached Bash/Agent monitor on every
  client Hello without reopening an idle session; task-completion follow-ups
  retain their source-time boundary, and real compact boundaries use the
  existing context-compaction process presentation.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v42. Pending
  Claude and Codex questions are now authoritative session state restored on
  every client Hello, independent of the replay ring. Fresh clients retain a
  compacted live suffix when a long active turn has evicted its opening marker,
  install one bounded canonical-detail head while older process pages remain
  explicitly pageable, and cannot publish a queued question after an interrupt
  boundary. Late Claude resume bookkeeping no longer moves a completed answer's
  terminal clock; affected server and browser projections rebuild once.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v41. Automatic
  Claude context reads no longer issue a blocking native control request;
  explicit `/context` reads prefer the exact native breakdown and otherwise
  retain a visibly labelled cached or recent-turn token total when that
  optional control plane times out.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v40. Codex
  heavyweight turn-detail pagination now binds every cursor to an immutable,
  source-scoped snapshot, so an actively growing multi-hundred-MiB rollout
  cannot invalidate the next page or silently substitute a different window.
  If that bounded snapshot is later evicted, Web keeps the expanded content
  mounted and performs one fresh-head reset instead of retrying the stale
  cursor, duplicating rows, or jumping the reader's position.
- Treat an unexpected shared Codex daemon replacement as an incomplete control
  boundary: reconnect once without replaying the prompt or inventing a terminal,
  and retain an explicit reasoning effort only for the same thread, model, and
  working directory when the replacement resume reports a nullable value.
- Upgrade Claude Agent SDK to `0.2.142`; the wrapper remains pinned to this
  exact verified patch and continues to launch the user's configured Claude
  Code executable.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v39. Claude
  subagent detail, detached background-process ownership, paged turn detail,
  sanitized Claude quota events, and per-session automatic-compaction controls
  now cross an explicit compatibility boundary. Code, Work, BTW, new sessions,
  and forks can inherit Claude's setting, use automatic mode, or select a
  bounded `100K–1M` token threshold; busy changes wait for a proven terminal
  boundary. Ambiguous Codex steer owners can no longer revive an idle spark.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v36. Conversation
  summaries now distinguish exact visible process, exact direct answers, and
  opaque native detail; truncated content keeps its own disclosure, and Codex
  process timing starts at the first visible process event instead of the user
  message timestamp.
- Add an official container deploy for the Relay: a multi-stage
  `deploy/Dockerfile` builds `web/dist` from source and installs the
  hash-locked wheels as a non-root `ccremote` user, with `docker-compose.yml`,
  a Docker-oriented `env.relay.docker.example`, and a compose layout that only
  publishes the relay to the host loopback so an existing nginx can keep TLS
  and WebSocket termination. `deploy/nginx-reverse-proxy.conf.example`
  documents that alternative front, and the Docker build exposes
  `PIP_INDEX_URL` / `PIP_EXTRA_INDEX_URL` build args plus documented
  mainland-China mirror guidance.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v35. Exact Codex
  app-server and source-validated rollout terminals now travel independently of
  the narrative History projection, so a multi-hundred-MiB rollout cannot keep
  a completed turn spinning while its content index catches up. Terminal facts
  remain profile-, revision-, and source-bound; they never guess the newest open
  row or create a second completion receipt.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v34. Main-session
  completion acknowledgements and exact Goal-generation dismissals now live in
  bounded wrapper-owned state, so reading or hiding them in one browser updates
  every connected browser and survives reconnects without hiding replacements.
- Store files and images attached to Work messages under that conversation's
  private `workspace/uploads` directory, where the Work sandbox can actually
  read them, while keeping uploaded source material out of generated Artifacts
  and retaining history compatibility with the earlier sibling layout.
- Let mobile Markdown source editors fill the available file panel, keep active
  session cards visibly selected, restore code-copy contrast in dark mode, and
  keep desktop dark code blocks visually separate from the page background.
- Restore the exact active-turn owner before reconnect tail replay, persist its
  source-bound browser/native identity into completed Codex History, and expire
  projections written before that identity was durable instead of repainting a
  duplicate response after refresh. Legacy CLI rollout user rows now reuse the
  adjacent native app-server item id as well, so a history refresh cannot paint
  one terminal prompt and its live mirror as two separate turns.
  Remote steers flushed under a concurrent CLI turn now retain their exact
  official `clientId` without admitting foreign CLI content, so delayed native
  History rows collapse into the original optimistic message instead of
  repainting it. Live rollout and official History item ids may coexist as
  exact aliases of that one browser message instead of conflicting with each
  other. Initial `turn/start` inputs now carry the same exact identity;
  restart recovery can reattach an officially active split control/rollout turn
  even after an oversized task's lifecycle marker has fallen outside the
  bounded tail, preventing false interruption and duplicate prompt projections.
  When that bounded tail has also evicted the active `TurnBinding`, its original
  sequence now proves and pre-binds the retained current-turn suffix before Web
  reduces it; projections cached with the old reversed order are expired once.
  Once an unraced official Codex History page reports the thread idle, its
  exact persisted success or failure also replaces a provisional live terminal
  without discarding live detail or weakening Claude SDK terminal authority.
- Upgrade the coordinated Wrapper/Relay/Web wire gate to protocol v33 and add
  multi-account Codex Work. New Work sessions and schedules can select any
  configured profile, persist that ownership independently of the current
  default, and keep the same account across retries and wrapper restarts.
  Legacy Work rows are idempotently assigned to the upgrade-time default even
  when an earlier account-topology migration already completed. Removed
  profiles leave existing Work bound and fail closed instead of being
  reassigned; transient catalog read failures remain warnings, retain each
  failed profile's last-known
  session projection, and never trigger a silent fallback. Wrapper activation
  now snapshots both Work SQLite registries, verifies the ownership migration,
  and restores matching data before restarting old code after a failed release.
- Upgrade the coordinated Wrapper/Relay/Web gate to protocol v31. Wrapper-side
  catalog mutations now broadcast an unbuffered invalidation instead of an
  uncorrelated session list; each visible browser coalesces the hint into its
  own generation- and surface-bound list read. Streaming math recognizes
  delimiters split across deltas, paused Goal resumes retain one bounded
  objective anchor, and compact continuation no longer renders a live spinner
  beside a real interrupted terminal.
- Upgrade the coordinated Wrapper/Relay/Web wire gate to protocol v32 and add
  concurrent Codex account profiles. Each configured `CODEX_HOME` owns its own
  official daemon, catalog, controls, and history namespace; Code combines the
  sessions with account labels and filters, while Work remains on the default
  profile only. Single-account installs retain native ids and their old UI;
  multi-account cards use stable colored `default`/celestial ribbons. Local
  profile-key migrations are crash-resumable and include aliases, fork recovery,
  turn leases, controls, pins, Work ownership, and rollback checkpoints.
  Headless profiles now bootstrap their own official remote-control daemon
  instead of silently degrading to a private stdio process. OAuth-only sibling
  homes safely reuse the verified managed standalone CLI entry while retaining
  independent auth, rollout, socket, and daemon state; existing custom layouts
  are never replaced. An unavailable account control plane fails clearly, while
  single-account fallback semantics remain unchanged. An authenticated account
  whose quota read temporarily
  returns no windows is also shown as a refreshable read failure rather than a
  missing account.
- Keep Claude prompts stable across refreshes and Claude/Codex surface switches.
  Claude Code's internal `promptId` is no longer mistaken for the browser
  message id; the wrapper persists only exact native-user aliases observed
  after a generation-bound Agent SDK transcript boundary (with SDK replay as
  fallback) or a broker-owned append boundary. Learning this Claude metadata
  no longer invalidates Codex account caches. Derived Claude pages from the old
  identity model are invalidated without discarding Codex history pages. While
  an Agent SDK turn is live, transcript EOF now remains an open projection and
  the first ownership scan no longer mirrors a duplicate partial page; the real
  `ResultMessage` is the sole completion boundary. A
  narrowly-proved delayed `request_retry` branch no longer hides the already
  completed sibling tail, and entering or retrying a resident-session switch
  publishes the current lifecycle state with a fresh sequence instead of
  replaying a stale `running` frame.
- Add protocol v28 Codex account activity. The existing one-shot status read
  carries a validated, bounded 53-week daily token series, and Web exposes a
  Codex-only Desktop-style activity calendar without storing it in live replay.
  The five heat levels are relative to the visible daily peak, and localized
  compact counts keep large token totals readable.
- Add protocol v27 session-directory migration for idle Codex Code threads.
  The wrapper resumes the same native thread ID in the selected existing
  directory, preserves its deferred-query queue, and rolls back to the original
  cwd if the new resume fails. The selected cwd survives wrapper restarts;
  migration never forks or steals browser focus.
- Add requester-local confirmation for cwd-external previews under the
  coordinated protocol v30 gate. Grants are bound to the engine, space,
  session, canonical path, owner UID, device, and inode; a changed file asks
  again. User-approved files remain read-only, while successful structured
  writes can retain exact-file edit access. Relative assets in external
  Markdown resolve beside that document without becoming browser filesystem
  URLs.
- Add isolated artifact and file-activity rendering under the coordinated v30
  Wrapper/Relay/Web wire gate. HTML
  artifacts now retain document CSS and offer an explicit isolated interactive
  preview; standalone, Markdown, and conversation SVG images share one bounded
  sanitizer. Successful built-in reads can preview exact cwd-external image
  snapshots without granting directory access, and file activities use
  read/create/update/delete/move semantics instead of one generic edit icon.
- Move busy-session follow-up queues from browser memory to the always-on
  wrapper. Protocol v25 lets queued and interrupt-replacement messages continue
  as soon as the active turn ends even when every Web/PWA client is asleep or
  disconnected, and restores the authoritative queue when a client reconnects.
  Queue chips retain only bounded previews; opening one fetches its full prompt
  privately and edits it atomically in the wrapper without dropping attachments.
- Upgrade the coordinated Wrapper/Relay/Web wire gate to protocol v26 and give
  Codex `$` completion a lightweight Skills-only inventory path. Slow Apps or
  MCP discovery can no longer hide an already returned Skill catalog, while
  the full Extensions sheet retains the complete native inventory.
- Add official Codex named permission profiles as a control separate from the
  approval policy. The compact permissions sheet can select Read Only,
  Workspace, Full Access, or cwd-aware custom profiles without adding another
  composer-bar control. Protocol v24 carries the new controls across Wrapper,
  Relay, and Web.
- Add per-session Codex Web Search selection (`cached` / `live`). The override
  survives controlled reconnects and wrapper restarts without modifying the
  user's global `config.toml`.

- Upgrade Claude Agent SDK to `0.2.128` and make wrappers explicitly run the
  user's daily `~/.local/bin/claude` instead of silently selecting the SDK
  bundle, keeping Remote and terminal credentials and CLI updates aligned.
- Preserve the user's Claude subscription OAuth setting inside isolated Work
  policies, and render the built-in `AskUserQuestion` flow as its original
  single- or multi-select questions instead of a generic tool approval.
- Align busy Codex input with the official client: sending defaults to native
  `turn/steer`, queue remains available, and Stop stays an explicit separate
  action. Claude keeps its interrupt-and-send behavior.
- Page heavyweight detail from the configured safe source window inside a
  single very long turn, so the browser's 256-block presentation cap no longer
  replaces otherwise available process rows with a synthetic omission marker.
- Reject foreign shared-daemon lifecycle frames during resume binding and
  reconcile a proven inactive spontaneous turn without leaving a phantom
  running state.
- Upgrade the coordinated Wrapper/Relay/Web wire gate to protocol v22, with
  replay-safe user-question close events and multi-select answers.
- Continue an in-flight Codex task on the replacement daemon after an account
  switch, without unlocking queued messages. Active goals resume through
  Codex's native goal loop; ordinary turns use hidden contextual continuation.
  A Goal turn already running when the daemon restarts follows the same contract
  and falls back to a hidden continuation if app-server restores the Goal state
  without launching its next turn.
- Upgrade the coordinated wire contract to protocol v23 and correlate Codex
  status responses with their originating `request_id` so a delayed old-account
  snapshot cannot overwrite newer limits after a switch.
- Show the current Codex account's five-hour and weekly remaining quota beside
  context usage, with generation-safe refresh after an account switch.

## v3.0.0 — 2026-07-24

cc-remote v3 adds an isolated Cowork-style Work surface to the established
Claude Code + Codex remote control plane, while rebuilding history, native
client coexistence, multi-machine routing, mobile reliability, and release
operations.

### Code and Work

- Add separate Code / Work spaces for both Claude and Codex, with independent
  session lists, focus, directories, prompts, permissions, and recovery state.
- Add provider-scoped Work projects with file, link, and note knowledge sources,
  reusable instruction templates, and materialized per-work context.
- Add persistent one-shot, daily, and weekly schedules with run records, leases,
  heartbeats, retries, and overlap prevention.
- Keep every Work item inside a registry-owned private directory. External
  material enters only through attachments or project knowledge sources.
- List files produced by a Work item as artifacts and preview source, Markdown,
  sanitized HTML, images, PDFs, and sandbox-converted Office documents locally.

### Sessions, controls, and extensions

- Add reliable delete, rename, archive, per-message fork, ephemeral side-chat,
  queue, interrupt, and background-session control without focus stealing.
- Add native Codex compact and Review, plus isolated Git worktree forks. The
  unfinished Codex Rollback and Claude Rewind surfaces remain unavailable.
- Keep model, reasoning effort, service tier, collaboration/Plan mode,
  permissions, context, goals, status, usage, and rate limits scoped to the
  active session.
- Add live Skills, Plugins, Apps, MCP, and Hooks catalogs. Code can manage
  Skills, plugins, and Claude Hooks where supported; Codex Hooks and all Work
  extension categories remain read-only.
- Forward Claude tool approval and Codex command, file-change, user-input,
  general-permission, and MCP elicitation requests to the controlling browser.

### Local-first history

- Paint the browser's last validated IndexedDB projection before network
  validation.
- Materialize source-fingerprinted turn summaries in a rebuildable wrapper
  SQLite index.
- Load newest turns first, page older history, and fetch heavy tool/reasoning
  detail only when that turn is expanded.
- Preserve the viewport while prepending pages and converge appended sources in
  the background.
- Resolve historical image assets on demand instead of embedding them in every
  history page.

### Long Codex sessions and native lifecycle

- Read Codex rollouts backward by turn without re-uploading history to the model
  or replacing app-server-native resume and compaction state.
- Add a narrowly gated official HTTP transport fallback for oversized Codex
  Desktop + OpenAI resumes whose WebSocket closes before completion.
- Keep Codex shared-daemon CLI activity distinct from private Codex App
  ownership.
- Bind prompts, steering, commentary, tools, compaction, aborts, and completion
  to their authoritative turn so history cannot drift to the bottom.
- Mirror interrupted and externally running work without stale read-only locks
  or permanent thinking indicators.

### Devices and ownership

- Add Device Center, expiring single-use pairing codes, hashed machine
  credentials, rename/revoke controls, and online state.
- Add optional multi-user account policies that restrict each account to an
  explicit set of wrapper machines.
- Enforce account-to-machine authorization on discovery, commands, events, and
  push subscriptions.
- Scope working directories and delayed focus/rekey frames by device, surface,
  engine, socket generation, and session ownership.
- Add shared Darwin/Linux process identity scanning for native Claude ownership
  while keeping takeover limited to an exact same-user process.
- Add privacy-preserving Web Push for background completion/failure state,
  scoped by user and machine. Existing users migrate to generic notices; an
  explicit session mode adds a bounded display name and an exact validated
  device/surface/session route, never prompt, answer, path, or tool content.

### Mobile and artifact experience

- Add stable upward history pagination, local-first session switching, and
  bounded live-tail replay.
- Add on-demand conversation images and a touch-friendly lightbox with
  tap-to-close and pinch zoom.
- Support multiple image attachments, stable pending previews, and per-session
  composer drafts across session and engine switches.
- Keep Markdown relative links/images, source files, sanitized HTML, PDFs, and
  sandbox-converted Office previews inside the wrapper security boundary.
- Refresh PWA and notification assets and fix narrow-screen sheets, process
  timelines, and persistent error presentation.
- Group authenticated notification, theme, and logout actions behind an
  accessible three-dot popover on desktop and safe-area-aware sheet on mobile.
- Keep running indicators above queue/interrupt controls, preserve Claude turn
  durations, and compact repeated tool activity without hiding final replies.

### Release and operations

- Align Python, Codex `clientInfo`, Web package metadata, and the public build
  manifest on product version `3.0.0`.
- Upgrade the strict wire gate to protocol v20.
- Publish reproducible, checksummed Relay/Wrapper archives for Linux x86_64,
  Linux arm64, macOS Intel, and macOS Apple Silicon, with GitHub artifact
  attestations.
- Add a verified role bootstrap, managed Python 3.13 environments, a macOS
  LaunchAgent installer, and a Linux Wrapper systemd installer. Device
  credentials remain outside immutable releases and service definitions.
- Validate product and protocol versions together before staging or activating
  a release.
- Use immutable VPS releases, release-local virtual environments, atomic
  activation, readiness checks, and rollback.

### Upgrade notes

- v3.0.0 uses wire protocol v20. Wrapper, relay, and Web must be upgraded
  together; mixed protocol versions are rejected.
- Hard-refresh already-open browser tabs after deployment so they load the v3
  hashed assets and rebuild their local projection against protocol v20.
- Keep runtime secrets and machine state outside release directories. Do not
  replace `.env`, `~/.cc-remote`, Claude transcripts, or Codex rollouts.
- Claude integration remains pinned to `claude-agent-sdk==0.2.119`.
- History browsing remains a local read: it does not resume Claude/Codex or
  create a model turn.
