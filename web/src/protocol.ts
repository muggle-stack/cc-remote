// Mirror of cc_remote/protocol.py. Kept in sync manually (generate later).

export type State = "idle" | "running" | "interrupting" | "draining";
export type Engine = "claude" | "codex" | "dsh" | "antigravity";
export const ENGINE_LABELS: Record<Engine, string> = {
  claude: "Claude", codex: "Codex", dsh: "DSH", antigravity: "Gemini",
};
export const isCodeOnlyEngine = (engine: Engine): boolean => engine === "dsh" || engine === "antigravity";
export type Space = "code" | "work";
export type RestoreMode = "conversation" | "files" | "both";
export type RestoreOutcome = "succeeded" | "failed" | "skipped";
export type AssistantChannel = "unknown" | "thinking" | "commentary" | "final";
export type ToolCategory = "tool" | "command" | "file" | "mcp" | "agent" | "server_tool" | "web_search";
export type ProcessKind = "reasoning" | "plan" | "command" | "file_change" | "mcp" | "agent" | "hook" | "server_tool" | "web_search" | "task" | "terminal" | "model" | "safety" | "diff" | "compaction";
export type ProcessPhase = "start" | "update" | "end" | "snapshot";
export type ProcessStatus = "pending" | "running" | "succeeded" | "failed" | "declined" | "cancelled" | "interrupted" | "unknown";
export type ProcessAppendTarget = "summary" | "detail" | "output" | "diff" | "progress";
export type CodexThreadStatus = "notLoaded" | "idle" | "systemError" | "active";
export type EffortLevel = "none" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max" | "ultra" | "persistent";
export type AutoCompactMode = "inherit" | "auto" | "custom";
export type AutoCompactPhase = "stable" | "waiting_terminal" | "compacting" | "reconnecting" | "blocked";
export type PermissionMode = "default" | "acceptEdits" | "plan" | "auto" | "bypassPermissions" | "never" | "on-request" | "untrusted";
export type CollaborationModeName = "default" | "plan";
export type ControlMode = "remote" | "codex_shared" | "claude_broker" | "external_cli" | "agent_view" | "desktop";
export type WriteState = "writable" | "read_only" | "takeover_pending" | "input_busy";
// Native model/list supplies the allowed tier ids; the Wrapper validates them.
export type ServiceTier = string;
export type DiffTheme = "light" | "dark";
export type CodexPermissionMode = "never" | "on-request" | "untrusted";
export type CodexPermissionProfileId = string;
export type CodexServiceTier = string;
export type CodexWebSearchMode = "cached" | "live";
export type NoticeSeverity = "info" | "warning";
export type NoticeCategory = "runtime" | "guardian" | "config" | "deprecation" | "security" | "rate_limit";
export type RateLimitResetOutcome = "reset" | "nothingToReset" | "noCredit" | "alreadyRedeemed" | "unknown";

interface Base {
  v: number;
  type: string;
  ts: number;
  sid?: string | null;
  seq?: number | null;
  to?: string | null;
  route_id?: string | null;
  cmd_id?: string | null;
  client_id?: string | null;
  owner_id?: string | null;
}

export interface Hello extends Base {
  type: "hello";
  discover_engines?: boolean;
  role: "client" | "wrapper";
  client_id?: string | null;
  machine_id?: string | null;
  last_seq?: number | null;
  cursors?: Record<string, number> | null;
  generations?: Record<string, string> | null;
  cc_session_id?: string | null;
  state?: State | null;
  buffer_head_seq?: number | null;
  buffer_tail_seq?: number | null;
  wrapper_generation?: string | null;
}
export interface QueryImg { media_type: "image/png" | "image/jpeg" | "image/jpg" | "image/webp"; data: string }
export type ChatMediaType = "audio/wav" | "audio/mpeg" | "audio/mp4" | "audio/ogg" | "audio/webm"
  | "video/mp4" | "video/webm" | "video/quicktime";
