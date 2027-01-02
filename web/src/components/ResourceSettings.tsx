import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type RefObject } from "react";
import { Icon } from "../icons";
import type { ResourceMode, ResourceProfile } from "../protocol";
import { browserResourceMode, setBrowserResourceMode, subscribeResourceMode, WEB_RESOURCE_PROFILES } from "../resource-profiles";
import { uuid } from "../util";
import type { RelayWs } from "../ws";
import "./ResourceSettings.css";

export interface ResourceDevice {
  machineId: string;
  online: boolean;
  maintenance: boolean;
  ws: RefObject<Pick<RelayWs, "requestResourceProfile"> | null>;
  listener: RefObject<((event: ResourceProfile) => boolean) | null>;
}

const modes = [
  { id: "performance", name: "高性能", icon: "gauge5" },
  { id: "balanced", name: "平衡", icon: "balance" },
  { id: "low_memory", name: "节省内存", icon: "leaf" },
] as const;

function ModePicker({ label, value, disabled, onChange }: {
  label: string; value?: ResourceMode | null; disabled?: boolean; onChange: (mode: ResourceMode) => void;
}) {
  return <div className="resource-picker" role="radiogroup" aria-label={label}>
    {modes.map(option => <label key={option.id}>
      <input type="radio" name={label} value={option.id} checked={value === option.id} disabled={disabled}
        onChange={() => onChange(option.id)} />
      <Icon name={option.icon} size={17} />{option.name}
    </label>)}
  </div>;
}

function BrowserSettings() {
  const selected = useSyncExternalStore(subscribeResourceMode, browserResourceMode);
  const budget = WEB_RESOURCE_PROFILES[selected];
  const [saved, setSaved] = useState(true);
  return <section>
    <h3><Icon name="globe" size={18} />本浏览器</h3>
    <p>仅影响当前浏览器，同一站点的标签页会同步更新。全局搜索范围由运行设备决定。</p>
    <ModePicker label="本浏览器" value={selected} onChange={mode => setSaved(setBrowserResourceMode(mode))} />
    <div className="resource-summary" aria-live="polite">
      <span>图片缓存 <b>{budget.historyImages + budget.inlineImages} 张</b></span>
      <span>会话缓存 <b>{budget.runtimes} 个</b></span>
      <span>后台预览 <b>{budget.previews} 个</b></span>
      <span>历史预取 <b>{budget.prefetch ? "开" : "关"}</b></span>
    </div>
    {!saved && <p role="alert">浏览器禁止保存偏好，本次选择仅在当前页面生效。</p>}
  </section>;
}

function DeviceSettings({ machineId, ws, listener, online, maintenance, name }: ResourceDevice & { name: string }) {
  const available = online && !maintenance;
  const [profile, setProfile] = useState<ResourceProfile>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pending = useRef<string | null>(null);
  const timeout = useRef<number | undefined>(undefined);
  const request = useCallback((mode?: ResourceMode, reclaim?: boolean) => {
    if (pending.current) return;
    const id = uuid();
    pending.current = id;
    setError("");
    setBusy(true);
    if (!ws.current?.requestResourceProfile(machineId, id, mode, reclaim)) {
      pending.current = null;
      setError("暂时无法连接这台设备。");
      setBusy(false);
      return;
    }
    timeout.current = window.setTimeout(() => {
      pending.current = null;
      setBusy(false);
      setError("设备尚未确认，请重新读取当前设置。");
    }, 10_000);
  }, [machineId, ws]);

  useEffect(() => {
    if (!available) return;
    listener.current = msg => {
      // A direct response is local to this request. Other clients publish
      // device changes without an id, never as an ACK for our own write.
      if (msg.request_id && msg.request_id !== pending.current) return false;
      if (msg.request_id) {
        window.clearTimeout(timeout.current);
        pending.current = null;
        setBusy(false);
      }
      if (msg.mode) setProfile(msg);
      setError(msg.error ?? "");
      return true;
    };
    request();
    return () => {
      listener.current = null;
      pending.current = null;
      window.clearTimeout(timeout.current);
    };
  }, [listener, available, request]);

  const disabled = !available || !profile?.mode || busy || !!error;
  const status = maintenance ? "更新中" : !online ? "离线" : busy ? profile ? "正在保存…" : "正在读取…" : "";
  return <section>
    <h3><Icon name="devices" size={18} />运行设备 <span title={name}>{name}</span>
      <small role="status">{status}</small></h3>
    <p>这台设备上的会话共用此设置，其他客户端会同步更新。</p>
    <ModePicker label="运行设备" value={profile?.mode} disabled={disabled} onChange={request} />
    {maintenance ? <p>设备正在更新，完成后会自动读取当前设置。</p>
      : !online && <p>设备上线后可调整，已有设置继续生效。</p>}
    {error && <p role="alert">{error} <button type="button" onClick={() => request()}>重新读取</button></p>}
    {profile?.mode && <div className="resource-summary" aria-live="polite">
      <span>每会话回放 <b>{mib(profile.replay_bytes)}</b></span>
      <span>Codex 详情 <b>{mib(profile.detail_bytes)}</b></span>
      <span>历史预取 <b>{profile.prefetch ? "开" : "关"}</b></span>
      <span>全局搜索 <b>{profile.mode === "low_memory" ? "仅会话信息" :
        profile.mode === "balanced" ? "自动查正文，减少缓存" : "自动查正文"}</b></span>
    </div>}
    {profile?.mode && (profile.claude_idle_reclaim == null
      ? <p>升级这台设备的 Wrapper 后，可开启 Claude 空闲回收。</p>
      : <div className="resource-idle">
        <label>Claude Code 空闲回收
          <input type="checkbox" role="switch" checked={profile.claude_idle_reclaim}
            disabled={disabled} onChange={event => request(profile.mode ?? undefined, event.target.checked)} />
        </label>
        <p>{profile.claude_idle_seconds
          ? `开启后，连续空闲 ${profile.claude_idle_seconds / 60} 分钟的会话会释放进程。下次发消息或调整设置时自动恢复，首次响应可能稍慢。`
          : "高性能模式下暂停回收。开启后，平衡模式等待 60 分钟，节省内存模式等待 15 分钟。"}
        </p>
        {!!profile.claude_sleeping && <p>已休眠 {profile.claude_sleeping} 个会话，浏览历史不会唤醒。</p>}
        {!!profile.claude_unconfirmed && <p role="status">{profile.claude_unconfirmed} 个会话正在确认进程状态，确认前暂停发送。</p>}
      </div>)}
  </section>;
}

function mib(bytes?: number | null) {
  return bytes == null ? "—" : (bytes / 1024 / 1024).toLocaleString(undefined, { maximumFractionDigits: 2 }) + " MiB";
}

export function ResourceSettings({ device, name }: { device?: ResourceDevice; name?: string }) {
  return <div className="resource-settings">
    {device && <DeviceSettings key={JSON.stringify([device.machineId, device.online, device.maintenance])}
      {...device} name={name || device.machineId} />}
    <BrowserSettings />
    <aside><Icon name="info" size={15} />
      <p>节省内存时，旧内容可能需要重新加载。切换模式不会关闭会话或删除历史。</p>
    </aside>
  </div>;
}
