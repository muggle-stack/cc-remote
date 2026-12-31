/** Opt-in standalone Web Host owner for supported DSH versions. Only the creator
 * receives an AgentHandle. Never try to dispose another plugin's Agent. */
import { randomUUID } from 'node:crypto';
import { createRequire } from 'node:module';
import { realpath, stat } from 'node:fs/promises';
import { isAbsolute } from 'node:path';
import { inject as shared, serve } from './desktop-shared.mjs';

export const name = 'cc-remote-web-handoff';
export const inject = [...shared, 'agentDefaultModel', 'jobs', 'workspaceRegistry'];
const SID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,123}$/u;

function busy(ctx, agent) {
  return agent.status !== 'idle' || agent.inbox.nextTurn.length || agent.inbox.nextStep.length ||
    ctx.jobs.list(agent.id).some(job => job.owner === agent.id && ['running', 'stopping'].includes(job.status));
}

export function apply(ctx, config) {
  const require = createRequire(process.argv[1]);
  const version = require('@deepseek-ai/dsh/package.json').version;
  if (!['0.3.0-rc.4', '0.4.0-rc.2'].includes(version)) throw new Error('Unsupported DSH Web Host');
  const { installModelSelection } = require('@deepseek-ai/dsh-agent');
  const owned = new Map();
  const pending = new Set();
  const defaults = ctx.agentDefaultModel;
  const agentOptions = {
    get provider() { return defaults.currentSelection().provider; },
    get model() { return defaults.currentSelection().model; },
    get reasoningEffort() { return defaults.currentSelection().reasoningEffort; },
  };

  async function acquire(sid, create) {
    let preset, cwd, workspace;
    if (create) {
      if (create.workspaceId !== undefined) {
        workspace = ctx.workspaceRegistry.get(create.workspaceId);
        if (!workspace || create.cwd !== undefined) return { status: 'invalid' };
      }
      const path = !workspace ? create.cwd : version === '0.4.0-rc.2'
        ? ctx.workspaceRegistry.environments.mainDirectory(workspace.defaultEnvironmentId)
        : workspace.path;
      if (typeof path !== 'string' || !isAbsolute(path) || !(await stat(path)).isDirectory()) return { status: 'invalid' };
      cwd = await realpath(path);
      preset = create.agentPreset;
    } else {
      if (ctx.workspaceRegistry.archivedSessionIds.includes(sid)) return { status: 'archived' };
      const view = await ctx.sessionQuery.observeSession(sid, { projectionMode: 'all' });
      try {
        if (view.header.id !== sid || !view.header.cwd || ['side', 'subagent'].includes(view.header.origin))
          return { status: 'protected' };
        preset = view.projections.values.agentPreset ?? view.header.agentPreset;
      } finally { view[Symbol.dispose](); }
    }
    const id = (await ctx.agentPresets.resolve(preset)).id;
    const setup = async scoped => {
      installModelSelection(scoped);
      await ctx.agentPresets.mount(scoped, id);
    };
    const handle = create
      ? await ctx.agents.create({ sessionId: sid, agentOptions, setup, meta: { cwd, agentPreset: id } })
      : await ctx.agents.resume({ resumeSessionId: sid, agentOptions, setup });
    owned.set(sid, handle);
    if (workspace) await workspace.attachSession(sid);
    return { status: 'owned', sid };
  }

  serve(ctx, config, async ({ op, sid, create }) => {
    if (op === 'owners') {
      for (const [id, handle] of owned) {
        if (!pending.has(id) && ctx.agents.get(id) !== handle.agent) owned.delete(id);
      }
      return { status: 'owners', ids: [...owned.keys()] };
    }
    if (op === 'create' && create && typeof create === 'object') sid = 'session-' + randomUUID();
    else if (!['resume', 'release'].includes(op) || typeof sid !== 'string' || !SID.test(sid))
      return { status: 'invalid' };
    if (pending.has(sid)) return { status: 'busy' };
    pending.add(sid);
    try {
      const current = ctx.agents.get(sid);
      const handle = owned.get(sid);
      if (current && current !== handle?.agent) return { status: 'foreign' };
      if (op !== 'release') {
        if (current) return { status: 'owned', sid };
        if (owned.size >= 256) return { status: 'limit' };
        return await acquire(sid, op === 'create' ? create : null);
      }
      if (!current) return { status: 'absent' };
      if (busy(ctx, current)) return { status: 'busy' };
      await current.whenIdle();
      // Do not yield between the final identity/queue check and teardown.
      if (ctx.agents.get(sid) !== current || busy(ctx, current)) return { status: 'busy' };
      await handle.dispose();
      owned.delete(sid);
      return { status: 'released' };
    } catch (error) {
      return { status: error?.name === 'SessionAlreadyOwnedError' ? 'held' : 'failed' };
    } finally { pending.delete(sid); }
  });
}
