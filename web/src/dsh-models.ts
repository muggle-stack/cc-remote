// The wire ID includes the URL-encoded provider. Older Wrappers send no
// separate provider label, and both official routes use the same model names.
function providerOf(id: string): string {
  const provider = /^dsh:([^:]+):.+$/.exec(id)?.[1];
  if (!provider) return "";
  try { return decodeURIComponent(provider); }
  catch { return provider; }
}

function providerLabel(id: string): string {
  if (id === "deepseek-account") return "DeepSeek 账号";
  if (id === "deepseek-official") return "DeepSeek API";
  return id || "其他模型";
}

export function groupDshModels<T extends { id: string }>(models: readonly T[]) {
  const groups = new Map<string, T[]>([["deepseek-account", []], ["deepseek-official", []]]);
  const seen = new Set<string>();
  for (const model of models) {
    if (seen.has(model.id)) continue;
    seen.add(model.id);
    const key = providerOf(model.id);
    const group = groups.get(key);
    if (group) group.push(model);
    else groups.set(key, [model]);
  }
  return [...groups].filter(([, items]) => items.length > 0)
    .map(([id, items]) => ({ id, label: providerLabel(id), items }));
}
