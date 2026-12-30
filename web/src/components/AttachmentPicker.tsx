import { lazy, Suspense, useContext, useEffect, useRef, useState, type ChangeEvent, type ReactNode } from "react";
import { PanelVisible } from "../right-panel-presentation";
import { Icon } from "../icons";
const CenteredSheet = lazy(() => import("./CenteredSheet").then(module => ({ default: module.CenteredSheet })));

export function AttachmentDropOverlay() {
  return <div className="drop-overlay drop-overlay-main" aria-hidden="true">
    <div className="drop-card">
      <span className="dc-ic"><Icon name="plus" size={36} /></span>
      <div className="dc-tx">松开以添加附件</div>
      <div className="dc-sub">图片和文件将添加到当前草稿</div>
    </div>
  </div>;
}

export function AttachmentPicker({ onPick, disabled = false, className = "cmdbtn",
  label = "添加附件", children }: {
  onPick: (files: FileList) => void;
  disabled?: boolean;
  className?: string;
  label?: string;
  children?: ReactNode;
}) {
  const visible = useContext(PanelVisible);
  const [open, setOpen] = useState(false);
  useEffect(() => { if (!visible) setOpen(false); }, [visible]);
  const photos = useRef<HTMLInputElement>(null);
  const files = useRef<HTMLInputElement>(null);
  const camera = useRef<HTMLInputElement>(null);
  const imported = (event: ChangeEvent<HTMLInputElement>) => {
    // The importer snapshots only the files that fit the remaining attachment
    // capacity. Let it capture the FileList synchronously before resetting it.
    try {
      const selected = event.currentTarget.files;
      if (selected?.length) onPick(selected);
    } finally {
      event.currentTarget.value = "";
    }
  };
  return <>
    <button type="button" className={className} disabled={disabled}
      aria-label={label} title={label} aria-haspopup="dialog" aria-expanded={open && !disabled}
      onClick={() => setOpen(!open)}>
      {children ?? <Icon name="paperclip" size={19} />}
    </button>
    <input ref={photos} type="file" accept="image/*" multiple hidden aria-label="添加照片" onChange={imported} />
    <input ref={files} type="file" multiple hidden aria-label="添加文件" onChange={imported} />
    <input ref={camera} type="file" accept="image/*" capture="environment" hidden aria-label="拍照" onChange={imported} />
    {visible && open && !disabled && <Suspense fallback={null}><CenteredSheet open label={label} onClose={() => setOpen(false)} maxWidth={380}>
      <div className="sheet-scroll attachment-choices">
        {[
          { name: "照片", description: "从相册选择图片", icon: "image", input: photos },
          { name: "文件", description: "添加文档、表格或其他文件", icon: "read", input: files },
          { name: "拍照", description: "使用相机拍摄照片", icon: "camera", input: camera },
        ].map(choice => <button key={choice.name} type="button" className="cmd" onClick={() => {
          // Keep the native picker inside the original user activation, with no
          // async import or delayed callback between the tap and input.click().
          choice.input.current?.click();
          setOpen(false);
        }}>
          <span className="cmd-ic"><Icon name={choice.icon} size={20} /></span>
          <span className="cmd-tx"><span className="cmd-nm">{choice.name}</span>
            <span className="cmd-ds">{choice.description}</span></span>
          <Icon name="chevron-right" size={15} />
        </button>)}
      </div>
    </CenteredSheet></Suspense>}
  </>;
}
