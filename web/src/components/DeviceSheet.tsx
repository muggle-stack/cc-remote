import { useEffect, useState } from "react";
import { deviceInstallCommand } from "../device-install";
import { Icon } from "../icons";
import { deviceProtocolBlocked, deviceVersionNotice, type DeviceCompatibility } from "../device-version";
import { ENGINE_LABELS } from "../protocol";
import type { DeviceSurfacePreference } from "../surface-preferences";
import { PanelCloseButton, PanelRowMenu, RefreshButton } from "./PanelActions";

declare const __CC_REMOTE_INSTALL_COMMAND__: string;

export interface RemoteDevice {
  history_archive?: boolean;
  machine_id: string;
  label: string;
  platform: string;
  hostname: string;
  created_at: number | null;
  last_seen: number | null;
  online: boolean;
  file_preview?: boolean;
  managed: boolean;
  compatibility?: DeviceCompatibility;
}

export interface PairingState {
  enabled: boolean;
  expires_at: number | null;
}

interface Props {
  open: boolean;
  currentId: string;
  devices: RemoteDevice[];
  surfaceFor: (machineId: string) => Pick<DeviceSurfacePreference, "engine" | "space"> | undefined;
  pairing: PairingState;
  onDevices: (devices: RemoteDevice[], pairing: PairingState) => void;
  onSelect: (machineId: string) => void;
  onClose: () => void;
}

async function responseError(response: Response): Promise<string> {
  try {
    const payload = await response.json();
    return typeof payload?.error === "string" ? payload.error : `HTTP ${response.status}`;
  } catch {
    return `HTTP ${response.status}`;
  }
}

