import { useRef, type CSSProperties } from "react";
import { createPortal } from "react-dom";
import { deviceProtocolBlocked } from "../device-version";
import { Icon } from "../icons";
import { useHeaderMenu } from "../use-header-menu";
import type { RemoteDevice } from "./DeviceSheet";

export function DeviceSelector({ currentId, devices, online, onOpen, onSelect }: {
  currentId: string;
  devices: RemoteDevice[];
  online: boolean;
  onOpen: () => void;
  onSelect: (id: string) => void;
}) {
  const trigger = useRef<HTMLButtonElement>(null);
  const { mode, setMode, hover, cancelHover } = useHeaderMenu(trigger);
  const label = devices.find(device => device.machine_id === currentId)?.label ?? currentId;
  const rect = mode && trigger.current?.getBoundingClientRect();
  const manage = () => {
    setMode(null);
    onOpen();
  };
  return <>
    <button type="button" ref={trigger} className={`device-trigger${online ? " online" : ""}`}
      {...hover} onPointerDown={cancelHover} onClick={manage} aria-label="设备中心"
      aria-expanded={!!rect} title={rect ? undefined : `${label} · ${online ? "在线" : "离线"}`}>
      <Icon name="devices" size={18} />
      <span>{label}</span><i />
    </button>
    {rect && createPortal(
      <div className="header-menu-scrim" data-hover {...hover} role="group" aria-label="切换设备"
        style={{ "--header-menu-top": `${rect.bottom + 8}px`,
          "--header-menu-right": `${window.innerWidth - rect.right}px` } as CSSProperties}>
        <div className="header-menu-card compact header-menu-items device-quick-menu">
          {devices.map(device => {
            const current = device.machine_id === currentId;
            const connected = current ? online : device.online;
            return <button key={device.machine_id} type="button" className="header-menu-item"
              tabIndex={-1} aria-current={current || undefined} onClick={() => {
                setMode(null);
                onSelect(device.machine_id);
              }}>
              <Icon name={current ? "check" : "devices"} size={16} />
              <b>{device.label}</b>
              <span className={`device-presence ${connected ? "online" : "offline"}`}>
                {deviceProtocolBlocked(device.compatibility) ? "需要更新" : connected ? "在线" : "离线"}
              </span>
            </button>;
          })}
          <button className="header-menu-item" type="button" tabIndex={-1} onClick={manage}>
            <Icon name="sliders" size={16} /><b>管理设备</b><Icon name="chevron-right" size={16} />
          </button>
        </div>
      </div>, document.body)}
  </>;
}
