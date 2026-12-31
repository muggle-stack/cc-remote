import type { ErrorMsg } from "./protocol";
import { isUpdateMaintenance, UPDATE_MAINTENANCE_MESSAGE } from "./update-maintenance.ts";

const ENGINE_SETUP_PROBLEMS = new Map<string, { engine: "claude" | "codex" | "antigravity"; message: string }>([
  ["claude_cli_missing", {
    engine: "claude", message: "此设备找不到 Claude Code CLI。请安装 Claude Code，或检查 Wrapper 的 CLAUDE_BIN 设置。",
  }],
  ["codex_cli_missing", {
    engine: "codex", message: "此设备找不到 Codex CLI。请安装 Codex CLI，或检查 Wrapper 的 CODEX_BIN 设置。",
  }],
  ["gemini_cli_missing", {
    engine: "antigravity", message: "此设备找不到 Antigravity CLI（agy）。请安装 CLI，或检查 Wrapper 的 CLI 路径。",
  }],
  ["gemini_disabled", {
    engine: "antigravity", message: "此设备的 Wrapper 尚未启用 Gemini。请在设备上启用 Gemini。",
  }],
]);

export function engineSetupProblem(code: string) {
  return ENGINE_SETUP_PROBLEMS.get(code);
}

const GEMINI_PROBLEMS: Readonly<Record<string, string>> = {
  gemini_profile: "Gemini 账号不可用或与会话不匹配，请检查设备上的多账号配置和服务版本。",
  gemini_authentication: "Gemini 需要认证。请在 Wrapper 主机登录 agy 或配置本机网关。",
  gemini_unavailable: "此设备未启用 Gemini 或没有安装 agy。",
  gemini_startup: "无法启动本机 agy，请检查安装和工作目录。",
  gemini_directory: "Gemini 工作目录不存在或不可读取。",
  gemini_workspace_untrusted: '此 Gemini 目录尚未受信任。请在 Wrapper 的 CC_REMOTE_ANTIGRAVITY_TRUSTED_WORKSPACES 中加入该目录的物理路径，或用 ["*"] 授权所有目录。',
  gemini_workspace_config: '请将 Wrapper 上的 CC_REMOTE_ANTIGRAVITY_TRUSTED_WORKSPACES 设为物理绝对路径的 JSON 数组，或用 ["*"] 授权所有目录。',
  gemini_service_workspace_trust: "本机 Gemini 服务拒绝了所有目录授权。请核对设备配置，旧版服务需用 --upgrade 更新。",
  gemini_workspace_command: "请从 CC Remote 的会话入口切换 Gemini 工作目录或恢复会话。",
  gemini_offline: "本机 agy 连接中断。请重新打开会话并查看已有结果。",
  gemini_outcome_unknown: "上次 Gemini 请求结果待核实，请查看原生会话后再发送。",
  gemini_timeout: "本机 agy 返回超时，操作结果未知。",
  gemini_version: "本机 agy 缺少所需 ACP 能力，请更新 Antigravity CLI。",
  gemini_capacity: "会话驻留已满，请先结束一个运行中的会话。",
  gemini_option: "所选 Gemini 设置未生效，请刷新会话查看当前值。",
  gemini_cancel_pending: "已请求停止，正在等待 Gemini 确认当前回合结束。",
  gemini_session: "找不到此 Gemini 会话，请刷新会话列表。",
  gemini_fork_point: "无法确认 Gemini 的派生位置，请重新打开会话后再试。",
  gemini_fork_open: "Gemini 会话已派生，请刷新侧栏后检查新会话，无需再次派生。",
  gemini_fork_upgrade: "请更新设备上的 Wrapper 和 Gemini 服务后再派生会话。",
  gemini_unsupported: "当前 Gemini ACP 不支持此操作。",
};

const OWNERSHIP_GUIDANCE = /(本机终端|原生 .*CLI|Codex App|Claude TUI)/;
const INCOMPLETE_CLAUDE_SESSION =
  "Claude 会话历史不完整，无法恢复；可从会话菜单删除该条目。";
