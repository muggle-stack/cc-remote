import type { AntigravityOption } from "../protocol";
import type { Engine } from "../protocol";
import {
  isCmd, commandsFor, modelsFor, effortsFor, effortIsSelectable, permsFor,
  permissionProfilesFor, dshPermissionLabel, antigravityPermissions, antigravityEfforts,
  type Cmd, type CmdGroup, type Catalog,
} from "../data";
import { Icon } from "../icons";
import type { DshPermissionOption, DshState, PermissionProfileInfo } from "../protocol";
import { CenteredSheet } from "./CenteredSheet";
import { DshModelOptions } from "./DshModelOptions";

interface Props {
  dsh?: DshState;
  dshPermissions?: DshPermissionOption[];
  antigravityOptions?: AntigravityOption[];
  open: boolean;
  kind: "commands" | "models" | "efforts" | "perms";
  engine?: Engine;
  catalog?: Catalog;
  onRequestModels?: () => void;
  // command mode: the token typed after "/" in the composer (prefix filter).
  // There is NO input box in this sheet anymore — the composer textarea is the
  // single input, and this palette is a live suggestion overlay driven by it.
  filter?: string;
  onClose: () => void;
  onPickCommand?: (slash: string) => void;
  currentModel?: string;
  onPickModel?: (model: string) => void;
  currentEffort?: string;
  onPickEffort?: (effort: string) => void;
  currentPerm?: string;
  onPickPerm?: (perm: string) => void;
  onUseDefaultPerm?: () => void;
  currentPermissionProfile?: string | null;
  permissionProfiles?: PermissionProfileInfo[] | null;
  onPickPermissionProfile?: (profile: string) => void;
  currentWebSearch?: "cached" | "live" | null;
  onPickWebSearch?: (mode: "cached" | "live") => void;
}