export interface UserFileMeta { filename: string; media_id?: string; media_type?: ChatMediaType; size?: number }
export interface QueryFile extends UserFileMeta { data?: string; upload_id?: string }
export interface Query extends Base { type: "query"; prompt: string; msg_id: string; images?: QueryImg[] | null; files?: QueryFile[] | null; delivery?: "immediate" | "queue" | "replace" }
export interface CancelQueuedQuery extends Base { type: "cancel_queued_query"; sid: string; msg_id: string; cmd_id: string; client_id: string }
export interface ReorderQueuedQueries extends Base { type: "reorder_queued_queries"; sid: string; cmd_id: string; client_id: string; expected: string[]; order: string[] }
export interface GetQueuedQuery extends Base { type: "get_queued_query"; sid: string; msg_id: string; cmd_id: string; client_id: string }
export interface QueuedQueryDetail extends Base {
  type: "queued_query_detail";
  sid: string;
  msg_id: string;
  request_id: string;
  prompt?: string | null;
  kind?: "queue" | "replace" | null;
  image_count: number;
  file_count: number;
  error?: string | null;
}
export interface UpdateQueuedQuery extends Base { type: "update_queued_query"; sid: string; msg_id: string; prompt: string; cmd_id: string; client_id: string }
export interface QueuedQueryUpdated extends Base { type: "queued_query_updated"; sid: string; msg_id: string; request_id: string; updated: boolean; error?: string | null }
export interface QueuedQueryInfo {
  msg_id: string;
  kind: "queue" | "replace";
  prompt_preview: string;
  image_count: number;
  file_count: number;
  retained_bytes: number;
  error?: string | null;
}
export type QueuedQueryWaitReason = "claude_background_tasks";
export interface QueryQueueState extends Base {
  type: "query_queue";
  items: QueuedQueryInfo[];
  wait_reason?: QueuedQueryWaitReason | null;
  total_count: number;
  total_bytes: number;
}
export interface Steer extends Base { type: "steer"; sid: string; cmd_id: string; client_id: string; prompt: string; msg_id: string; images?: QueryImg[] | null; files?: QueryFile[] | null }
export interface StopBackgroundAgent extends Base { type: "stop_background_agent"; sid: string; cmd_id: string; run_id: string; stop_id: string }
export interface Interrupt extends Base { type: "interrupt" }
export interface Takeover extends Base { type: "takeover"; sid: string; cmd_id: string }
export interface TakeoverState extends Base { type: "takeover_state"; pending: boolean; message?: string | null }
export interface SessionControl extends Base {
  type: "session_control";
  control_mode: ControlMode;
  write_state: WriteState;
  terminal_attached: boolean;
  reason?: string | null;
  generation?: string | null;
  revision: number;
  /** Display capability only; it does not mean migration is pre-authorized. */
  can_takeover?: boolean | null;
}
export interface SetModel extends Base { type: "set_model"; model: string }
export interface SetEffort extends Base { type: "set_effort"; effort: EffortLevel }
export interface SetCodexContext extends Base { type: "set_codex_context"; max_context_tokens?: number | null }
export interface BrowseFiles extends Base {
  type: "browse_files"; request_id: string; path?: string; offset?: number;
  limit?: number; hidden?: boolean; revision?: string | null;
}
export interface SetAutoCompact extends Base {
  type: "set_auto_compact";
  mode: AutoCompactMode;
  threshold_tokens?: number | null;
}
export interface SetServiceTier extends Base { type: "set_service_tier"; service_tier: ServiceTier }
export interface SetCollaborationMode extends Base { type: "set_collaboration_mode"; mode: CollaborationModeName }
export interface Ping extends Base { type: "ping"; n: number }
export interface Pong extends Base { type: "pong"; n: number }
export interface CommandAck extends Base { type: "command_ack"; cmd_id: string; client_id: string }
export interface ReplayStart extends Base { type: "replay_start"; from_seq: number; to_seq: number; truncated: boolean; rebuild?: boolean; generation?: string | null }
export interface ReplayEnd extends Base { type: "replay_end"; to_seq: number; truncated: boolean; turn_usage?: TurnUsage[] }
export interface TokenUsage { input_tokens?: number | null; output_tokens?: number | null; cache_read_tokens?: number | null; cache_write_tokens?: number | null; thought_tokens?: number | null }
export interface TurnUsage extends Base { type: "turn_usage"; turn_id: string; usage: TokenUsage }
export interface Snapshot extends Base { type: "snapshot"; cc_session_id?: string | null; state: State; tail_text: string; cwd?: string | null; generation?: string | null; control?: SessionControl | null; turn_usage?: TurnUsage[] }
export interface StateEvent extends Base {
  type: "state";
  state: State;
  phase?: "retrying" | "waiting" | null;
  detail?: string | null;
  msg_id?: string | null;
  continuation?: boolean;
}
export interface Model extends Base { type: "model"; model: string }
export interface Effort extends Base { type: "effort"; effort: string }
export interface AutoCompact extends Base {
  type: "auto_compact";
  mode: AutoCompactMode;
  threshold_tokens?: number | null;
  applied_mode?: AutoCompactMode | null;
  applied_threshold_tokens?: number | null;
  pending: boolean;
  phase: AutoCompactPhase;
  mutable: boolean;
  error?: string | null;
}
export interface Fast extends Base { type: "fast"; on: boolean; tier?: string | null }
export interface CollaborationMode extends Base { type: "collaboration_mode"; mode: CollaborationModeName }
export interface OpenBtw extends Base { type: "open_btw"; request_id: string; client_id?: string }
export interface CloseBtw extends Base { type: "close_btw" }
export interface SyncBtw extends Base { type: "sync_btw"; cursor?: number | null; generation?: string | null }
export interface BtwOpened extends Base { type: "btw_opened"; request_id: string; btw_sid: string; parent_sid: string; engine: Engine; created_at: number; revision: number }
export interface BtwSessionInfo { btw_sid: string; parent_sid: string; engine: Engine; created_at: number; state?: State }
export interface BtwSync extends Base { type: "btw_sync"; generation: string; revision: number; sessions: BtwSessionInfo[] }
export interface BtwClosed extends Base { type: "btw_closed"; btw_sid: string; parent_sid: string; revision: number }
export interface ForkSession extends Base {
  type: "fork_session";
  session_id: string;
  request_id: string;
  last_turn_id?: string;
}
export interface ForkSessionWorktree extends Base {
  type: "fork_session_worktree";
  session_id: string;
  name?: string | null;
  request_id: string;
  last_turn_id?: string | null;
}
export interface SessionForked extends Base {
  type: "session_forked";
  parent_session_id: string;
  session_id: string;
  cwd: string;
  git_branch?: string | null;
  request_id: string;
  last_turn_id?: string | null;
  target: "same_cwd" | "worktree";
}
export interface MigrateSession extends Base {
  type: "migrate_session";
  session_id: string;
  cwd: string;
  request_id: string;
}
export interface SessionMigrated extends Base {
  type: "session_migrated";
  session_id: string;
  previous_cwd: string;
  cwd: string;
  request_id: string;
}
export interface TimedMessage { task_id: string; title: string; scheduled_at: number }
export interface TimedTaskInfo {
  task_id: string; title: string; next_message_at: number; interval_seconds: number;
  sent_count: number; total_count: number; valid_until: number;
}
export interface UserMsg extends Base { type: "user_msg"; source_thread_id?: string | null; msg_id: string; client_msg_id?: string | null; timed_task?: TimedMessage | null; prompt: string; images?: QueryImg[] | null; files?: UserFileMeta[] | null }
export interface TurnSteered extends Base { type: "turn_steered"; source_thread_id?: string | null; preserve_open_tools?: boolean; msg_id: string; turn_id: string; prompt: string; images?: QueryImg[] | null; files?: UserFileMeta[] | null }
export interface AssistantMsgStart extends Base { type: "assistant_msg_start"; message_id: string; turn_id?: string | null; background?: boolean | null; channel?: AssistantChannel }
export interface Delta extends Base { replace?: boolean; type: "delta"; message_id: string; turn_id?: string | null; background?: boolean | null; text: string; channel?: AssistantChannel }
export interface ToolUse extends Base {
  type: "tool_use";
  message_id: string;
  tool_use_id: string;
  turn_id?: string | null;
  background?: boolean | null;
  tool: string;
  input: Record<string, unknown>;
  category?: ToolCategory;
  title?: string | null;
  parent_id?: string | null;
  server?: string | null;
}
export interface ToolDelta extends Base {
  type: "tool_delta";
  tool_use_id: string;
  turn_id?: string | null;
  background?: boolean | null;
  stream: "progress" | "output" | "diff" | "summary" | "terminal";
  delta: string;
}
export interface ToolResult extends Base {
  type: "tool_result";
  tool_use_id: string;
  turn_id?: string | null;
  background?: boolean | null;
  content: string;
  is_error: boolean;
  truncated?: boolean | null;
  status?: ProcessStatus | null;
  summary?: string | null;
  diff?: string | null;
  diff_source?: "native" | "fragment" | null;
  diff_truncated?: boolean | null;
  exit_code?: number | null;
  duration_ms?: number | null;
}
export interface AsyncQuestionSpec { title: string; options?: string[] | null }
export interface AssistantMsgEnd extends Base { type: "assistant_msg_end"; message_id: string; canonical_message_id?: string | null; turn_id?: string | null; background?: boolean | null; channel?: AssistantChannel; delivery?: "async" | null; questions?: AsyncQuestionSpec[] | null; notification_context?: TurnNotificationContext | null }
export interface ProcessEvent extends Base {
  type: "process";
  item_id: string;
  kind: ProcessKind;
  phase: ProcessPhase;
  status: ProcessStatus;
  turn_id?: string | null;
  parent_id?: string | null;
  title: string;
  summary?: string | null;
  detail?: string | null;
  input?: Record<string, unknown> | null;
  output?: string | null;
  diff?: string | null;
  progress?: string | null;
  append_to?: ProcessAppendTarget | null;
  delta?: string | null;
  server?: string | null;
  tool?: string | null;
  command?: string | null;
  cwd?: string | null;
  exit_code?: number | null;
  duration_ms?: number | null;
  truncated?: boolean | null;
  background?: boolean | null;
}
export interface BackgroundProcessItem {
  stop_id?: string | null;
  item_id: string;
  kind: "agent" | "task";
  status: ProcessStatus;
  task_notification?: "pending" | "accepted" | null;
  turn_id?: string | null;
  parent_id?: string | null;
  title: string;
  summary?: string | null;
  progress?: string | null;
  command?: string | null;
  cwd?: string | null;
  started_at?: number | null;
  updated_at?: number | null;
}
export const MAX_BACKGROUND_PROCESS_ITEMS = 64;
/** Authoritative replace-level snapshot. An empty list clears stale cards. */
export interface BackgroundProcessSync extends Base {
  type: "background_process_sync";
  generation?: string | null;
  items: BackgroundProcessItem[];
}
export interface PlanEntry { step: string; status: "pending" | "inProgress" | "completed" }
export interface TurnPlan extends Base { type: "turn_plan"; item_id: string; turn_id?: string | null; explanation?: string | null; plan: PlanEntry[] }
export interface TurnDiff extends Base { type: "turn_diff"; item_id: string; turn_id?: string | null; diff: string; truncated?: boolean | null }
export interface TurnFileChange { path: string; state: "pending" | "available" | "unavailable"; additions?: number | null; deletions?: number | null; reason?: string | null }
export interface TurnChangeSummary { revision: string; files: TurnFileChange[]; total_files?: number | null; total_additions?: number | null; total_deletions?: number | null; next_offset?: number | null; truncated?: boolean | null }
export interface TurnFileChanges extends Base { type: "turn_file_changes"; turn_id: string; changes: TurnChangeSummary }
export interface TurnFileChangesPage extends Base { type: "turn_file_changes_page"; engine: Engine; turn_id: string; revision: string; offset: number; files: TurnFileChange[]; total_files: number; next_offset?: number | null; request_id?: string | null }
export interface GetTurnFileChanges extends Base { type: "get_turn_file_changes"; sid: string; engine: Engine; turn_id: string; revision: string; offset?: number; limit?: number }
export type TurnContinuation = "subagent";
export interface TurnBinding extends Base { type: "turn_binding"; msg_id: string; turn_id: string; autonomous?: boolean; continuation?: TurnContinuation | null }
export interface TurnResult { subtype: string; antigravity_fork_point?: string; dsh_turn?: number; duration_ms: number; is_error: boolean; total_cost_usd?: number | null; num_turns?: number | null; background_tool_ids?: string[] | null }
export interface TurnNotificationContext { engine: Engine; space: Space; display_name?: string | null; parent_session_id?: string | null }
export interface TurnEnd extends Base { type: "turn_end"; result: TurnResult; turn_id?: string | null; checkpoint_id?: string | null; notification_context?: TurnNotificationContext | null }
export interface ErrorMsg extends Base {
  type: "error";
  code: string;
  message: string;
  request_id?: string | null;
  msg_id?: string | null;
}
export interface WrapperDisconnected extends Base { type: "wrapper_disconnected" }
export interface WrapperReconnected extends Base { type: "wrapper_reconnected"; cc_session_id?: string | null; state: State; generation?: string | null }