const PROVIDER_AUTH_TURN_FAILURE =
  "模型服务认证已失效或当前账号无权限，请检查当前服务的凭据或账号权限后重试。";
const CODEX_UPDATE_INTERRUPTION =
  "Codex 自动更新时连接中断，本轮未确认完成。请检查已有结果后继续。";
const CODEX_CONNECTION_INTERRUPTION =
  "与 Codex 的连接中断，本轮未确认完成。请检查已有结果后继续。";
const STOP_TIMEOUT_FAILURE = "停止确认超时，本轮未确认完成。";
const CODEX_PROVIDER_MISMATCH =
  "当前模型服务商与此会话保存的服务商不同，本次未发送。"
  + "历史仍可查看；请切回原服务商继续，或使用分支功能在当前服务商下创建新会话。";
export const CODEX_READ_PROBLEM = "已读状态暂未确认，请重新打开会话确认。";
export const CODEX_READ_NOTICE_ID = "codex-read-receipt";
const CODEX_METADATA_PROBLEMS = new Set([
  CODEX_READ_PROBLEM,
  "Codex 置顶状态暂未确认，请刷新列表查看。",
]);
// Speed controls share the internal error code with private diagnostics.
// Only these exact Wrapper messages may appear in the status details.
export const CODEX_SPEED_PROBLEMS: ReadonlyMap<string, string> = new Map([
  ["未读取到当前模型的速度档位，请刷新模型列表后重试。", "档位读取失败"],
  ["当前账号的所选模型不支持此速度档位，请重新选择。", "不支持该档位"],
  ["模型或会话已变化，请重新选择速度。", "请重选速度"],
  ["速度切换未完成，请重试。", "速度切换失败"],
]);
const DELETE_FORKS_FIRST = "请先删除此会话的派生会话，从最深层删起，再删除父会话。";
const DELETE_DAEMON_UNAVAILABLE = "无法连接 Codex daemon，暂时无法删除会话。";
const DELETE_OUTCOME_UNKNOWN = "删除结果尚未确认，请刷新会话列表查看。";
const SESSION_DELETE_BUSY_PROBLEMS = new Map([
  ["该会话仍有派生会话；请先从最深层派生会话开始删除，再删除父会话",
    DELETE_FORKS_FIRST],
  ["派生会话仍在运行、排队或由其他 Codex 客户端使用",
    "派生会话仍在运行、有排队消息或正被使用，暂时无法删除父会话。"],
  ["会话仍在运行或有排队消息，请先停止并取消排队后再删除",
    "会话仍在运行或有排队消息，请先停止并取消排队后再删除。"],
  ["Work 会话仍在运行或有排队消息，请先停止并取消排队后再删除",
    "会话仍在运行或有排队消息，请先停止并取消排队后再删除。"],
  ["会话状态已变化，请等待当前回合结束后再删除",
    "会话状态已变化，请等待当前回合结束后再删除。"],
]);
const CODEX_DELETE_CONNECTION_PROBLEMS = new Set([
  "Codex 删除通道连接失败，请稍后重试",
  "Codex 共享删除通道不可用，请重试",
  "Codex 共享通道重连失败，无法删除会话；请重试",
]);
// Exact authored causes only; never expose an arbitrary upstream diagnostic.
const STEER_REJECTION_MESSAGES = /^(?:该会话(?:未启动，无法引导当前任务|当前为只读状态，无法从 Remote 引导)|本次引导已取消。|Claude 当前无法接收引导，本次未发送；请稍后重试或排队。|Codex (?:(?:自动压缩|Review|当前阶段)不支持引导，或任务已经切换；本次未发送。|正在核对当前回合归属，本次引导未发送；请稍后重试。|当前回合不支持引导，请等待后重试。)|消息内容为空，请输入内容或添加附件。|附件不符合要求，请调整后重试。)$/;
const CODEX_USAGE_LIMIT_FAILURE =
  "本轮使用的 Codex 账号额度已用完。可切换账号、补充额度，或等待恢复后重试。";
const CODEX_USAGE_LIMIT_RETRY =
  /^官方提示可于 ((?!0000)[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2})（设备当地时间）重试。$/;
