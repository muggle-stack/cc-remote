import { useCallback, useContext, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Icon } from "../icons";
import { isAbsolutePreviewPath } from "../preview-path";
import { PanelVisible } from "../right-panel-presentation";
import "./ArtifactHeader.css";

interface PreviewDeviceChoice {
  id: string;
  label: string;
  detail?: string;
  available: boolean;
  online: boolean;
}

export interface PreviewDeviceSelection {
  current: PreviewDeviceChoice;
  choices: PreviewDeviceChoice[];
  sessionDevice: string;
  needsFilePath: boolean;
  pathToEdit?: string;
  onOpen: () => void;
  onSelect: (deviceId: string, path?: string) => boolean;
}

function useArtifactMenu() {
  const visible = useContext(PanelVisible);
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const id = useId();
  const close = useCallback((restoreFocus = false) => {
    setOpen(false);
    if (restoreFocus) trigger.current?.focus({ preventScroll: true });
  }, []);

  useEffect(() => {
    const node = menu.current;
    if (!open || !visible || !node) return;
    node.focus({ preventScroll: true });
    const outside = (event: PointerEvent | FocusEvent) => {
      if (event.target instanceof Node && !node.contains(event.target)
          && !trigger.current?.contains(event.target)) close();
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented || event.isComposing) return;
      event.preventDefault(); event.stopPropagation();
      close(true);
    };
    // Sandboxed previews cannot bubble their pointer events to this document.
    const blur = () => close();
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
  }, [close, open, visible]);
  useEffect(() => { if (!visible) close(); }, [close, visible]);
  return { open, setOpen, trigger, menu, id, close };
}

export function ArtifactDevicePicker({ selection }: { selection: PreviewDeviceSelection }) {
  const { open, setOpen, trigger, menu, id, close } = useArtifactMenu();
  const [pathDeviceId, setPathDeviceId] = useState<string | null>(null);
  const [devicePath, setDevicePath] = useState("");
  const pathInput = useRef<HTMLInputElement>(null);
  const pathDevice = selection.choices.find(choice => choice.id === pathDeviceId);

  useEffect(() => {
    if (pathDeviceId) pathInput.current?.focus({ preventScroll: true });
  }, [pathDeviceId]);

  const editPath = (deviceId: string, path = "") => {
    setDevicePath(path);
    setPathDeviceId(deviceId);
  };
  const chooseDevice = (choice: PreviewDeviceChoice) => {
    if (choice.id !== selection.current.id) {
      if (selection.needsFilePath && choice.id !== selection.sessionDevice) {
        editPath(choice.id);
        return;
      }
      if (!selection.onSelect(choice.id)) return;
    }
    close(true);
  };

  return <div className="artifact-device-picker">
    <button type="button" ref={trigger} className="artifact-device-trigger"
      aria-label={`预览设备：${selection.current.label}`} title={`预览设备：${selection.current.label}`}
      aria-haspopup="dialog" aria-expanded={open} aria-controls={open ? id : undefined}
      onClick={() => {
        if (open) close();
        else {
          setPathDeviceId(null);
          selection.onOpen();
          setOpen(true);
        }
      }}>
      <Icon name="devices" size={15} />
      <span>{selection.current.label}</span>
      <Icon name="chev" size={12} />
    </button>
    {open && <div className="artifact-device-menu" role="dialog" aria-label="切换预览设备"
      tabIndex={-1} id={id} ref={menu}>
      {pathDevice ? <form onSubmit={event => {
        event.preventDefault();
        if (pathDevice.available && isAbsolutePreviewPath(devicePath)
            && selection.onSelect(pathDevice.id, devicePath)) close(true);
      }}>
        <label htmlFor={id + "-path"}>{pathDevice.label} 上的绝对文件路径</label>
        <input id={id + "-path"} ref={pathInput} value={devicePath} maxLength={4096}
          spellCheck={false} onChange={event => setDevicePath(event.target.value)} />
        <div className="artifact-device-form-actions">
          <button type="button" onClick={() => {
            setPathDeviceId(null); menu.current?.focus({ preventScroll: true });
          }}>返回</button>
          <button type="submit" disabled={!pathDevice.available || !isAbsolutePreviewPath(devicePath)}>打开</button>
        </div>
      </form> : <>
        {selection.choices.map(choice => {
          const current = choice.id === selection.current.id;
          return <button type="button" key={choice.id} className="artifact-device-option"
            aria-current={current || undefined} disabled={!choice.available} onClick={() => chooseDevice(choice)}>
            <Icon name="devices" size={15} />
            <span className="artifact-device-label">{choice.label}</span>
            {choice.detail && <small>{choice.detail}</small>}
            {!choice.available && <small>{choice.online ? "暂不可用" : "离线"}</small>}
            {current ? <Icon name="check" size={14} />
              : choice.available && !choice.detail && <span className="artifact-device-online" role="img" aria-label="在线" />}
          </button>;
        })}
        {selection.pathToEdit !== undefined && selection.current.available && <button type="button"
          className="artifact-device-option artifact-device-edit"
          onClick={() => editPath(selection.current.id, selection.pathToEdit)}>
          <span className="artifact-device-label">更正文件路径</span>
        </button>}
      </>}
    </div>}
  </div>;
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
  const { open, setOpen, trigger, menu, id, close } = useArtifactMenu();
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
        aria-expanded={open} aria-controls={open ? id : undefined}
        onClick={() => setOpen(value => !value)}>
        <span className="artifact-title">{title}</span>
        {convertedFrom && <span className="artifact-converted" title="转换后的 PDF 预览">
          {convertedFrom.toUpperCase()} → PDF
        </span>}
        <Icon name="chev" size={14} />
      </button>
      {previewDevice && <ArtifactDevicePicker selection={previewDevice} />}
      {!modes && controls}
      <button type="button" className="iconbtn" onClick={onClose} aria-label="收起" title="收起">
        <Icon name="chevrons-right" />
      </button>
      {open && <div className="artifact-file-menu" role="dialog" aria-label="文件信息"
        tabIndex={-1} id={id} ref={menu}>
        <small>文件路径</small><p>{path || title}</p>
        {convertedFrom && <small>预览格式：{convertedFrom.toUpperCase()} → PDF</small>}
        {onReload && <button type="button" disabled={reloadDisabled} onClick={() => {
          close(true); onReload();
        }}><Icon name="refresh" size={16} />重新读取</button>}
      </div>}
    </div>
    {modes && <div className="artifact-preview-toolbar">{modes}{controls}</div>}
  </header>;
}