// sessions
export interface CodexProfileInfo {
  id: string;
  label: string;
  error?: string | null;
}
export interface AntigravityProfileInfo {
  id: string;
  label: string;
  error?: string | null;
}
export interface ClaudeProfileInfo {
  id: string;
  label: string;
  error?: string | null;
}
export interface SessionInfo {
  session_id: string;
  timed_tasks?: TimedTaskInfo[];
  summary?: string | null;
  last_modified?: string | null;
  first_prompt?: string | null;
  git_branch?: string | null;
  cwd?: string | null;
  tag?: string | null;
  pinned?: boolean;
  state?: State | null;
  engine?: Engine | null;
  forked_from_id?: string | null;
  codex_status?: CodexThreadStatus | null;
  space?: Space | null;
  work_id?: string | null;
  native_session_id?: string | null;
  antigravity_profile_id?: string | null;
  antigravity_can_fork?: boolean;
  antigravity_can_fork_turn?: boolean;
  claude_profile_id?: string | null;
  claude_profile_label?: string | null;
  codex_profile_id?: string | null;
  codex_profile_label?: string | null;
  completion_id?: string | null;
  completion_unread?: boolean | null;
  completion_revision?: number | null;
  /** Browser-only row used while the native fork catalog catches up. */
  provisional_fork?: boolean;
}
export interface ListSessions extends Base { type: "list_sessions"; engine?: Engine; space?: Space }
export interface SwitchSession extends Base { type: "switch_session"; session_id: string; engine?: Engine; space?: Space }
export interface NewSession extends Base {
  type: "new_session";
  dsh_permission?: string | null;
  dsh_agent_preset?: string | null;
  dsh_workspace_id?: string | null;
  dsh_effort?: string | null;
  antigravity_mode?: string | null;
  antigravity_effort?: string | null;
  request_id?: string | null;
  cwd?: string | null;
  engine?: Engine;
  antigravity_profile_id?: string | null;
  claude_profile_id?: string | null;
  codex_profile_id?: string | null;
  space?: Space;
  project_id?: string | null;
  model?: string | null;
  effort?: string | null;
  auto_compact_mode?: AutoCompactMode | null;
  auto_compact_threshold_tokens?: number | null;
  collaboration_mode?: CollaborationModeName | null;
  permission_mode?: PermissionMode | null;
  permission_profile?: CodexPermissionProfileId | null;
  web_search?: CodexWebSearchMode | null;
  service_tier?: CodexServiceTier | null;
  prompt?: string | null;
  msg_id?: string | null;
  images?: QueryImg[] | null;
  files?: QueryFile[] | null;
}
export interface SessionList extends Base { type: "session_list"; engine: Engine; space?: Space; request_id?: string | null; sessions: SessionInfo[]; claude_profiles?: ClaudeProfileInfo[]; default_claude_profile_id?: string | null; codex_profiles?: CodexProfileInfo[]; default_codex_profile_id?: string | null; antigravity_profiles?: AntigravityProfileInfo[] }
export interface SessionListInvalidated extends Base { type: "session_list_invalidated"; engine: Engine; space?: Space }
export interface SessionActivity extends Base { type: "session_activity"; engine: Engine; session_id: string; state: State }
export interface SessionFocus extends Base { type: "session_focus"; session_id: string; cwd?: string | null; request_id?: string | null }
// NON-focusing re-key: a temp-keyed new session captured its real cc id. Rename
// the runtime old_key -> session_id + migrate the cursor; focus only follows if
// we were already viewing old_key. Prevents focus-steal by background sessions.
export interface SessionRekey extends Base { type: "session_rekey"; old_key: string; session_id: string; cwd?: string | null }
export interface RenameSession extends Base { type: "rename_session"; session_id: string; title: string; engine?: Engine; space?: Space }
export interface ArchiveSession extends Base { type: "archive_session"; session_id: string; archived: boolean; engine?: Engine; space?: Space }
export interface PinSession extends Base { type: "pin_session"; session_id: string; pinned: boolean; engine?: Engine; space?: Space }
export interface DeleteWorkSession extends Base { type: "delete_work_session"; session_id: string; engine: Engine; space?: "work" }
export interface DeleteSession extends Base { type: "delete_session"; session_id: string; engine: Engine; space?: Space }
export interface DirectoryActionScope { engine: "claude" | "codex"; cwd: string; profile_id?: string | null; action: "archive" | "delete" }
export interface PrepareDirectoryAction extends Base {
  type: "prepare_directory_action"; engine: "claude" | "codex"; cwd: string;
  profile_id?: string | null; action: "archive" | "delete";
}
export interface RunDirectoryAction extends Base { type: "run_directory_action"; plan_id: string }
export interface DirectoryActionPlan extends Base {
  type: "directory_action_plan"; request_id: string; plan_id: string;
  engine: "claude" | "codex"; cwd: string; action: "archive" | "delete"; profiles: string[];
  total: number; eligible: number; archived: number; skipped: number; expires_at: number;
}
export interface DirectoryActionProgress extends Base {
  type: "directory_action_progress"; request_id: string; plan_id: string; engine: "claude" | "codex";
  total: number; succeeded: number; skipped: number; failed: number; done: boolean; errors: string[];
}
export interface RollbackSession extends Base {
  type: "rollback_session";
  session_id: string;
  engine: Engine;
  space?: "code";
  restore?: RestoreMode;
  num_turns?: number;
  checkpoint_id?: string | null;
  latest_user_message_id?: string | null;
}
export interface GetRewindPreview extends Base {
  type: "get_rewind_preview";
  session_id: string;
  checkpoint_id: string;
}
export interface RewindPreview extends Base {
  type: "rewind_preview";
  request_id?: string | null;
  session_id: string;
  checkpoint_id: string;
  available: boolean;
  files_available: boolean;
  latest_user_message_id?: string | null;
  num_turns: number;
  prompt: string;
  detail?: string | null;
}
export interface RollbackResult extends Base {
  type: "rollback_result";
  request_id?: string | null;
  session_id: string;
  engine: Engine;
  restore: RestoreMode;
  conversation: RestoreOutcome;
  files: RestoreOutcome;
  restored_turns: number;
  conflicts: string[];
  prefill_text?: string | null;
  detail?: string | null;
}
export interface CompactSession extends Base { type: "compact_session"; session_id: string; engine?: Engine; space?: "code" }
export interface StartReview extends Base { type: "start_review"; session_id: string; engine?: "codex"; space?: "code"; target: "uncommittedChanges" | "baseBranch" | "commit" | "custom"; value?: string | null }
export interface GetWorkDashboard extends Base { type: "get_work_dashboard"; engine?: Engine }
export interface CreateWorkProject extends Base { type: "create_work_project"; engine?: Engine; name: string; description?: string }
export interface DeleteWorkProject extends Base { type: "delete_work_project"; engine?: Engine; project_id: string }
export interface AddWorkSource extends Base { type: "add_work_source"; engine?: Engine; project_id: string; kind: "file" | "link" | "note"; title: string; uri?: string | null; file?: QueryFile | null }
export interface DeleteWorkSource extends Base { type: "delete_work_source"; engine?: Engine; source_id: string }
export interface CreateWorkPlugin extends Base { type: "create_work_plugin"; engine?: Engine; project_id?: string | null; name: string; instructions: string }
export interface DeleteWorkPlugin extends Base { type: "delete_work_plugin"; engine?: Engine; plugin_id: string }
export interface CreateWorkSchedule extends Base { type: "create_work_schedule"; engine?: Engine; project_id?: string | null; claude_profile_id?: string | null; codex_profile_id?: string | null; title: string; prompt: string; next_run_at: number; repeat_seconds?: number | null }
export interface DeleteWorkSchedule extends Base { type: "delete_work_schedule"; engine?: Engine; schedule_id: string }
export interface GetWorkArtifacts extends Base { type: "get_work_artifacts"; engine?: Engine; session_id: string }
export interface WorkArtifactInfo { path: string; size: number; modified_at: number; kind: "document" | "spreadsheet" | "presentation" | "image" | "pdf" | "file"; previewable: boolean }
export interface WorkArtifacts extends Base { type: "work_artifacts"; engine: Engine; session_id: string; artifacts: WorkArtifactInfo[] }
export interface WorkProjectInfo { project_id: string; name: string; description: string; created_at: number; updated_at: number }
export interface WorkSourceInfo { source_id: string; project_id: string; kind: "file" | "link" | "note"; title: string; uri?: string | null; created_at: number }
export interface WorkPluginInfo { plugin_id: string; project_id?: string | null; name: string; instructions: string; enabled: boolean; created_at: number; updated_at: number }
export interface WorkScheduleInfo { schedule_id: string; project_id?: string | null; claude_profile_id?: string | null; codex_profile_id?: string | null; title: string; prompt: string; next_run_at: number; repeat_seconds?: number | null; enabled: boolean; last_run_at?: number | null; last_session_id?: string | null; last_error?: string | null; last_run_id?: string | null; last_run_status?: "queued" | "claimed" | "running" | "succeeded" | "failed" | null; last_run_attempt?: number | null; created_at: number; updated_at: number }
export interface WorkDashboard extends Base { type: "work_dashboard"; engine: Engine; projects: WorkProjectInfo[]; sources: WorkSourceInfo[]; plugins: WorkPluginInfo[]; schedules: WorkScheduleInfo[] }
export interface DirEntry { name: string; path: string }
export interface ListDir extends Base { type: "list_dir"; path?: string | null }
export interface DirList extends Base { type: "dir_list"; path: string; parent?: string | null; dirs: DirEntry[]; request_id?: string | null }
export interface SetPerm extends Base { type: "set_perm"; mode: PermissionMode }
export interface Perm extends Base { type: "perm"; mode: string }
export interface PermissionProfileInfo {
  id: CodexPermissionProfileId;
  description?: string | null;
  allowed: boolean;
}
export interface GetPermissionProfiles extends Base {
  type: "get_permission_profiles";
  client_id?: string | null;
  cwd?: string | null;
  codex_profile_id?: string | null;
}
export interface PermissionProfiles extends Base {
  type: "permission_profiles";
  profiles: PermissionProfileInfo[];
  request_id?: string | null;
  cwd?: string | null;
  codex_profile_id?: string | null;
}
export interface SetPermissionProfile extends Base {
  type: "set_permission_profile";
  profile: CodexPermissionProfileId;
}
export interface PermissionProfile extends Base {
  type: "permission_profile";
  profile?: CodexPermissionProfileId | null;
}
export interface SetWebSearch extends Base {
  type: "set_web_search";
  mode: CodexWebSearchMode;
}
export interface WebSearch extends Base {
  type: "web_search";
  mode: CodexWebSearchMode;
}
export interface GetContext extends Base {
  type: "get_context";
  refresh?: boolean;
}
export interface GetDiff extends Base { type: "get_diff"; file: string; theme?: DiffTheme; turn_id?: string | null; revision?: string | null; engine?: Engine | null }
export interface DiffReport extends Base { type: "diff_report"; file: string; diff: string; request_id?: string }
export interface SessionArtifactInfo {
  id: string; name: string; path: string; source: "upload" | "delivered";
  kind: "image" | "document" | "file"; created_at: number; size: number; available: boolean;
}
export interface GetSessionArtifacts extends Base {
  type: "get_session_artifacts"; engine: Engine; space?: Space; request_id: string;
  before?: number | null; scan_history?: boolean; history_before?: string | null;
}
export interface GetSessionArtifactPreview extends Base {
  type: "get_session_artifact_preview"; engine: Engine; space?: Space;
  artifact_id: string; request_id: string;
  variant?: "full" | "thumbnail";
}
export interface SessionArtifacts extends Base {
  type: "session_artifacts"; request_id: string; entries: SessionArtifactInfo[];
  next_before?: number | null; has_more: boolean; history_before?: string | null; history_more: boolean; error?: string | null;
}
export interface GetFilePreview extends Base { type: "get_file_preview"; path: string; request_id: string }
export type FilePreviewFormat = "markdown" | "text" | "html" | "image" | "pdf" | "audio" | "video" | "spreadsheet" | "presentation" | "document" | "stl";
export interface FilePreview extends Base { type: "file_preview"; directory?: boolean; path: string; request_id: string; format: FilePreviewFormat; content: string; media_type?: "image/png" | "image/jpeg" | "image/gif" | "image/webp" | "image/avif" | "image/svg+xml" | "application/pdf" | "audio/wav" | "audio/mpeg" | "audio/mp4" | "audio/aac" | "audio/flac" | "audio/ogg" | "audio/webm" | "video/mp4" | "video/webm" | "model/stl" | "application/vnd.openxmlformats-officedocument.presentationml.presentation" | "application/vnd.openxmlformats-officedocument.wordprocessingml.document" | null; media_id?: string | null; data?: string | null; converted_from?: string | null; size: number; truncated: boolean; mtime_ns: string; revision?: string | null; writable?: boolean; error?: string | null }
export interface SaveMarkdown extends Base { type: "save_markdown"; path: string; request_id: string; content: string; expected_size: number; expected_mtime_ns: string; expected_revision: string }
export interface FileSaveResult extends Base { type: "file_save_result"; path: string; request_id: string; status: "saved" | "conflict" | "error"; size: number; mtime_ns: string; revision?: string | null; error?: string | null }
export interface GetPreviewAsset extends Base { type: "get_preview_asset"; path: string; preview_id: string; request_id: string }
export interface PreviewAsset extends Base { type: "preview_asset"; path: string; preview_id: string; request_id: string; media_type?: "image/png" | "image/jpeg" | "image/gif" | "image/webp" | "image/avif" | "image/svg+xml" | null; data?: string | null; error?: string | null }
export type PreviewAuthorizationOperation = "file_preview" | "preview_asset";
export interface PreviewAuthorizationRequired extends Base { type: "preview_authorization_required"; authorization_id: string; request_id: string; operation: PreviewAuthorizationOperation; path: string; resolved_path: string; format: FilePreviewFormat; preview_id?: string | null }
export interface AuthorizePreview extends Base { type: "authorize_preview"; authorization_id: string; request_id: string; decision: "allow" | "deny" }
export interface PreviewAuthorizationResult extends Base { type: "preview_authorization_result"; authorization_id: string; request_id: string; operation?: PreviewAuthorizationOperation | null; path?: string | null; status: "granted" | "denied" | "expired" | "changed" | "error"; preview_id?: string | null; error?: string | null }
// On-demand bulk history: fetched once when a session is opened (like a web
// chat's GET /conversation) instead of replaying the ring buffer on every hello.
export interface GetHistory extends Base { type: "get_history"; session_id: string; client_id?: string | null; cwd?: string | null; before?: string | null; limit?: number | null; detail?: "summary" | "full" }
// `external`: this session's transcript is being appended to by a native `claude`/
// `codex` in the user's terminal. The wrapper mirrors those appends by broadcasting
// a fresh History; we render the session read-only (a cc session has one owner).
export interface ConversationImageRef { image_id: string; media_type: QueryImg["media_type"]; width: number; height: number; byte_size: number }
export type ProcessDetailState = "none" | "present" | "unknown";
export type TurnDetailReason = "process" | "prompt_truncated" | "answer_truncated" | "image_deferred";
export interface SessionMessageReceipt { itemId: string; threadId: string; status: "sending" | "queued" | "sent" | "failed" }
export interface ResponseProcessSummary { id: string; background: boolean; answerId?: string | null; questionToolIds?: string[] | null; itemCount: number; startedTs?: number | null; doneTs?: number | null }
export interface ClaudeQuestionSummary {
  toolUseId: string;
  kind: "single" | "batch" | "native";
  questions: string[];
  answers?: string[][] | null;
  startedTs?: number | null;
  reply?: string | null;
  failed?: boolean;
  truncated?: boolean;
}
export interface ConversationTurn { claudeLastCommentary?: string | null; claudeQuestions?: ClaudeQuestionSummary[] | null; dshTurn?: number; tokenUsage?: TokenUsage | null; responseProcesses?: ResponseProcessSummary[] | null; continuation?: TurnContinuation | null; sessionMessages?: SessionMessageReceipt[] | null; id: string; sourceThreadId?: string | null; timedTask?: TimedMessage | null; clientMsgId?: string | null; prompt: string; blocks: unknown[]; done: boolean; forkPointId?: string | null; checkpointId?: string | null; interrupted?: boolean | null; error?: string | null; images?: QueryImg[] | null; imageRefs?: ConversationImageRef[] | null; files?: QueryFile[] | null; ts?: number | null; doneTs?: number | null; durationMs?: number | null; processDetailState?: ProcessDetailState; detailReasons?: TurnDetailReason[]; processStartedTs?: number | null; processDoneTs?: number | null; detailEventCount: number; detailLoaded: boolean; fileChanges?: TurnChangeSummary | null }
export interface CodexTerminalFence { turn_id: string; status: "completed" | "interrupted" | "failed"; duration_ms?: number | null; completed_at?: number | null }
export interface History extends Base { type: "history"; session_id: string; revision: string; generation?: string | null; continuity_revision?: string | null; build_seq?: number; live_seq?: number | null; authoritative?: boolean; error?: string | null; events: ServerEvent[]; turns?: ConversationTurn[]; detail?: "summary" | "full"; has_more: boolean; oldest_id?: string | null; newest_id?: string | null; before?: string | null; control?: SessionControl | null; external?: boolean; takeover_pending?: boolean; in_progress?: boolean; compaction_continuation_turn_ids?: string[]; terminal_fences?: CodexTerminalFence[]; reset?: boolean }
export interface SearchSessions extends Base {
  type: "search_sessions";
  engine: Exclude<Engine, "dsh">;
  space: Space;
  request_id: string;
  query: string;
  session_ids: string[];
  include_archived?: boolean;
}
export interface SessionSearchHit {
  turn_id: string;
  client_msg_id?: string | null;
  question: string;
  answer: string;
}
export interface SessionSearchResult extends Base {
  type: "session_search_result";
  engine: Engine;
  space: Space;
  request_id: string;
  status: "match" | "complete" | "unsupported" | "busy";
  session_id?: string | null;
  hits: SessionSearchHit[];
  scanned: number;
  incomplete: number;
  catalog_stale?: boolean;
}
export interface GetTurnNavigation extends Base {
  type: "get_turn_navigation";
  session_id: string;
  request_id: string;
  revision: string;
  before: string;
  client_id?: string | null;
  cwd?: string | null;
  limit?: number | null;
  archive?: boolean;
  archive_ack?: number;
}
export interface TurnNavigationPage {
  before: string;
  limit: number;
  entries: { id: string; client_msg_id?: string | null; question: string; answer: string }[];
}
export interface TurnNavigation extends Base {
  type: "turn_navigation";
  session_id: string;
  request_id: string;
  revision: string;
  generation?: string | null;
  status: "page" | "archive" | "complete" | "history" | "unsupported" | "error";
  page?: TurnNavigationPage | null;
  history?: History | null;
  archive_turns?: ConversationTurn[];
  archive_wait?: boolean;
  archive_total?: number;
}
export interface GetTurnDetail extends Base { type: "get_turn_detail"; session_id: string; turn_id: string; client_id?: string | null; revision?: string | null; before?: string | null; limit?: number | null }
export interface TurnDetail extends Base { type: "turn_detail"; session_id: string; turn_id: string; revision: string; authoritative?: boolean; error?: string | null; reset_required?: boolean; events: ServerEvent[]; has_more?: boolean; oldest_cursor?: string | null; has_newer?: boolean; newer_cursor?: string | null; before?: string | null }
export interface AgentRuntimeSettings { model?: string | null; effort?: string | null }
export type ResourceMode = "performance" | "balanced" | "low_memory";
export interface GetResourceProfile extends Base {
  type: "get_resource_profile"; request_id: string;
}
export interface SetResourceProfile extends Base {
  type: "set_resource_profile"; request_id: string; mode: ResourceMode;
  claude_idle_reclaim?: boolean;
}
export interface ResourceProfile extends Base {
  type: "resource_profile"; request_id?: string | null; mode?: ResourceMode | null;
  replay_bytes?: number | null; detail_bytes?: number | null; prefetch?: boolean | null;
  claude_idle_reclaim?: boolean | null; claude_idle_seconds?: number | null;
  claude_sleeping?: number | null; claude_unconfirmed?: number | null;
  error?: string | null;
}
export interface GetAgentSettings extends Base { type: "get_agent_settings"; session_id: string; request_id: string; run_ids: string[] }
export interface AgentSettings extends Base {
  type: "agent_settings"; session_id: string; request_id: string;
  items: Record<string, AgentRuntimeSettings>; scanning?: string[]; unsupported?: boolean;
}
export interface GetAgentDetail extends Base { type: "get_agent_detail"; session_id: string; run_id: string; request_id: string; client_id?: string | null; revision?: string | null; detail_revision?: string | null; before?: string | null; limit?: number | null }
export interface AgentDetail extends Base { type: "agent_detail"; session_id: string; run_id: string; request_id?: string | null; revision: string; detail_revision: string; authoritative?: boolean; live?: boolean; title: string; parent_run_id?: string | null; status: ProcessStatus; error?: string | null; events: ServerEvent[]; through_seq: number; has_more?: boolean; oldest_cursor?: string | null; has_newer?: boolean; newer_cursor?: string | null; before?: string | null }
export interface GetHistoryImage extends Base { type: "get_history_image"; session_id: string; turn_id: string; image_id: string; variant: "thumbnail" | "full"; request_id: string; client_id?: string | null; revision?: string | null }
export interface HistoryImage extends Base { type: "history_image"; session_id: string; turn_id: string; image_id: string; variant: "thumbnail" | "full"; request_id: string; revision: string; media_type?: QueryImg["media_type"] | null; width?: number | null; height?: number | null; data?: string | null; error?: string | null }
// Replayable barrier for a destructive history mutation. The full History
// replacement is one-shot and may exceed the ring byte budget; this small frame
// guarantees that reconnecting clients never retain turns removed by rollback.
export interface HistoryInvalidated extends Base { type: "history_invalidated"; session_id: string; revision: string; reason: "rollback" }
// File/diff previews contain bytes that a workspace mutation may have replaced.
// This small replayable marker closes them on every client, including reconnects.
export interface ArtifactInvalidated extends Base { type: "artifact_invalidated"; session_id: string; reason: "rollback" | "session_migration" }
// The engine's own model catalog. codex's app-server reports, per model, exactly
// which reasoning levels it accepts — and `turn/start` does NOT validate the level
// (it accepts `bogus-zzz`), so one we invent client-side only fails later inside the
// model API. Codex choices and descriptions come from this native catalog.
export interface GetModels extends Base { antigravity_profile_id?: string | null; type: "get_models"; antigravity_model?: string; engine?: string | null; client_id?: string | null; cwd?: string | null; claude_profile_id?: string | null; codex_profile_id?: string | null }
export interface CatalogModel {
  id: string;
  display_name: string;
  description: string;
  efforts: string[];
  effort_names?: Record<string, string>;
  effort_descriptions?: Record<string, string>;
  default_effort?: string | null;
  is_default?: boolean;
  service_tiers?: ModelServiceTier[] | null;
  default_service_tier?: string | null;
}
export interface ModelServiceTier { id: string; name: string; description: string }
// Effective controls for a NEW no-override session. These are display metadata,
// not the focused session's controls and not implicit overrides on NewSession.
export interface DshPreset { id: string; name: string; description: string; is_default: boolean; available: boolean }
export interface NativeCommandInfo { name: string; description: string; input_hint?: string | null; attachments: boolean }
export type DshCommandInfo = NativeCommandInfo;
export interface DshPermissionOption { value: string; name: string; description: string }
export interface DshGoal { id: string; revision: number; objective: string; phase: "active" | "paused" | "blocked" | "complete"; rounds: number; max_rounds: number; blocked_reason?: string | null; activation?: "armed" | "disarmed" | null }
export interface DshCommandResult extends Base { type: "dsh_command_result"; request_id: string; status: "success" | "error" | "unknown"; text: string }
export type DshReadKind = "search" | "references" | "subagents" | "conversation" | "deliverables" | "diagnostics" | "plugins" | "job_output" | "workflows" | "trajectory" | "schedules" | "schedule_history" | "settings" | "presets" | "bundles" | "terminals" | "terminal_output";
export interface ReadDsh extends Base { type: "read_dsh"; cmd_id: string; sid: string; kind: DshReadKind; search_match?: string; job_id?: string; query?: string; target_sid?: string | null; before_seq?: number | null }
export interface ActDshSubagent extends Base { type: "act_dsh_subagent"; cmd_id: string; sid: string; target_sid: string; action: "queue" | "steer" | "stop"; prompt?: string }
export interface DownloadDsh extends Base { type: "download_dsh"; cmd_id: string; sid: string; export_id?: string | null; offset?: number; cancel?: boolean }
export interface ActDshGoal extends Base { type: "act_dsh_goal"; cmd_id: string; sid: string; action: "create" | "edit" | "pause" | "resume" | "complete" | "clear"; goal_id?: string | null; revision?: number | null; objective?: string | null; max_rounds?: number | null }
export type DshGoalAction = Pick<ActDshGoal, "action" | "goal_id" | "revision" | "objective" | "max_rounds">;
export interface DshJob { id: string; label: string; status: "running" | "stopping" | "completed" | "killed" | "failed"; detail: string }
export interface DshItem { id: string; title: string; detail: string; sid?: string | null; path?: string | null; mention?: string | null; state: string; mode?: "one-shot" | "continuable" | null; has_children: boolean; controllable?: boolean; data?: Record<string, unknown> | null }
export interface DshReadResult extends Base { type: "dsh_read_result"; request_id: string; kind: DshReadKind; items: DshItem[]; new_session_interval_seconds?: number; next_seq?: number | null; has_more: boolean; available: boolean; error?: string | null }
export interface DshDownloadChunk extends Base { type: "dsh_download_chunk"; request_id: string; export_id?: string | null; offset: number; total: number; data: string; done: boolean; error?: string | null }
export interface DshState extends Base { type: "dsh_state"; plan_active?: boolean | null; plan_pending?: boolean; jobs?: DshJob[]; connected: boolean; error?: string | null; agent_preset?: string | null; commands: DshCommandInfo[]; permissions: DshPermissionOption[]; permission?: string | null; goal?: DshGoal | null }
export type DshControlKind = "permission" | "effort" | "command" | "job_stop" | "plugin_enable" | "plugin_disable" | "manage" | "terminal";
export interface SetDshControl extends Base { type: "set_dsh_control"; sid: string; kind: DshControlKind; value: string; images?: QueryImg[]; files?: QueryFile[] }
export type AntigravityConfigCategory = "model" | "thought_level" | "mode";
export interface AntigravityChoice { value: string; name: string; description: string }
export interface AntigravityOption {
  category: AntigravityConfigCategory;
  current: string;
  choices: AntigravityChoice[];
}
export interface AntigravityState extends Base {
  type: "antigravity_state";
  connected: boolean;
  options: AntigravityOption[];
  commands: NativeCommandInfo[];
}
export interface AntigravityAvailability extends Base {
  type: "antigravity_availability";
  profile_warning?: string | null;
  antigravity_profiles?: AntigravityProfileInfo[];
  enabled: boolean;
}
export type AntigravityAuthMethod = "oauth-personal" | "oauth-business";
export interface AntigravityAuth extends Base {
  type: "antigravity_auth";
  engine?: "antigravity";
  method?: AntigravityAuthMethod | null;
}
export interface AntigravityAuthResult extends Base {
  type: "antigravity_auth_result";
  request_id?: string | null;
  methods: AntigravityAuthMethod[];
  signed_in: boolean;
  error?: string | null;
}
export interface GetAntigravityQuota extends Base {
  type: "get_antigravity_quota";
  engine?: "antigravity";
  sid?: null;
}
export interface AntigravityQuotaBucket {
  id: string;
  window: string;
  name: string;
  remaining_fraction: number;
  resets_at?: number | null;
}
export interface AntigravityQuotaGroup {
  name: string;
  models: string[];
  buckets: AntigravityQuotaBucket[];
}
export interface AntigravityQuota extends Base {
  type: "antigravity_quota";
  request_id?: string | null;
  observed_at?: number | null;
  plan?: string | null;
  groups: AntigravityQuotaGroup[];
  error?: "unavailable" | "refresh_failed" | null;
}
export interface SetAntigravityOption extends Base {
  type: "set_antigravity_option";
  sid: string;
  category: AntigravityConfigCategory;
  value: string;
}
export interface Models extends Base { antigravity_profile_id?: string | null; antigravity_model?: string | null; antigravity_options?: AntigravityOption[]; antigravity_commands?: NativeCommandInfo[]; dsh_permissions?: DshPermissionOption[]; dsh_presets?: DshPreset[]; dsh_workspaces?: DshItem[]; error?: string | null; type: "models"; engine: string; models: CatalogModel[]; default_model?: string | null; default_effort?: string | null; cwd?: string | null; claude_profile_id?: string | null; codex_profile_id?: string | null }
export interface GetEngineCapabilities extends Base { antigravity_profile_id?: string | null; dsh_agent_preset?: string | null; type: "get_engine_capabilities"; engine: Engine; space?: Space; client_id?: string | null; cwd?: string | null; skills_only?: boolean; claude_profile_id?: string | null; codex_profile_id?: string | null }
export interface ManageEnginePlugin extends Base { type: "manage_engine_plugin"; engine: Engine; action: "install" | "uninstall"; plugin_id: string; space?: Space; client_id?: string | null; cwd?: string | null; claude_profile_id?: string | null; codex_profile_id?: string | null }
export interface ManageEngineSkill extends Base { type: "manage_engine_skill"; engine: Engine; action: "create" | "remove" | "enable" | "disable"; skill_id?: string | null; name?: string | null; description?: string | null; instructions?: string | null; scope?: "user" | "project"; space?: Space; client_id?: string | null; cwd?: string | null; claude_profile_id?: string | null; codex_profile_id?: string | null }
export interface ManageEngineHook extends Base { type: "manage_engine_hook"; engine: Engine; action: "create" | "remove"; hook_id?: string | null; event?: string | null; matcher?: string | null; command?: string | null; timeout?: number | null; scope?: "user" | "project"; space?: Space; client_id?: string | null; cwd?: string | null; claude_profile_id?: string | null; codex_profile_id?: string | null }
export type EngineCapabilityKind = "skill" | "plugin" | "app" | "mcp" | "hook";
export type EngineCapabilityAction = "install" | "uninstall" | "enable" | "disable" | "remove";
export interface EngineCapabilityItem { kind: EngineCapabilityKind; id: string; name: string; description?: string | null; enabled?: boolean | null; installed?: boolean | null; status?: string | null; scope?: string | null; source?: string | null; tool_count?: number | null; resource_count?: number | null; install_url?: string | null; actions?: EngineCapabilityAction[]; event?: string | null; matcher?: string | null; handler_type?: string | null; detail?: string | null }
export interface EngineCapabilities extends Base { antigravity_profile_id?: string | null; dsh_commands?: DshCommandInfo[]; type: "engine_capabilities"; engine: Engine; space: Space; request_id?: string | null; cwd: string; items: EngineCapabilityItem[]; errors?: string[]; notes?: string[]; skills_only: boolean; claude_profile_id?: string | null; codex_profile_id?: string | null }
export interface AskOption { label: string; ds?: string }
export interface AskQuestion { plan_document?: string | null; header?: string | null; question: string; options: AskOption[]; allow_text?: boolean; secret?: boolean; multi_select?: boolean }
export interface ModelFallbackPrompt { original_model: string; fallback_model: string; turn_id?: string | null; original_prompt?: string | null }
export type AskDismissAction = "decline" | "cancel";
export interface AskUser extends Base, AskQuestion { type: "ask_user"; notification_context?: TurnNotificationContext | null; ask_id: string; approval_diff?: string | null; dismiss_actions?: AskDismissAction[] | null; questions?: AskQuestion[] | null; model_fallback?: ModelFallbackPrompt | null }
/** Authoritative Hello baseline: following AskUser frames are the complete
 * still-open set visible to this client for the same session. */