// Normalize exact legacy/replayed copy before applying the safe-message filter.
const TURN_FAILURE_ALIASES = new Map([
  ["Codex 登录已失效或当前账号无权限，请重新登录后重试。", PROVIDER_AUTH_TURN_FAILURE],
  ["停止操作未及时完成，会话正在恢复。", STOP_TIMEOUT_FAILURE],
  ["Codex 已自动更新，当前回合在更新时中断；为避免重复执行工具，"
    + "本次任务未自动重试。请确认已有结果后重新发送。", CODEX_UPDATE_INTERRUPTION],
  ["Codex 共享通道意外断开；为避免重复执行工具，本次任务未自动重试。"
    + "请确认已有结果后重新发送。", CODEX_CONNECTION_INTERRUPTION],
]);
const CODEX_AUDIO_INPUT_FAILURE = "Codex 无法读取音频，可能来自历史录屏。请更换附件，或在新会话中继续。";
const SAFE_TURN_FAILURE_MESSAGES = new Set([
  // Keep the former network copy safe for replayed rows from an older wrapper.
  "网络异常，连接失败，请重新尝试。",
  "网络连接异常，请检查网络后重试。",
  PROVIDER_AUTH_TURN_FAILURE,
  "请求过于频繁或当前额度受限，请稍后重试。",
  "请求超时，请重新尝试。",
  "Codex 上游服务暂时不可用，请稍后重试。",
  "当前模型繁忙，请稍后重试或切换模型。",
  CODEX_AUDIO_INPUT_FAILURE,
  CODEX_UPDATE_INTERRUPTION,
  CODEX_CONNECTION_INTERRUPTION,
  STOP_TIMEOUT_FAILURE,
  CODEX_PROVIDER_MISMATCH,
  "上游模型因安全策略拒绝了本次请求（cyber_policy）。"
    + "这不是本地权限或网络错误；请核实并说明任务背景与授权范围，"
    + "若属误判请向服务提供方反馈。",
]);

function isUsageLimitFailure(message: string): boolean {
  if (message === CODEX_USAGE_LIMIT_FAILURE) return true;
  if (!message.startsWith(CODEX_USAGE_LIMIT_FAILURE)) return false;
  const match = CODEX_USAGE_LIMIT_RETRY.exec(message.slice(CODEX_USAGE_LIMIT_FAILURE.length));
  if (!match) return false;
  // Validate without browser-local timezone conversion (including DST gaps).
  const iso = match[1].replace(" ", "T");
  const date = new Date(iso + "Z");
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 16) === iso;
}

function safeTurnFailureMessage(message: string): string | null {
  const trimmed = message.trim();
  const alias = TURN_FAILURE_ALIASES.get(trimmed);
  if (alias) return alias;
  return SAFE_TURN_FAILURE_MESSAGES.has(trimmed) || isUsageLimitFailure(trimmed) ? trimmed : null;
}

/** Only reviewed, explicit transport causes may override an interruption label. */
export function codexTransportInterruption(message?: string): "update" | "connection" | null {
  const safe = message ? safeTurnFailureMessage(message) : null;
  if (safe === CODEX_UPDATE_INTERRUPTION) return "update";
  if (safe === CODEX_CONNECTION_INTERRUPTION) return "connection";
  return null;
}

export function presentTurnOutcome(
  outcome: "failed" | "interrupted", message?: string,
): string {
  const cause = codexTransportInterruption(message);
  if (cause === "update") return "Codex 自动升级，本轮中断";
  if (cause === "connection") return "连接中断，回复未完成";
  if (outcome === "failed" && message?.trim() === CODEX_AUDIO_INPUT_FAILURE) return "音频读取失败";
  if (outcome === "failed" && message
      && safeTurnFailureMessage(message) === STOP_TIMEOUT_FAILURE) return "停止确认超时";
  if (outcome === "failed" && message && isUsageLimitFailure(message.trim())) return "账号额度已用完";
  return outcome === "interrupted" ? "已打断" : "回复未完成";
}

