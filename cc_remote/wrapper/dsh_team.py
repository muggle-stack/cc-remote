"""Native DSH Team board and user-selected continuable child models."""
import json

from cc_remote.protocol import DshItem
from cc_remote.wrapper.dsh_client import DshError, MODERN_DSH_VERSIONS, native_session_id
from cc_remote.wrapper.dsh_stream import model_id, model_parts


def child_model(row, generation):
    if not row.get("available") or row.get("mode") != "continuable":
        return None
    selection = row.get("modelSelection") or {}
    chosen = selection.get("next") or selection.get("lastUsed") or {}
    data = {"generation": generation}
    if chosen.get("provider") and chosen.get("model"):
        data.update(model=model_id(chosen["provider"], chosen["model"]), effort=chosen.get("reasoningEffort"))
    return data


def board(catalog, generation):
    team = catalog.get("team")
    if not catalog.get("root") or not isinstance(team, dict) or type(team.get("enabled")) is not bool:
        return None
    tasks = []
    remaining = 120 * 1024
    for task in team["tasks"]:
        fields = {key: task[key] for key in ("id", "subject", "description", "status", "ready",
                  "ownerName", "blockedBy", "writeScopes", "writeScopeWarnings") if key in task}
        remaining -= len(json.dumps(fields)) + 2
        if remaining < 0:
            break
        tasks.append(fields)
    return DshItem(id="agent-team", state="team", title="Agent Team",
                   controllable=bool(catalog.get("parentAvailable")), data={
                       "enabled": team["enabled"], "tasks": tasks, "total": len(team["tasks"]),
                       "failed": bool(team.get("failure")), "generation": generation})


async def manage(runtime, sid, body):
    client = runtime.client
    if await client.host_version() not in MODERN_DSH_VERSIONS:
        raise DshError("unsupported", "当前 DSH 不支持此操作。")
    generation = client.generation
    if not generation or body.get("generation") != generation:
        raise DshError("disconnected", "连接已变化，请刷新后重试。")
    await runtime.ensure_unarchived(sid)
    catalog = await client.list_subagents(sid)
    if body["action"] == "team_enabled":
        item = board(catalog, generation)
        enabled = body.get("enabled")
        if not item or not item.controllable or type(enabled) is not bool or item.data["enabled"] == enabled:
            raise DshError("team_unavailable", "团队状态已变化，请打开主会话后刷新。")
        await client.rpc("agentTeams/setEnabled", {"agentId": native_session_id(sid), "enabled": enabled},
                         generation=generation)
        return "已开启 Agent Team。" if enabled else "已关闭 Agent Team，已有任务和子代理保留。"

    target = body.get("child")
    native = native_session_id(target)
    child = next((entry for entry in catalog["entries"] if entry["id"] == native), None)
    if not child or not child_model(child, generation) or target in runtime.sidechats.check():
        raise DshError("invalid_child", "只能为当前会话直属的可继续子代理切换模型。")
    await client.check_session(target)
    await runtime.ensure_unarchived(target)
    model, effort = body.get("model"), body.get("effort")
    if not isinstance(model, str) or (effort is not None and not isinstance(effort, str)):
        raise DshError("invalid_model", "模型设置无效。")
    await runtime.read_catalog()
    runtime.validate_model(model, effort)
    provider, name = model_parts(model)
    selection = {"provider": provider, "model": name}
    if effort:
        selection["reasoningEffort"] = effort
    result = await client.rpc("subagents/selectModelByUser",
                              {"request": {"childSessionId": native, **selection}}, generation=generation)
    actual = result.get("selected") if isinstance(result, dict) else None
    if not isinstance(actual, dict) or any(actual.get(k) != v for k, v in selection.items()):
        raise DshError("unconfirmed_model", "子代理模型尚未确认，请刷新核实。", outcome_unknown=True)
    return "子代理模型已更新，下次调用生效。"