export interface AskUserSync extends Base { type: "ask_user_sync" }
export interface AskUserClosed extends Base { type: "ask_user_closed"; ask_id: string; reason: "answered" | "cancelled" | "declined" | "timeout" | "superseded" }
export interface AnswerQuestion extends Base { type: "answer_question"; ask_id: string; action?: AskDismissAction; answer?: string | string[] | null; answers?: (string | string[])[] | null }
export type GoalStatus = "active" | "paused" | "blocked" | "usageLimited" | "budgetLimited" | "complete";
export interface ClaudePlan {
  id: string; revision: number; turn_id?: string | null; document: string;
  phase: "draft" | "pending" | "approved" | "changes_requested" | "ready";
  steps: PlanEntry[]; dismissed: boolean;
}
export interface GetClaudePlan extends Base { type: "get_claude_plan" }
export interface DismissClaudePlan extends Base { type: "dismiss_claude_plan"; plan_id: string; revision: number }
export interface ClaudePlanState extends Base { type: "claude_plan_state"; plan?: ClaudePlan | null }
export interface GetGoal extends Base { type: "get_goal" }
export interface SetGoal extends Base {
  type: "set_goal";
  objective?: string | null;
  status?: GoalStatus | null;
  token_budget?: number | null;
}
export interface ClearGoal extends Base { type: "clear_goal" }
export interface DismissGoal extends Base { type: "dismiss_goal"; goal_id: string }
export interface AcknowledgeCompletion extends Base { type: "acknowledge_completion"; completion_id: string }
export interface GetStatus extends Base { type: "get_status" }
export interface ConsumeRateLimitResetCredit extends Base { type: "consume_rate_limit_reset_credit"; sid: string; cmd_id: string; client_id: string; credit_id?: string | null }
export interface ThreadGoal {
  threadId: string;
  objective: string;
  status: GoalStatus;
  engine: Engine;
  tokenBudget?: number | null;
  tokensUsed: number;
  timeUsedSeconds: number;
  createdAt?: number;
  updatedAt?: number;
  // Claude Code's native /goal lifecycle fields (active_goal events).
  iterations?: number;
  lastReason?: string | null;
  setAt?: number;
  tokensAtStart?: number;
}
export interface GoalState extends Base {
  type: "goal_state";
  goal?: ThreadGoal | null;
  goal_id?: string | null;
  dismissed?: boolean;
  request_id?: string | null;
}
export interface CompletionState extends Base {
  type: "completion_state";
  completion_id?: string | null;
  unread?: boolean;
  revision?: number;
}
export interface StatusThread {
  thread_id: string;
  session_id?: string | null;
  cwd?: string | null;
  source?: string | null;
  cli_version?: string | null;
  status: string;
  active_flags: string[];
  ephemeral?: boolean | null;
  created_at?: number | null;
  updated_at?: number | null;
}
export interface StatusRuntime {
  app_server_version?: string | null;
  model?: string | null;
  model_provider?: string | null;
  reasoning_effort?: string | null;
  service_tier?: string | null;
  approval_policy?: string | null;
  permission_profile?: string | null;
  sandbox_mode?: string | null;
  web_search?: string | null;
}
export interface StatusContext { used_tokens?: number | null; max_tokens?: number | null; percentage?: number | null }
export interface StatusAccount { auth_type: string; plan_type?: string | null; requires_openai_auth: boolean }
export interface StatusRateWindow { used_percent?: number | null; resets_at?: number | null; window_duration_mins?: number | null }
export interface StatusRateLimit { limit_id?: string | null; limit_name?: string | null; plan_type?: string | null; rate_limit_reached_type?: string | null; primary?: StatusRateWindow | null; secondary?: StatusRateWindow | null; monthly?: StatusRateWindow | null }
export interface StatusRateLimitResetCredit { id: string; granted_at: number; expires_at?: number | null; reset_type: "codexRateLimits" | "unknown"; status: "available" | "redeeming" | "redeemed" | "unknown"; title?: string | null; description?: string | null }
export interface StatusRateLimitResetCredits { available_count: number; credits?: StatusRateLimitResetCredit[] | null }
export interface StatusDailyUsageBucket { start_date: string; tokens: number }
export interface StatusUsage {
  lifetime_tokens?: number | null;
  current_streak_days?: number | null;
  longest_streak_days?: number | null;
  peak_daily_tokens?: number | null;
  longest_running_turn_sec?: number | null;
  daily_usage_buckets?: StatusDailyUsageBucket[];
}
export interface StatusReport extends Base {
  type: "status_report";
  /** Echoes the GetStatus command id; absent for unsolicited reports. */
  request_id?: string | null;
  thread: StatusThread;
  runtime: StatusRuntime;
  context: StatusContext;
  account?: StatusAccount | null;
  rate_limits: StatusRateLimit[];
  quota_query_state?: "disabled" | "unconfigured" | "enabled" | null;
  reset_credits?: StatusRateLimitResetCredits | null;
  usage?: StatusUsage | null;
  component_errors: string[];
}
export interface RateLimitResetResult extends Base {
  type: "rate_limit_reset_result";
  sid: string;
  to: string;
  request_id: string;
  outcome: RateLimitResetOutcome;
  credit_id?: string | null;
}
export interface Notice extends Base {
  type: "notice";
  notice_id: string;
  severity: NoticeSeverity;
  category: NoticeCategory;
  title: string;
  message: string;
  detail?: string | null;
  thread_id?: string | null;
}
export interface RateLimitUpdate extends Base {
  type: "rate_limit_update";
  limit_id?: string | null;
  name?: string | null;
  plan_type?: string | null;
  reached_type?: string | null;
  primary?: StatusRateWindow | null;
  secondary?: StatusRateWindow | null;
  monthly?: StatusRateWindow | null;
}
export interface ContextCategory { name: string; tokens: number; color: string; isDeferred?: boolean }
export interface ContextReport extends Base {
  type: "context_report";
  /** GetContext command id; omitted for wrapper-owned internal refreshes. */
  request_id?: string | null;
  total_tokens: number;
  max_tokens: number;
  percentage: number;
  /** False when the engine has not emitted an authoritative tokenUsage yet. */
  available?: boolean | null;
  /** Distinguish native context estimates from recent model-request usage. */
  source?: "control" | "cached_control" | "recent_turn" | "native_estimate" | null;
  /** Work-only conversation growth after the fresh-session startup baseline. */
  session_tokens?: number | null;
  /** Work-only startup zero point; raw total_tokens remains authoritative. */
  fixed_tokens?: number | null;
  /** session_tokens as a percentage of max_tokens. */
  session_percentage?: number | null;
  model?: string | null;
  is_auto_compact_enabled?: boolean | null;
  auto_compact_threshold_tokens?: number | null;
  raw_max_tokens?: number | null;
  model_max_tokens?: number | null;
  categories: ContextCategory[];
}

