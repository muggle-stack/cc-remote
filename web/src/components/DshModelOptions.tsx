import { useState } from "react";
import type { Model } from "../data";
import { groupDshModels } from "../dsh-models";
import { Icon } from "../icons";

export function DshModelOptions({ models, current, onPick }: {
  models: Model[];
  current?: string | null;
  onPick?: (id: string) => void;
}) {
  const [query, setQuery] = useState("");
  const groups = groupDshModels(models);
  const searchable = groups.reduce((n, group) => n + group.items.length, 0) > 4;
  const needle = searchable && query.trim().toLowerCase();
  const matches = needle ? groups.map(group => ({
    ...group, items: group.items.filter(model =>
      [group.label, model.name, model.id, model.ds].some(text => text.toLowerCase().includes(needle))),
  })).filter(group => group.items.length) : groups;
  return <>
    {searchable && <label className="sheet-search">
      <Icon name="search" size={17} />
      <input type="search" placeholder="搜索模型" aria-label="搜索模型" value={query}
        onChange={event => setQuery(event.target.value)} />
    </label>}
    {matches.map(group => <div key={group.id} className="dsh-model-group" role="group" aria-label={group.label}>
      <div className="cmd-group">{group.label}</div>
      {group.items.map(model => <button type="button" key={model.id}
        className={"cmd" + (model.id === current ? " sel" : "")}
        aria-pressed={model.id === current} title={model.ds || model.name}
        onClick={() => onPick?.(model.id)}>
        <span className="cmd-tx"><span className="cmd-nm">{model.name}</span></span>
        {model.id === current && <span className="cmd-check"><Icon name="check" size={19} /></span>}
      </button>)}
    </div>)}
    {!matches.length && <div className="cmd-empty" role="status">没有匹配的模型</div>}
  </>;
}
