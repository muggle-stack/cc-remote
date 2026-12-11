import { useContext, useState } from "react";
import { samePinSource, type PinnedTurn, type PinSource } from "../turn-pins";
import { ENGINE_LABELS } from "../protocol";
import { RemoteViewerContext } from "../remote-viewer-context";
import { ViewerPagesContext } from "../viewer-pages-context";
import { Icon } from "../icons";
import { MessageBlock } from "./MessageBlock";
import { PanelCloseButton } from "./PanelActions";
import { PanelExpandButton, PanelFrame } from "./RightPanelPresentation";
import { PanelResizer } from "./PanelResizer";

export function PinnedTurnsPanel({ pins, loading, currentSource, devices, onClose, onRemove,
  onJump, jumpBlockReason, jumping, message }: {
  pins: PinnedTurn[];
  loading: boolean;
  currentSource: PinSource | null;
  devices: readonly { machine_id: string; label: string }[];
  onClose: () => void;
  onRemove: (key: string) => void;
  onJump: (pin: PinnedTurn) => void;
  jumpBlockReason: (pin: PinnedTurn) => string | null;
  jumping: string | null;
  message: string;
}) {
  const [selected, setSelected] = useState<string | null>(null);
  const viewer = useContext(RemoteViewerContext);
  const pages = useContext(ViewerPagesContext);
  const selectedKey = selected === "" || pins.some(pin => pin.id === selected) ? selected : pins[0]?.id;
  return (
    <PanelFrame className="artifact-panel pinned-turns-panel" role="region" label="置顶问答">
      <PanelResizer ariaLabel="调整置顶问答面板宽度" />
      <header className="artifact-head pinned-turns-head">
        <span className="pinned-turns-title"><Icon name="pin" size={17} />置顶问答</span>
        <PanelExpandButton label="置顶问答" />
        <PanelCloseButton label="收起置顶问答" onClick={onClose} />
      </header>
      <div className="pinned-turns-list">
        {message && <p className="pinned-turns-notice" role="status">{message}</p>}
        {loading && <p className="pinned-turns-empty" role="status">正在加载置顶问答…</p>}
        {!pins.length && !loading && !message && <p className="pinned-turns-empty">点消息旁的图钉，把这轮问答置顶。</p>}
        {pins.map(pin => {
          const open = pin.id === selectedKey;
          const blocked = jumpBlockReason(pin);
          const sourceOpen = samePinSource(currentSource, pin.source);
          const device = devices.find(candidate => candidate.machine_id === pin.source.machine_id);
          const preview = pin.reply || (blocked ? "未保存回复" : pin.done ? "打开原文查看回复" : "等待回复");
          return <article key={pin.id} className="pinned-turn-row">
            <button type="button" className="pinned-turn-question" aria-expanded={open}
              onClick={() => setSelected(open ? "" : pin.id)}>
              <span>{pin.prompt}</span><Icon name={open ? "chev" : "chevron-right"} size={16} />
            </button>
            <p className="pinned-turn-preview">
              {ENGINE_LABELS[pin.source.engine]} · {device?.label || pin.source.machine_id} · {pin.source.title || pin.source.session_id}
            </p>
            {open ? <>
              <div className="pinned-turn-answer" data-pinned-reply>
                {pin.reply ? <RemoteViewerContext.Provider value={sourceOpen ? viewer : null}>
                  <ViewerPagesContext.Provider value={sourceOpen ? pages : null}>
                    <MessageBlock text={pin.reply} done={pin.done} />
                  </ViewerPagesContext.Provider>
                </RemoteViewerContext.Provider> : <p>{preview}</p>}
                {(pin.promptTruncated || pin.answerTruncated) && <p className="pinned-turns-notice">
                  {blocked ? "这里只保存了部分内容。" : "完整内容可在原文查看。"}
                </p>}
              </div>
              <div className="pinned-turn-actions">
                <button type="button" disabled={jumping !== null || !!blocked}
                  aria-describedby={blocked ? `pin-source-${pin.id}` : undefined} onClick={() => onJump(pin)}>
                  <Icon name="history" size={15} />{jumping === pin.id ? "正在定位…" : "跳到原文"}
                </button>
                <button type="button" onClick={() => onRemove(pin.id)}>取消置顶</button>
              </div>
              {blocked && <p className="pinned-turns-notice" id={`pin-source-${pin.id}`}>{blocked}</p>}
            </> : <p className="pinned-turn-preview">{preview}</p>}
          </article>;
        })}
      </div>
    </PanelFrame>
  );
}