export interface FilesListed extends Base {
  type: "files_listed";
  request_id: string;
  root: string;
  path: string;
  kind: "directory" | "file";
  parent?: string | null;
  entries: { name: string; path: string; kind: "directory" | "file" | "unsupported" }[];
  revision?: string | null;
  next_offset?: number | null;
  error?: string | null;
}

export interface CodexContext extends Base {
  type: "codex_context";
  model: string;
  max_context_tokens: number | null;
  applied_max_context_tokens: number | null;
  applied_threshold_tokens: number | null;
  model_max_tokens: number | null;
  limit_tokens: number | null;
  context_window_tokens: number | null;
  pending: boolean;
  mutable: boolean;
  error: string | null;
}

export type ServerEvent = ResourceProfile | AgentSettings | SessionArtifacts | FilesListed | CodexContext | AntigravityQuota
  | DirectoryActionPlan | DirectoryActionProgress
  | TurnFileChangesPage | TurnNavigation | SessionSearchResult
  | Pong | CommandAck | ReplayStart | ReplayEnd | Snapshot | StateEvent | QueryQueueState | QueuedQueryDetail | QueuedQueryUpdated | Model | Effort | AutoCompact | Fast | CollaborationMode | BtwOpened | BtwSync | BtwClosed | Perm | PermissionProfiles | PermissionProfile | WebSearch | ContextReport | DiffReport | FilePreview | FileSaveResult | PreviewAsset | PreviewAuthorizationRequired | PreviewAuthorizationResult | History | TurnDetail | AgentDetail | HistoryImage | HistoryInvalidated | ArtifactInvalidated | Models | AntigravityState | AntigravityAvailability | AntigravityAuthResult | DshState | DshCommandResult | DshReadResult | DshDownloadChunk | EngineCapabilities | TakeoverState | SessionControl
  | AskUser | AskUserSync | AskUserClosed | ClaudePlanState | GoalState | CompletionState | StatusReport | RateLimitResetResult | Notice | RateLimitUpdate | RollbackResult | RewindPreview
  | SessionList | SessionListInvalidated | SessionActivity | SessionFocus | SessionRekey | SessionForked | SessionMigrated | WorkDashboard | WorkArtifacts
  | DirList
  | UserMsg | TurnSteered | AssistantMsgStart | Delta | ToolUse | ToolDelta | ToolResult | AssistantMsgEnd
  | ProcessEvent | BackgroundProcessSync | TurnPlan | TurnDiff | TurnFileChanges | TurnBinding
  | TurnUsage | TurnEnd | ErrorMsg | WrapperDisconnected | WrapperReconnected | Hello;

