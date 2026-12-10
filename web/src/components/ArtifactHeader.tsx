import { useContext, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Icon } from "../icons";
import { isAbsolutePreviewPath } from "../preview-path";
import { PanelVisible } from "../right-panel-presentation";
import "./ArtifactHeader.css";

interface PreviewDeviceChoice {
  id: string;
  label: string;
  available: boolean;
  online: boolean;
}

export interface PreviewDeviceSelection {
  current: PreviewDeviceChoice;
  choices: PreviewDeviceChoice[];
  sessionDevice: string;
  needsFilePath: boolean;
  onOpen: () => void;
  onSelect: (deviceId: string, path?: string) => boolean;
}

/** Keep preview navigation separate from mode controls; media needs only one row. */
export function ArtifactHeader({ title, path, onBack, backLabel, onClose, onReload,
  reloadDisabled, tabs, modes, actions, convertedFrom, previewDevice }: {
  title: string; path: string;
  onBack?: () => void; backLabel?: string;
  onClose: () => void; onReload?: () => void; reloadDisabled?: boolean;
  tabs?: ReactNode; modes?: ReactNode; actions: ReactNode; convertedFrom?: string;
  previewDevice?: PreviewDeviceSelection;
}) {
  const visible = useContext(PanelVisible);
  const [open, setOpen] = useState<"file" | "device" | null>(null);
  const [pathDevice, setPathDevice] = useState<PreviewDeviceChoice | null>(null);
  const [devicePath, setDevicePath] = useState("");
  const trigger = useRef<HTMLButtonElement>(null);
  const deviceTrigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const pathInput = useRef<HTMLInputElement>(null);
  const id = useId();

  useEffect(() => {
    const node = menu.current;
    if (!open || !visible || !node) return;
    const activeTrigger = open === "file" ? trigger : deviceTrigger;
    node.focus({ preventScroll: true });
    const outside = (event: PointerEvent | FocusEvent) => {
      if (event.target instanceof Node && !node.contains(event.target)
          && !trigger.current?.contains(event.target)
          && !deviceTrigger.current?.contains(event.target)) setOpen(null);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || event.isComposing) return;
      event.preventDefault(); event.stopPropagation();
      setOpen(null); activeTrigger.current?.focus({ preventScroll: true });
    };
    // Sandboxed previews cannot bubble their pointer events to this document.
    const blur = () => setOpen(null);
    document.addEventListener("pointerdown", outside, true);
    document.addEventListener("focusin", outside);
    document.addEventListener("keydown", escape, true);
    window.addEventListener("blur", blur);
    return () => {
      document.removeEventListener("pointerdown", outside, true);
      document.removeEventListener("focusin", outside);
      document.removeEventListener("keydown", escape, true);
      window.removeEventListener("blur", blur);
    };
  }, [open, visible]);
  useEffect(() => { if (!visible) setOpen(null); }, [visible]);
  useEffect(() => {
    if (open === "device" && !previewDevice) setOpen(null);
  }, [open, previewDevice]);
  useEffect(() => {
    if (pathDevice) pathInput.current?.focus({ preventScroll: true });
  }, [pathDevice]);

  const chooseDevice = (choice: PreviewDeviceChoice) => {
    if (!previewDevice) return;
    if (choice.id !== previewDevice.current.id) {
      if (previewDevice.needsFilePath && choice.id !== previewDevice.sessionDevice) {
        setDevicePath("");
        setPathDevice(choice);
        return;
      }
      if (!previewDevice.onSelect(choice.id)) return;
    }
    setOpen(null);
    deviceTrigger.current?.focus({ preventScroll: true });
  };

  const controls = <div className="artifact-preview-actions">{actions}</div>;
  return <header className="artifact-preview-head">
    {tabs && <div className="artifact-preview-tabs">{tabs}</div>}
    <div className={`artifact-preview-navigation${previewDevice ? " with-preview-device" : ""}`}>
      {onBack && <button type="button" className="iconbtn" onClick={onBack}
        aria-label={backLabel || "返回"} title={backLabel || "返回"}>
        <Icon name="chevron-left" size={18} />
      </button>}
      <button type="button" className="artifact-file-trigger" ref={trigger}
        aria-label={`文件信息：${title}`} aria-haspopup="dialog"
        aria-expanded={open === "file"} aria-controls={open === "file" ? id : undefined}
        onClick={() => setOpen(value => value === "file" ? null : "file")}>
        <span className="artifact-title">{title}</span>
        {convertedFrom && <span className="artifact-converted" title="转换后的 PDF 预览">
          {convertedFrom.toUpperCase()} → PDF
        </span>}
        <Icon name="chev" size={14} />
      </button>
      {previewDevice && <button type="button" ref={deviceTrigger} className="artifact-device-trigger"
        aria-label={`预览设备：${previewDevice.current.label}`} title={`预览设备：${previewDevice.current.label}`}
        aria-haspopup="dialog" aria-expanded={open === "device"}
        aria-controls={open === "device" ? id + "-device" : undefined} onClick={() => {
          if (open === "device") setOpen(null);
          else {
            setPathDevice(null);
            previewDevice.onOpen();
            setOpen("device");
          }
        }}>
        <Icon name="devices" size={15} />
        <span>{previewDevice.current.label}</span>
        <Icon name="chev" size={12} />
      </button>}
      {!modes && controls}
      <button type="button" className="iconbtn" onClick={onClose} aria-label="收起" title="收起">
        <Icon name="chevrons-right" />
      </button>
      {open === "file" && <div className="artifact-file-menu" role="dialog" aria-label="文件信息"
        tabIndex={-1} id={id} ref={menu}>
        <small>文件路径</small><p>{path || title}</p>
        {convertedFrom && <small>预览格式：{convertedFrom.toUpperCase()} → PDF</small>}
        {onReload && <button type="button" disabled={reloadDisabled} onClick={() => {
          setOpen(null); trigger.current?.focus({ preventScroll: true }); onReload();
        }}><Icon name="refresh" size={16} />重新读取</button>}
      </div>}
      {open === "device" && previewDevice && <div className="artifact-device-menu"
        role="dialog" aria-label="切换预览设备" tabIndex={-1} id={id + "-device"} ref={menu}>
        {pathDevice ? <form onSubmit={event => {
          event.preventDefault();
          if (isAbsolutePreviewPath(devicePath) && previewDevice.onSelect(pathDevice.id, devicePath)) {
            setOpen(null);
            deviceTrigger.current?.focus({ preventScroll: true });
          }
        }}>
          <label htmlFor={id + "-path"}>{pathDevice.label} 上的绝对文件路径</label>
          <input id={id + "-path"} ref={pathInput} value={devicePath} maxLength={4096}
            spellCheck={false} onChange={event => setDevicePath(event.target.value)} />
          <div className="artifact-device-form-actions">
            <button type="button" onClick={() => {
              setPathDevice(null); menu.current?.focus({ preventScroll: true });
            }}>返回</button>
            <button type="submit" disabled={!isAbsolutePreviewPath(devicePath)}>打开</button>
          </div>
        </form> : previewDevice.choices.map(choice => <button type="button" key={choice.id}
          className="artifact-device-option" aria-current={choice.id === previewDevice.current.id || undefined}
          disabled={!choice.available} onClick={() => chooseDevice(choice)}>
          <span>{choice.label}</span>
          {choice.id === previewDevice.current.id ? <Icon name="check" size={14} />
            : <small>{choice.available ? "在线" : choice.online ? "暂不可用" : "离线"}</small>}
        </button>)}
      </div>}
    </div>
    {modes && <div className="artifact-preview-toolbar">{modes}{controls}</div>}
  </header>;
}
