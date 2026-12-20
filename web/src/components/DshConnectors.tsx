import { useState } from "react";
import type { DshItem } from "../protocol";
import type { DshApiClient } from "../dsh-api";
import { retryWatch, useDshWatch } from "../use-dsh-watch";
import { DshConfirm } from "./DshConfirm";
import { Icon } from "../icons";

const labels: Record<string, string> = {
  connected: "已连接", connecting: "连接中", reconnecting: "重连中", failed: "连接失败",
  "waiting-credentials": "等待凭据", "waiting-authorization": "等待授权",
  disabled: "已停用", closed: "已关闭", on: "已启用", off: "已停用",
};
type Props = { api: DshApiClient; sid: string };
type Confirmation = { title: string; text: string; body: Record<string, unknown> };
const connector = "@deepseek-ai/dsh-client-ui-connectors";

export default function DshConnectors(props: Props) {
  const [revision, setRevision] = useState(0);
  const [notice, setNotice] = useState("");
  return <Servers key={revision} {...props} notice={notice} setNotice={setNotice} refresh={() => setRevision(n => n + 1)} />;
}

function Servers({ api, sid, notice, setNotice, refresh }: Props & {
  notice: string; setNotice: (s: string) => void; refresh: () => void;
}) {
  const [live, setLive] = useState<DshItem[]>();
  const [custom, setCustom] = useState<DshItem[]>();
  const [managed, setManaged] = useState(true);
  const [failed, setFailed] = useState("");
  const [view, setView] = useState<"list" | "add" | "import">("list");
  const [found, setFound] = useState<DshItem[]>([]);
  const [picks, setPicks] = useState<string[]>([]);
  const [confirm, setConfirm] = useState<Confirmation>();
  const [busy, setBusy] = useState(false);
  const [local, setLocal] = useState(false);
  useDshWatch(api, sid, { watch: "mcp" }, rows => { setLive(rows); setFailed(""); },
    error => { setLive(undefined); setFailed(error || "暂时无法读取 MCP 状态"); });
  useDshWatch(api, sid, { watch: "connectors" }, rows => { setCustom(rows); setManaged(true); },
    error => { setCustom(undefined); setManaged(retryWatch(error)); });
  const revision = custom?.[0]?.data?.revision;
  const names = new Set([...(custom?.slice(1) ?? []).map(row => row.title), ...(live ?? []).map(row => row.title)]);
  const mutate = async (body: Record<string, unknown>) => {
    setBusy(true); setNotice("");
    try {
      const result = await api.control(sid, "manage", JSON.stringify(body));
      setNotice(result.text);
      if (result.status === "success") {
        setView("list");
        if (body.action === "bundle_enable") refresh();
      }
    } catch (e) { setNotice((e as Error).message); }
    finally { setConfirm(undefined); setBusy(false); }
  };
  const scan = async () => {
    setBusy(true); setNotice(""); setPicks([]);
    try {
      const result = await api.read(sid, "settings", { query: '{"panel":"mcp-import"}' });
      if (result.error) setNotice(result.error);
      else { setFound(result.items); setView("import"); }
    } catch (e) { setNotice((e as Error).message); }
    finally { setBusy(false); }
  };
  return <div className="dsh-management">
    <div className="dsh-management-toolbar">
      {view !== "list" ? <button disabled={busy} onClick={() => setView("list")}>返回列表</button> : <>
        <button disabled={busy} onClick={refresh} aria-label="刷新服务器"><Icon name="refresh" size={16} /></button>
        <button disabled={busy || !revision} onClick={() => void scan()}>导入</button>
        <button className="dsh-primary" disabled={busy || !revision} onClick={() => setView("add")}>添加服务器</button>
      </>}
    </div>
    <div className="dsh-management-content">
      {notice && <p role="status" className="dsh-management-notice">{notice}</p>}
      {failed && <p role="alert" className="dsh-feature-error">{failed}</p>}
      {!managed && !failed && live && <div className="dsh-management-card">
        <p>自定义服务器管理需要 DSH 的连接器插件。如果已经启用，请刷新或查看原生插件状态。</p>
        <button disabled={busy} onClick={() => setConfirm({ title: "启用连接器插件", text: "此操作会影响当前 DSH 的所有会话。",
          body: { action: "bundle_enable", name: connector } })}>启用连接器插件</button>
      </div>}
      {view === "list" && <>
        {live && !names.size && <p className="dsh-management-caption">暂无 MCP 服务器</p>}
        {Array.from(names).map(name => {
          const item = custom?.slice(1).find(row => row.title === name);
          const server = live?.find(row => row.title === name);
          const enabled = item?.state !== "off";
          const state = enabled ? server?.state ?? item?.state : "off";
          return <article key={name} className="dsh-management-card">
            <div className="dsh-management-title"><strong>{name}</strong><small>{labels[state ?? ""] ?? "状态未知"}</small></div>
            <div className="dsh-management-actions">
              {server?.controllable && enabled && <>
                <button disabled={busy} onClick={() => void mutate({ action: "mcp_probe", name })}>检测连接</button>
                <button disabled={busy} onClick={() => setConfirm({ title: "重启 MCP 服务器",
                  text: "正在使用 " + name + " 的工具可能中断。", body: { action: "mcp_restart", name } })}>重启</button>
              </>}
              {item?.controllable && <button disabled={busy} onClick={() => setConfirm({
                title: enabled ? "停用服务器" : "启用服务器", text: name + " 的设置会影响此 DSH 下的所有会话。",
                body: { action: "mcp_toggle", id: item.id, enabled: !enabled, revision } })}>{enabled ? "停用" : "启用"}</button>}
            </div>
          </article>;
        })}
      </>}
      {view === "add" && <form className="dsh-schedule-form" onSubmit={e => {
        e.preventDefault();
        const data = new FormData(e.currentTarget);
        const name = String(data.get("name")).trim();
        const command = String(data.get("command") ?? "").trim();
        const args = String(data.get("args") ?? "").split(/\r\n?|\n/).filter(Boolean);
        const url = String(data.get("url") ?? "").trim();
        setConfirm({ title: "添加并启用 " + name, text: local ? "DSH 将在设备上运行 " + [command, ...args].join(" ") : "DSH 将连接 " + url,
          body: { action: "mcp_add", name, revision, transport: local ? "stdio" : "streamable-http", command, args, url } });
      }}>
        <label>名称<input name="name" maxLength={64} pattern="[A-Za-z0-9_\-]+" required /></label>
        <label>连接方式<select value={local ? "local" : "remote"} onChange={e => setLocal(e.target.value === "local")}>
          <option value="remote">Streamable HTTP</option><option value="local">本机命令 · stdio</option></select></label>
        {local ? <><label>启动命令<input name="command" required placeholder="可执行文件名或完整路径" /></label>
          <label>参数，每行一个<textarea name="args" rows={4} maxLength={8000} /></label></> :
          <label>服务器地址<input type="url" name="url" required placeholder="https://example.org/mcp" /></label>}
        <p className="dsh-management-caption">只连接可信服务器。密钥、环境变量和授权请在 DSH 本机配置。</p>
        <button className="dsh-primary" disabled={busy || !revision}>添加并启用</button>
      </form>}
      {view === "import" && <>
        <p className="dsh-management-caption">{found.length ? "从本机 Codex 和 Claude Code 中选择要导入的服务器。" : "未发现可导入的配置。"}</p>
        {found.map(row => <label className="dsh-setting-row" key={row.id}><input type="checkbox" disabled={!row.controllable || busy}
          checked={picks.includes(row.id)} onChange={e => setPicks(e.target.checked ? [...picks, row.id] : picks.filter(id => id !== row.id))} />
          <span>{row.title}<small>{row.state}{!row.controllable ? " · 无法导入" : row.data?.disabled ? " · 已停用" : ""}</small></span></label>)}
        <button disabled={!picks.length || busy || picks.length > 64} onClick={() => setConfirm({
          title: "导入 " + picks.length + " 个服务器", text: "DSH 将在设备上读取所选配置，已启用的本地命令可能立即运行。仅导入可信配置。",
          body: { action: "mcp_import", generation: found[0].data?.generation,
            picks: found.filter(row => picks.includes(row.id)).map(row => ({ id: row.id, digest: row.data?.digest })) } })}>导入所选</button>
      </>}
      {confirm && <DshConfirm title={confirm.title} busy={busy} onClose={() => setConfirm(undefined)}>
        <p>{confirm.text}</p><footer><button disabled={busy} onClick={() => setConfirm(undefined)}>取消</button>
        <button disabled={busy} onClick={() => void mutate(confirm.body)}>确认</button></footer>
      </DshConfirm>}
    </div>
  </div>;
}