export const PROTOCOL_VERSION = 109;
export const MIN_AUTO_COMPACT_TOKENS = 100_000;
export const MAX_AUTO_COMPACT_TOKENS = 1_000_000;

const CONTROL_MODES = new Set<ControlMode>([
  "remote", "codex_shared", "claude_broker", "external_cli", "agent_view", "desktop",
]);
const WRITE_STATES = new Set<WriteState>([
  "writable", "read_only", "takeover_pending", "input_busy",
]);

/** Validate the small control snapshot before accepting user-controlled IDB data. */
export function isSessionControl(value: unknown): value is SessionControl {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const control = value as Record<string, unknown>;
  return control.type === "session_control"
    && CONTROL_MODES.has(control.control_mode as ControlMode)
    && WRITE_STATES.has(control.write_state as WriteState)
    && typeof control.terminal_attached === "boolean"
    && Number.isSafeInteger(control.revision) && (control.revision as number) >= 0
    && (control.reason == null || (typeof control.reason === "string"
      && control.reason.length <= 4096))
    && (control.generation == null || (typeof control.generation === "string"
      && /^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$/.test(control.generation)))
    && (control.can_takeover == null || typeof control.can_takeover === "boolean");
}

/** Embedded controls inherit routing from their Snapshot/History/cache row.
 * A producer may omit the redundant sid, but an explicit sid must agree with
 * that trusted outer route or the control belongs to another session. */