function ownershipMessage(message: string): string | null {
  if (!OWNERSHIP_GUIDANCE.test(message)) return null;
  // Ownership rejections are deliberately authored user copy.  Still remove
  // protocol/implementation nouns that should never become product UI.
  return message
    .replace(/\b(?:error|exception|traceback|crash)\b/gi, "问题")
    .replace(/\bcc_[a-z_]+\b/gi, "")
    .trim();
}

export function presentTurnProblem(error: Pick<ErrorMsg, "code" | "message">): string {
  if (isUpdateMaintenance(error)) return UPDATE_MAINTENANCE_MESSAGE;
  if (Object.hasOwn(GEMINI_PROBLEMS, error.code)) return GEMINI_PROBLEMS[error.code];
  if (error.code === "busy") {
    return ownershipMessage(error.message)
      ?? "本次消息未发送，会话当前不可写，请稍后重试。";
  }
  if (error.code === "not_running") {
    return "本次消息未发送，会话暂时不可用，请重新进入后重试。";
  }
  if (error.code === "bad_prompt") {
    return "消息内容无法发送，请检查输入或附件后重试。";
  }
  if (error.code === "drain_timeout") {
    return STOP_TIMEOUT_FAILURE;
  }
  if (error.code === "cc_crash") {
    return safeTurnFailureMessage(error.message)
      ?? "本次回复未完成，请重试。";
  }
  return "本次回复未完成，请重试。";
}

export const DSH_SIDECHAT_BLOCKERS = new Map([
  ["missing_owner", "无法确认侧聊所属账号，请重新登录。"],
  ["missing_parent", "请先选择主会话，并启用与 DSH 同版本的官方侧聊插件。"],
  ["version", "请使用支持侧聊的 DSH 版本，并启用同版本的官方侧聊插件。"],
  ["plugin_missing", "请在当前 DSH 的插件管理中添加官方侧聊插件。"],
  ["plugin_disabled", "请在当前 DSH 的插件管理中启用官方侧聊插件。"],
  ["plugin_inactive", "官方侧聊插件尚未就绪，请检查 DSH 插件运行状态。"],
]);

const NO_SIDECHAT_SLOTS = "设备只允许一个会话。请将 MAX_CONCURRENT_SESSIONS 调至至少 2，再打开侧聊。";
const SIDECHAT_PARENT_PROBLEMS = new Map([
  ["主会话已归档，请取消归档后再打开侧聊。", "auth"],
  ["无法确认主会话的工作区归属，未打开侧聊。", "auth"],
  ["无法确认主会话的执行权限，请检查权限配置后重试。", "auth"],
  ["主会话的工作目录不可用，请恢复目录后重试。", "invalid_cwd"],
  ["无法恢复 Codex 主会话，请检查设备上的 Codex 服务后重试。", "cc_crash"],
  ["无法恢复主会话的模型设置，请检查模型和账号后重试。", "bad_prompt"],
  ["主会话恢复失败，请重新打开主会话后重试。", "internal"],
]);