export function CommandSheet({
  open, kind, engine, catalog, onRequestModels, dsh, dshPermissions, antigravityOptions, filter = "", onClose, onPickCommand,
  currentModel, onPickModel, currentEffort, onPickEffort, currentPerm,
  onPickPerm, onUseDefaultPerm, currentPermissionProfile, permissionProfiles,
  onPickPermissionProfile, currentWebSearch, onPickWebSearch,
}: Props) {
  const isCmdMode = kind === "commands";
  const isPermMode = kind === "perms";
  const isEffortMode = kind === "efforts";
  const f = filter.toLowerCase();
  // Effort levels are per-model, so the effort sheet must be built from the model
  // currently selected, not just the engine.
  const MODELS = modelsFor(engine, catalog);
  const EFFORTS = engine === "antigravity" ? antigravityEfforts(antigravityOptions) : effortsFor(engine, currentModel, catalog);
  const PERMS = engine === "dsh" ? (dshPermissions ?? dsh?.permissions ?? []).map(p => ({ id: p.value, name: dshPermissionLabel(p.value, p.name), ds: p.description, ic: "shield", danger: p.value === "danger-full-access" })) : engine === "antigravity" ? antigravityPermissions(antigravityOptions) : permsFor(engine);
  const PROFILES = permissionProfilesFor(permissionProfiles);

  // Prefix-match on the slash (same rule the composer uses to decide visibility),
  // preserving group headers that still have matches.
  const groups: { name: string; cmds: Cmd[] }[] = [];
  if (isCmdMode) {
    for (const c of commandsFor(engine)) {
      if (isCmd(c)) {
        if (!f || c.slash.toLowerCase().startsWith(f)) {
          if (!groups.length) groups.push({ name: "", cmds: [] });
          groups[groups.length - 1].cmds.push(c);
        }
      } else {
        groups.push({ name: (c as CmdGroup).g, cmds: [] });
      }
    }
  }
  const visible = groups.filter((g) => g.cmds.length > 0);

  const title = isCmdMode ? "命令面板"
    : isPermMode ? (engine === "codex" ? "权限与执行环境" : "选择权限模式")
    : isEffortMode ? "选择思考强度" : "选择模型";

  return (
    <CenteredSheet open={open} label={isCmdMode && filter ? `/${filter}` : title}
      onClose={onClose} className={isPermMode ? `permission-sheet${engine === "dsh" ? " dsh-permission-sheet" : ""}` : ""}>
        <div className="sheet-scroll">
          {isCmdMode ? (
            visible.map((g, gi) => (
              <div key={gi}>
                <div className="cmd-group">{g.name}</div>
                {g.cmds.map((c) => (
                  <button key={c.slash} className="cmd" onClick={() => onPickCommand?.(c.slash)}>
                    <span className="cmd-ic"><Icon name={c.ic} size={17} /></span>
                    <span className="cmd-tx">
                      <span className="cmd-nm"><span className="slash">/{c.slash}</span></span>
                      <span className="cmd-ds">{c.name} — {c.ds}</span>
                    </span>
                    <span className="cmd-kbd">↵</span>
                  </button>
                ))}
              </div>
            ))
          ) : isPermMode ? (
            <>
              {engine === "codex" && <div className="cmd-group">审批方式</div>}
              <div className={`permission-options permission-approvals${engine === "dsh" && onUseDefaultPerm ? " permission-with-default" : ""}`}>
                {onUseDefaultPerm && (
                  <button className={"cmd" + (!currentPerm ? " sel" : "")}
                    onClick={onUseDefaultPerm}>
                    <span className="cmd-ic"><Icon name="shield" size={17} /></span>
                    <span className="cmd-tx">
                      <span className="cmd-nm">默认权限</span>
                      <span className="cmd-ds">{engine === "dsh" ? "使用 DSH 原生默认设置" : "使用新会话的默认权限设置"}</span>
                    </span>
                    {!currentPerm && <span className="cmd-check"><Icon name="check" size={19} /></span>}
                  </button>
                )}
                {PERMS.map((p) => (
                  <button
                    key={p.id}
                    className={"cmd" + (p.id === currentPerm ? " sel" : "") + (p.danger ? " danger" : "")}
                    onClick={() => onPickPerm?.(p.id)} disabled={engine === "dsh" && p.id === "custom"}
                  >
                    <span className="cmd-ic"><Icon name={p.ic} size={17} /></span>
                    <span className="cmd-tx">
                      <span className="cmd-nm">{p.name}</span>
                      <span className="cmd-ds">{p.ds}</span>
                    </span>
                    {p.id === currentPerm
                      ? <span className="cmd-check"><Icon name="check" size={19} /></span>
                      : <span className="cmd-kbd" />}
                  </button>
                ))}
              </div>
              {engine === "codex" && (
                <>
                  <div className="cmd-group">执行环境</div>
                  <div className="permission-options permission-profiles">
                    {PROFILES.map((profile) => (
                      <button
                        key={profile.id}
                        className={"cmd" + (profile.id === currentPermissionProfile ? " sel" : "") + (profile.danger ? " danger" : "")}
                        onClick={() => onPickPermissionProfile?.(profile.id)}
                        disabled={!profile.allowed}
                        title={profile.allowed
                          ? profile.id
                          : `${profile.id} · 当前机器策略不允许选择`}
                      >
                        <span className="cmd-ic"><Icon name={profile.ic} size={17} /></span>
                        <span className="cmd-tx">
                          <span className="cmd-nm">{profile.name}</span>
                          <span className="cmd-ds">{profile.ds}{
                            profile.allowed ? "" : " · 当前策略不可用"
                          }</span>
                        </span>
                        {profile.id === currentPermissionProfile
                          ? <span className="cmd-check"><Icon name="check" size={19} /></span>
                          : <span className="cmd-kbd" />}
                      </button>
                    ))}
                  </div>
                  {PROFILES.length === 0 && (
                    <div className="cmd-empty">当前目录没有可选执行环境</div>
                  )}
                  <div className="cmd-group">网页搜索</div>
                  <div className="cmd-search">
                    <button type="button"
                      className={currentWebSearch === "cached" ? "sel" : ""}
                      onClick={() => onPickWebSearch?.("cached")}>
                      Cached
                    </button>
                    <button type="button"
                      className={currentWebSearch === "live" ? "sel" : ""}
                      onClick={() => onPickWebSearch?.("live")}>
                      Live
                    </button>
                  </div>
                  <div className="cmd-search-note">
                    Live 使用实时网页结果；切换会无损重连当前空闲会话。
                  </div>
                </>
              )}
            </>
          ) : isEffortMode ? (
            EFFORTS.length === 0 ? <>
              <div className="cmd-empty" role="status">{MODELS.some(model => model.id === currentModel)
                ? "当前模型未提供可选思考强度。" : "暂未读取到当前模型的思考强度。"}</div>
              {onRequestModels && <button type="button" className="cmd" onClick={onRequestModels}>
                <span className="cmd-ic"><Icon name="refresh" size={17} /></span>
                <span className="cmd-tx"><span className="cmd-nm">重新读取模型列表</span></span>
              </button>}
            </> : EFFORTS.map((ef) => (
              <button
                key={ef.id}
                className={"cmd" + (
                  effortIsSelectable(currentEffort) && ef.id === currentEffort
                    ? " sel" : "")}
                onClick={() => onPickEffort?.(ef.id)}
              >
                <span className="cmd-ic"><Icon name={ef.ic} size={17} /></span>
                <span className="cmd-tx">
                  <span className="cmd-nm">{ef.name}</span>
                  <span className="cmd-ds">{ef.ds}</span>
                </span>
                {effortIsSelectable(currentEffort) && ef.id === currentEffort
                  ? <span className="cmd-check"><Icon name="check" size={19} /></span>
                  : <span className="cmd-kbd" />}
              </button>
            ))
          ) : MODELS.length === 0 ? (
            <>
              <div className="cmd-empty" role="status">暂未读取到模型列表。</div>
              {onRequestModels && <button type="button" className="cmd" onClick={onRequestModels}>
                <span className="cmd-ic"><Icon name="refresh" size={17} /></span>
                <span className="cmd-tx"><span className="cmd-nm">重新读取模型列表</span></span>
              </button>}
            </>
          ) : engine === "dsh" ? (
            <DshModelOptions models={MODELS} current={currentModel} onPick={onPickModel} />
          ) : (
            MODELS.map((m) => (
              <button
                key={m.id}
                className={"cmd" + (m.id === currentModel ? " sel" : "")}
                aria-pressed={m.id === currentModel}
                onClick={() => onPickModel?.(m.id)}
              >
                <span className="cmd-tx">
                  <span className="cmd-nm">{m.name}</span>
                  <span className="cmd-ds">{m.ds}</span>
                </span>
                {m.id === currentModel
                  ? <span className="cmd-check"><Icon name="check" size={19} /></span>
                  : <span className="cmd-kbd" />}
              </button>
            ))
          )}
        </div>
    </CenteredSheet>
  );
}