export function sessionControlTargetsSid(
  control: SessionControl, sid: string,
): boolean {
  return control.sid == null || control.sid === sid;
}

export type ControlRevisionDisposition = "newer" | "same" | "stale" | "conflict";

/** Compare only authoritative control fields, not transport-envelope metadata. */
export function compareSessionControl(
  current: SessionControl | null | undefined,
  incoming: SessionControl,
): ControlRevisionDisposition {
  if (!current) return "newer";
  if ((incoming.generation ?? null) !== (current.generation ?? null)) {
    return "conflict";
  }
  if (incoming.revision > current.revision) return "newer";
  if (incoming.revision < current.revision) return "stale";
  const same = incoming.control_mode === current.control_mode
    && incoming.write_state === current.write_state
    && incoming.terminal_attached === current.terminal_attached
    && (incoming.reason ?? null) === (current.reason ?? null)
    && (incoming.can_takeover ?? null) === (current.can_takeover ?? null);
  return same ? "same" : "conflict";
}

/** Fail closed for view-only surfaces even if a malformed producer says writable. */
export function sessionControlLocksInput(control: SessionControl): boolean {
  return control.control_mode === "external_cli"
    || control.control_mode === "agent_view"
    || control.control_mode === "desktop"
    || control.write_state !== "writable";
}