// Rejections from older Wrappers share generic command codes. Only recognize
// known messages here, never render an arbitrary diagnostic from a provider.
export function presentSidechatOpenProblem(error: Pick<ErrorMsg, "code" | "message">): string {
  const { code, message } = error;
  if (isUpdateMaintenance(error)) return UPDATE_MAINTENANCE_MESSAGE;
  if (SIDECHAT_PARENT_PROBLEMS.get(message) === code) return message;
  if (code === "busy" || code === "dsh_sidechat_limit") {
    if (message === "设备只允许一个会话，请调高 MAX_CONCURRENT_SESSIONS。") return NO_SIDECHAT_SLOTS;
    if (message === "当前主会话已达到 8 个侧聊的上限，请先关闭其中一个标签。"
        || message === "此设备的侧聊列表已满，请在管理侧聊中关闭不用的标签。") return message;
  }
  if (code === "busy") {
    const limit = /^你的侧聊已达到设备设置的上限（([0-8]) 个），请关闭一个后再新建。$/.exec(message);
    if (limit) return limit[1] === "0"
      ? NO_SIDECHAT_SLOTS
      : `已打开 ${limit[1]} 个侧聊，已达上限。收起面板仍占名额，请回到对应主会话，关闭一个侧聊标签后再试。`;
    if (message === "设备的会话池已满，请关闭一个侧聊或等一个正在运行的会话结束。")
      return "设备的会话已满，请关闭一个侧聊或等待其他会话结束。";
    if (message === "临时侧边会话已满，请稍后重试。") return message;
    return "设备暂时无法新建侧聊，请稍后重试。";
  }
  if (code === "not_running") return message === "侧边对话在打开完成前已经关闭，请重试。"
    ? message : "主会话尚未加载，请重新进入该会话后再打开侧聊。";
  if (code === "internal" && message === "这个会话还没有上下文,先发一条消息再开 btw")
    return "先在主会话发送一条消息，再打开侧聊。";
  if (code === "auth") return "当前会话或账号无法创建侧聊，请核对账号和会话权限。";
  if (code === "cc_crash") return message === CODEX_PROVIDER_MISMATCH
    ? message : "侧聊启动失败，请检查设备上的模型服务后重试。";
  if (code === "dsh_uncertain_mutation") return "尚未确认侧聊是否创建成功，请先刷新查看。";
  return presentCommandProblem(error, "未能打开侧聊，请稍后重试。");
}

