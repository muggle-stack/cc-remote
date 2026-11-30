import { useState } from "react";
import type { PinnedTurn } from "../turn-pins";
import { Icon } from "../icons";
import { MessageBlock } from "./MessageBlock";
import { PanelCloseButton } from "./PanelActions";
import { PanelExpandButton, PanelFrame } from "./RightPanelPresentation";
import { PanelResizer } from "./PanelResizer";

export function PinnedTurnsPanel({ pins, onClose, onRemove, onJump, jumping, message }: {
  pins: PinnedTurn[];
  onClose: () => void;
  onRemove: (key: string) => void;
  onJump: (pin: PinnedTurn) => void;
  jumping: string | null;
  message: string;
}) {
  const [selected, setSelected] = useState<string | null>(null);
  const selectedKey = selected === "" || pins.some(pin => pin.key === selected) ? selected : pins[0]?.key;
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
        {!pins.length && <p className="pinned-turns-empty">点消息旁的图钉，把这轮问答置顶。</p>}
        {pins.map(pin => {
          const open = pin.key === selectedKey;
          const preview = pin.reply || (pin.done ? "打开原文查看回复" : "等待回复");
          return <article key={pin.key} className="pinned-turn-row">
            <button type="button" className="pinned-turn-question" aria-expanded={open}
              onClick={() => setSelected(open ? "" : pin.key)}>
              <span>{pin.prompt}</span><Icon name={open ? "chev" : "chevron-right"} size={16} />
            </button>
            {open ? <>
              <div className="pinned-turn-answer" data-pinned-reply>
                {pin.reply ? <MessageBlock text={pin.reply} done={pin.done} /> : <p>{preview}</p>}
                {(pin.promptTruncated || pin.answerTruncated) && <p className="pinned-turns-notice">完整内容可在原文查看。</p>}
              </div>
              <div className="pinned-turn-actions">
                <button type="button" disabled={jumping !== null} onClick={() => onJump(pin)}>
                  <Icon name="history" size={15} />{jumping === pin.key ? "正在定位…" : "跳到原文"}
                </button>
                <button type="button" onClick={() => onRemove(pin.key)}>取消置顶</button>
              </div>
            </> : <p className="pinned-turn-preview">{preview}</p>}
          </article>;
        })}
      </div>
    </PanelFrame>
  );
}