/** Local storage is user-controlled and may contain stale values from older
 * builds. Normalize before a value reaches a strict Pydantic command frame. */
export function normalizeEngine(value: string | null): Engine {
  return value === "dsh" || value === "codex" || value === "antigravity" ? value : "claude";
}

export function normalizeDiffTheme(value: string | null): DiffTheme {
  return value === "dark" ? "dark" : "light";
}

/** Omit the fork point only for a whole Gemini session.
 * `last_turn_id` is the protocol-v5 legacy wire name; for Claude its value is
 * the selected reply's transcript UUID rather than a Codex turn id. */
export function makeForkSessionCommand(
  sessionId: string, forkPointId: string | undefined, requestId: string, ts: number,
): ForkSession {
  return {
    v: PROTOCOL_VERSION,
    type: "fork_session",
    session_id: sessionId,
    request_id: requestId,
    ...(forkPointId === undefined ? {} : { last_turn_id: forkPointId }),
    ts,
  };
}

/** Build the correlated command used to open one ephemeral /btw fork. */
export function makeOpenBtwCommand(
  parentSid: string, requestId: string, ts: number,
): OpenBtw {
  return {
    v: PROTOCOL_VERSION,
    type: "open_btw",
    sid: parentSid,
    request_id: requestId,
    ts,
  };
}

/** Build the correlated command used to persistently fork a Codex session into
 * a new Git worktree. The wrapper owns worktree creation and name validation. */
export function makeForkSessionWorktreeCommand(
  sessionId: string, name: string, requestId: string, ts: number,
  lastTurnId?: string,
): ForkSessionWorktree {
  const command: ForkSessionWorktree = {
    v: PROTOCOL_VERSION,
    type: "fork_session_worktree",
    session_id: sessionId,
    name,
    request_id: requestId,
    ts,
  };
  if (lastTurnId) command.last_turn_id = lastTurnId;
  return command;
}

/** Continue one existing Codex thread in another working directory. */
export function makeMigrateSessionCommand(
  sessionId: string, cwd: string, requestId: string, ts: number,
): MigrateSession {
  return {
    v: PROTOCOL_VERSION,
    type: "migrate_session",
    session_id: sessionId,
    cwd,
    request_id: requestId,
    ts,
  };
}

/** Exact guard for accepting a one-shot /btw response in the UI. */
export function matchesBtwRequest(
  pendingRequestId: string | null, responseRequestId: string | null | undefined,
): boolean {
  return pendingRequestId !== null && responseRequestId === pendingRequestId;
}