export function DeviceSheet({
  open, currentId, devices, surfaceFor, pairing, onDevices, onSelect, onClose,
}: Props) {
  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pairCode, setPairCode] = useState<string | null>(null);
  const [pairExpires, setPairExpires] = useState<number | null>(null);
  const [adding, setAdding] = useState(false);
  const [source, setSource] = useState(false);
  const [origin, setOrigin] = useState("");
  const [localPreview, setLocalPreview] = useState(false);
  const [showCommand, setShowCommand] = useState(false);
  const [editing, setEditing] = useState<string | null>(null);
  const [label, setLabel] = useState("");
  const [now, setNow] = useState(Date.now);
  const [copied, setCopied] = useState<"command" | "code" | null>(null);

  const refresh = async () => {
    setLoading(true);
    setRefreshing(true);
    try {
      const response = await fetch("/api/devices", {
        credentials: "same-origin", cache: "no-store",
      });
      if (!response.ok) throw new Error(await responseError(response));
      const payload = await response.json();
      if (!Array.isArray(payload?.devices)) throw new Error("invalid_device_list");
      setOrigin(typeof payload.public_origin === "string" ? payload.public_origin : window.location.origin);
      setLocalPreview(payload.local_preview === true);
      const nextPairing = payload.pairing ?? { enabled: false, expires_at: null };
      onDevices(payload.devices, nextPairing);
      if (!nextPairing.enabled || (pairExpires && nextPairing.expires_at !== pairExpires)) {
        setPairCode(null);
        setPairExpires(null);
        if (pairCode && !nextPairing.enabled && pairExpires && pairExpires * 1000 > Date.now()) {
          setAdding(false);
        }
      }
      setError(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "device_list_failed");
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  };

  useEffect(() => {
    if (open) void refresh();
    else {
      setEditing(null); setError(null); setAdding(false); setSource(false);
      setShowCommand(false); setOrigin(""); setCopied(null);
    }
  }, [open]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!open || (!pairing.enabled && !pairCode)) return;
    const timer = window.setInterval(() => void refresh(), 3000);
    return () => window.clearInterval(timer);
  }, [open, pairing.enabled, pairCode]); // eslint-disable-line react-hooks/exhaustive-deps

  const expiresAt = pairExpires ?? pairing.expires_at;
  useEffect(() => {
    if (!open || !expiresAt) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [open, expiresAt]);
  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(null), 1500);
    return () => window.clearTimeout(timer);
  }, [copied]);
  const pairCommand = deviceInstallCommand(__CC_REMOTE_INSTALL_COMMAND__, origin, source);
  const expanded = adding || pairing.enabled || !!pairCode;
  const remaining = expiresAt == null ? null : Math.max(0, Math.ceil((expiresAt * 1000 - now) / 1000));
  const copy = async (kind: "command" | "code") => {
    try {
      await navigator.clipboard.writeText(kind === "command" ? pairCommand : pairCode ?? "");
      setCopied(kind);
    } catch {
      if (kind === "command") setShowCommand(true);
      setError("复制失败，请长按或选中文字手动复制。");
    }
  };

  if (!open) return null;

  const startPairing = async () => {
    setLoading(true);
    try {
      const response = await fetch("/api/devices/pairing", {
        method: "POST", credentials: "same-origin",
      });
      if (!response.ok) throw new Error(await responseError(response));
      const payload = await response.json();
      setCopied(null);
      setPairCode(payload.code);
      setPairExpires(payload.expires_at);
      onDevices(devices, { enabled: true, expires_at: payload.expires_at });
      setError(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "pairing_failed");
    } finally {
      setLoading(false);
    }
  };

  const stopPairing = async () => {
    setLoading(true);
    try {
      const response = await fetch("/api/devices/pairing", {
        method: "DELETE", credentials: "same-origin",
      });
      if (!response.ok) throw new Error(await responseError(response));
      setPairCode(null);
      setPairExpires(null);
      setAdding(false);
      onDevices(devices, { enabled: false, expires_at: null });
      setError(null);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "pairing_close_failed");
    } finally {
      setLoading(false);
    }
  };

  const saveLabel = async (device: RemoteDevice) => {
    const next = label.trim();
    if (!next || next.length > 64) return;
    setLoading(true);
    try {
      const response = await fetch(`/api/devices/${encodeURIComponent(device.machine_id)}`, {
        method: "PATCH", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label: next }),
      });
      if (!response.ok) throw new Error(await responseError(response));
      setEditing(null);
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "rename_failed");
      setLoading(false);
    }
  };

  const revoke = async (device: RemoteDevice) => {
    if (!window.confirm(`移除设备「${device.label}」？该设备会立即断开，需要重新配对才能接入。`)) return;
    setLoading(true);
    try {
      const response = await fetch(`/api/devices/${encodeURIComponent(device.machine_id)}`, {
        method: "DELETE", credentials: "same-origin",
      });
      if (!response.ok) throw new Error(await responseError(response));
      if (currentId === device.machine_id) {
        const replacement = devices.find((item) => item.machine_id !== device.machine_id);
        if (replacement) onSelect(replacement.machine_id);
      }
      await refresh();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "revoke_failed");
      setLoading(false);
    }
  };

  return <>
    <div className="scrim show" onClick={onClose} />
    <section className="device-sheet" role="dialog" aria-modal="true" aria-label="设备中心">
      <header>
        <div><b><Icon name="devices" size={20} />设备中心</b><small>连接运行 Claude / Codex 的机器</small></div>
        <div className="device-head-actions">
          <RefreshButton busy={refreshing} failed={!!error} disabled={loading}
            onClick={() => void refresh()} label="刷新设备" />
          <PanelCloseButton onClick={onClose} label="关闭设备中心" />
        </div>
      </header>
      <div className="device-body">
        {error && <div className="device-error">{error}</div>}
        {localPreview ? <section className="device-pairing">
          <div><b>本机体验</b><p>仅这台电脑可访问。要从手机连接，请先部署服务器。</p></div>
        </section> : <section className="device-pairing">
          <div>
            <b>添加设备</b>
            <p>{expanded ? "在运行 Codex 或 Claude 的电脑上操作" : "连接一台 Mac 或 Linux 电脑"}</p>
          </div>
          {!expanded
            ? <button onClick={() => setAdding(true)}><Icon name="plus" size={14} />添加设备</button>
            : !pairing.enabled && !pairCode
            ? <button className="subtle" onClick={() => setAdding(false)}>收起</button>
            : <button className="subtle" disabled={loading} onClick={() => void stopPairing()}>结束配对</button>}
          {expanded && <div className="device-code">
            <div className="device-install-mode" role="group" aria-label="接入方式">
              {[false, true].map(option => <button key={String(option)} aria-pressed={source === option}
                onClick={() => { setSource(option); setCopied(null); setShowCommand(false); }}>
                {option ? "源码环境" : "安装并配对"}
              </button>)}
            </div>
            <b>1 · {source ? "在已配置好的源码环境中配对" : "在电脑终端安装设备端"}</b>
            <p>{source ? "仅写入凭据。配对后需自行启动 Wrapper，并按原方式更新。" :
              "自动识别系统并校验安装包。已有设备可在「检查更新」中查看更新方式。"}</p>
            {pairCommand ? <>
              <div className="device-command">
                <button onClick={() => void copy("command")}>
                  <Icon name={copied === "command" ? "check" : "copy"} size={15} />
                  {copied === "command" ? "命令已复制" : source ? "复制配对命令" : "复制安装命令"}
                </button>
                <button aria-expanded={showCommand} onClick={() => setShowCommand(!showCommand)}>
                  {showCommand ? "收起命令" : "查看命令"}
                </button>
              </div>
              {showCommand && <code className="device-install-script">{pairCommand}</code>}
            </> : <p>{origin ? "配对需要 HTTPS 服务地址，请检查服务器的 PUBLIC_ORIGIN。" : "正在获取服务器地址…"}</p>}
            <b>2 · 终端提示时再生成配对码</b>
            {(!pairCode || remaining === 0) && <>
              <p>{remaining === 0 ? "配对码已过期，请重新生成。" : pairing.enabled ? "重新生成会使之前的配对码失效。" :
                "将配对码粘贴到终端，按回车确认。每个码只能用一次。"}</p>
              <div className="device-command">
                <button disabled={loading} onClick={() => void startPairing()}>
                  {pairing.enabled || pairCode ? "重新生成配对码" : "生成配对码"}
                </button>
              </div>
            </>}
            {pairCode && remaining !== 0 && <>
              <div className="device-pairing-meta">
                <span><code>{pairCode}</code><button className="iconbtn panel-action"
                  aria-label={copied === "code" ? "配对码已复制" : "复制配对码"}
                  onClick={() => void copy("code")}><Icon name={copied === "code" ? "check" : "copy"} size={17} /></button></span>
                {remaining !== null && <small title={`有效期至 ${new Date(expiresAt! * 1000).toLocaleTimeString()}`}>
                  <Icon name="clock" size={14} />{`剩余 ${String(Math.floor(remaining / 60)).padStart(2, "0")}:${String(remaining % 60).padStart(2, "0")}`}
                </small>}
                <button className="device-new-code" disabled={loading} onClick={() => void startPairing()}>重新生成配对码</button>
              </div>
              <p className="device-pairing-status"><i aria-hidden="true" />等待输入，终端不会显示已粘贴的字符。</p>
            </>}
          </div>}
        </section>}
        <section className="device-list">
          <h3>我的设备 <span>{devices.length}</span></h3>
          {!devices.length && !loading && <div className="device-empty">尚未发现设备</div>}
          {devices.map((device) => {
            const surface = surfaceFor(device.machine_id);
            const platform = device.platform === "darwin" ? "macOS"
              : device.platform === "linux" ? "Linux" : device.platform || "手工配置";
            const workspace = surface && (surface.space === "work" ? "Work" : "Code");
            const detail = [platform, workspace, device.hostname].filter(Boolean).join(" · ");
            return <article key={device.machine_id}
              className={device.machine_id === currentId ? "current" : ""}>
              <div className="device-row"><button className="device-main" aria-current={device.machine_id === currentId ? "true" : undefined}
                onClick={() => onSelect(device.machine_id)}>
                <span className="device-glyph"><Icon name="devices" /></span>
                <span>
                  <span className="device-name-line">
                    <b title={device.label}>{device.label}</b>
                    {surface && <span className={`device-engine-label ${surface.engine}`}>
                      <span aria-hidden="true">· </span>{ENGINE_LABELS[surface.engine]}
                    </span>}
                  </span>
                  <small title={detail}>{detail}</small>
                </span>
                <span className={`device-presence ${device.online ? "online" : "offline"}`}>
                  {deviceProtocolBlocked(device.compatibility) ? "需要更新" : device.online ? "在线" : "离线"}
                </span>
              </button>
              {device.managed && <PanelRowMenu label={`管理设备 ${device.label}`} disabled={loading} items={[
                { label: "重命名", onClick: () => { setEditing(device.machine_id); setLabel(device.label); } },
                { label: "移除设备", danger: true, onClick: () => void revoke(device) },
              ]} />}</div>
              {deviceVersionNotice(device.compatibility) && <p className={deviceProtocolBlocked(device.compatibility)
                ? "device-error" : "device-version-note"}>
                {deviceVersionNotice(device.compatibility)}
              </p>}
              {editing === device.machine_id && <form className="device-rename"
                onSubmit={(event) => { event.preventDefault(); void saveLabel(device); }}>
                <input autoFocus aria-label="设备名称" maxLength={64} value={label}
                  onChange={(event) => setLabel(event.target.value)} />
                <button type="submit" disabled={loading}>保存</button>
                <button type="button" onClick={() => setEditing(null)}>取消</button>
              </form>}
            </article>;
          })}
        </section>
      </div>
    </section>
  </>;
}