export function presentCommandProblem(
  error: Pick<ErrorMsg, "code" | "message">,
  fallback = "操作未完成，请稍后重试。",
): string {
  if (isUpdateMaintenance(error)) return UPDATE_MAINTENANCE_MESSAGE;
  if (error.code === "agent_not_running") return "子代理已结束或状态已变化，请重新查看后台任务。";
  if (error.code === "agent_stop_unconfirmed") return "未能确认子代理已停止，请查看后台任务。";
  const setup = engineSetupProblem(error.code);
  if (setup) return setup.message;
  if (Object.hasOwn(GEMINI_PROBLEMS, error.code)) return GEMINI_PROBLEMS[error.code];
  if ((error.code === "cc_crash" || error.code === "not_steerable")
      && error.message === CODEX_PROVIDER_MISMATCH) return CODEX_PROVIDER_MISMATCH;
  if (error.code === "busy" && CODEX_METADATA_PROBLEMS.has(error.message)) return error.message;
  if (error.code === "internal" && CODEX_SPEED_PROBLEMS.has(error.message)) return error.message;
  if (error.code === "busy" && [
    "压缩未排队，请在 Claude 后台任务结束后重试。",
    "会话运行中，无法压缩上下文",
    "会话正由本机终端使用，无法压缩上下文",
    "Claude 会话正在使用中，暂时无法压缩上下文",
  ].includes(error.message)) return error.message;
  if (error.code === "queue_full") return "服务端排队已满，请等待已有任务开始后重试。";
  if (error.code === "internal"
      && error.message === "会话删除结果暂时无法确认，请刷新后重试") {
    return DELETE_OUTCOME_UNKNOWN;
  }
  switch (error.code) {
    case "drain_timeout":
      return STOP_TIMEOUT_FAILURE;
    case "dsh_invalid_session":
      return "DSH 会话尚未选定或已失效，请重新选择会话。";
    case "dsh_ambiguous_workspace":
      return "此目录对应多个 DSH 工作区，请先选择工作区。";
    case "dsh_workspace_directory":
      return "DSH 无法访问工作区主目录，请检查目录或选择其他工作区。";
    case "dsh_workspace_stale":
      return "DSH 工作区或目录已变化，请刷新并重新选择。";
    case "dsh_workspace_upgrade":
      return "请先升级这台设备的 Wrapper，再选择 DSH 工作区。";
    case "dsh_version_mismatch":
      return "DSH 版本不一致，已暂停接管。请核对桌面端、Web Host 和登记的版本。";
    case "dsh_sidechat_limit":
      return error.message === "设备的 DSH 侧聊记录已满。" ? error.message : "打开的侧聊已达上限，请先关闭其他侧聊。";
    case "dsh_session_limit":
      return "设备上的会话已满，请先结束一个运行中的会话。";
    case "dsh_sidechat_empty":
      return "先在主会话发送一条消息，再打开侧聊。";
    case "dsh_sidechat_unavailable":
      return [...DSH_SIDECHAT_BLOCKERS.values()].find(text => text === error.message)
        ?? "请确认 DSH 版本支持侧聊，并启用同版本的官方侧聊插件。";
    case "dsh_sidechat_open":
    case "dsh_sidechat_invalid":
    case "dsh_sidechat_save":
    case "dsh_sidechat_owner":
      return "未能打开侧聊，请刷新后重试。";
    case "dsh_session/not-found":
      return "DSH 会话不存在，请刷新会话列表。";
    case "dsh_session/migration-required":
      return "此旧版 DSH 会话需要先在官方客户端打开并完成格式升级；也可以新建会话。";
    case "dsh_not_configured":
    case "dsh_not_paired":
    case "dsh_auth_required":
    case "dsh_auth_expired":
    case "dsh_invalid_connection":
      return "DSH 本机配对不可用，请重新配对。";
    case "dsh_disconnected":
    case "dsh_unavailable":
    case "dsh_closed":
      return "无法连接本机 DSH，请检查服务后重试。";
    case "dsh_metadata_required":
      return "请为 DSH 加载对应版本的 cc-remote 元数据插件。";
    case "dsh_unsupported":
    case "dsh_gateway/not-found":
      return "当前 DSH 版本不支持此操作，请检查版本和插件。";
    case "wrapper_offline":
      return "设备正在重新连接…";
    case "dsh_invalid_cwd":
    case "invalid_cwd":
      return "所选目录不存在或不可用，请重新选择。";
    case "busy":
      return SESSION_DELETE_BUSY_PROBLEMS.get(error.message)
        ?? ownershipMessage(error.message)
        ?? "当前操作暂时无法执行，请稍后重试。";
    case "not_running":
      if (error.message === INCOMPLETE_CLAUDE_SESSION) {
        return INCOMPLETE_CLAUDE_SESSION;
      }
      if (CODEX_DELETE_CONNECTION_PROBLEMS.has(error.message)) {
        return DELETE_DAEMON_UNAVAILABLE;
      }
      return "当前会话暂时不可用，请重新进入后重试。";
    case "bad_prompt":
      return "输入内容无效，请检查后重试。";
    case "auth":
      return "当前操作不适用于这个会话。";
    case "protocol":
      return "页面版本已更新，请刷新后重试。";
    case "fork_reconciling":
      return "正在确认派生结果，请稍候…";
    case "not_steerable": {
      const message = error.message.trim();
      if (message === "当前没有可引导的 Codex 任务") {
        return "当前没有可引导的任务，本次未发送。请在会话空闲后重试。";
      }
      if (message === "Codex 任务已结束，本次引导未发送。") {
        return "当前任务已结束，本次引导未发送。请重试以开始新一轮对话。";
      }
      return STEER_REJECTION_MESSAGES.test(message) ? message
        : "本次引导未发送，请稍后重试。";
    }
    case "steer_outcome_unknown":
      return "引导已发出，尚未确认是否生效。请先查看后续结果。";
    default:
      return fallback;
  }
}

export function commandProblemLabel(problem: string): string {
  if (problem === DELETE_FORKS_FIRST) return "先删子会话";
  if (problem === DELETE_DAEMON_UNAVAILABLE) return "服务未连接";
  if (problem === DELETE_OUTCOME_UNKNOWN) return "删除待确认";
  if (problem.startsWith("压缩未排队")) return "未排队";
  if (problem.endsWith("压缩上下文")) return "未压缩";
  if (problem.startsWith("服务端排队已满")) return "队列满";
  return CODEX_SPEED_PROBLEMS.get(problem) ?? "操作未完成";
}

export function presentHistoricalTurnProblem(message: string, continuing = false): string | null {
  if (continuing && message.trim() === "当前模型繁忙，请稍后重试或切换模型。") {
    return "当前模型繁忙，这次请求未完成。";
  }
  // Generic terminal failures add no cause beyond the reply/process outcome.
  // Keep them in state, but do not manufacture a second warning card.
  return safeTurnFailureMessage(message);
}
