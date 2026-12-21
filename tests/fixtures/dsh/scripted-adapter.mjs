// Offline native-runtime fixture. Copied next to the isolated DSH installation.
// No provider HTTP request is implemented or possible in this adapter.
import { LlmAdapter } from '@deepseek-ai/dsh-llm';
import { defineTool } from '@deepseek-ai/dsh-tools';
export const name = 'cc-remote-scripted-model';
export const inject = ['llm', 'tools', 'approval', 'connection', 'agents', 'jobs'];
const telemetry = { modelCalls: 0 };
class ScriptedAdapter extends LlmAdapter {
  async listModels(provider) { return [await this.resolveModel(provider, 'deepseek-flash')]; }
  async resolveModel(provider, id) {
    return { provider, id, name: 'Offline compatibility fixture',
      context: { contextWindow: 64000 }, inputModalities: ['text', 'image'],
      reasoning: { efforts: [{ id: 'off', name: 'Off' }, { id: 'low', name: 'Low' }], defaultEffort: 'low' } };
  }
  async *stream(options) {
    telemetry.modelCalls++;
    options.signal?.throwIfAborted();
    const input = options.messages.filter(m => m.role === 'user').flatMap(m => m.content)
      .filter(b => b.type === 'text' && b.text.startsWith('compatibility:')).at(-1)?.text ?? '';
    const userIndex = options.messages.findLastIndex(m => m.role === 'user' && m.content.some(b => b.type === 'text' && b.text.startsWith('compatibility:')));
    const answered = options.messages.slice(userIndex + 1).some(m => m.role === 'tool');
    if (input.startsWith('compatibility:recommend-')) {
      const calls = options.messages.slice(userIndex + 1).flatMap(m => m.content)
        .filter(b => b.type === 'tool-call').map(b => b.name);
      const name = !calls.includes('skill') ? 'skill' : !calls.includes('propose_action') ? 'propose_action' : null;
      if (name) {
        const args = name === 'skill' ? { name: 'official-plugins' } : {
          action: 'enable_official_plugin', title: '持久终端', brief: '为开发服务保留终端。',
          details: { name: '@deepseek-ai/dsh-experimental-terminal-bundle' },
        };
        if (name === 'propose_action' && !options.tools.some(tool => tool.name === name)) {
          const text = '可以启用持久终端。\n\n```action-card\n' + JSON.stringify(args) + '\n```';
          yield { type: 'block-start', index: 0, blockType: 'text' };
          yield { type: 'text-delta', index: 0, text };
          yield { type: 'block-end', index: 0, block: { type: 'text', text } };
          yield { type: 'finish', reason: { kind: 'stop' } }; return;
        }
        yield { type: 'block-start', index: 0, blockType: 'tool-call' };
        yield { type: 'block-end', index: 0, block: { type: 'tool-call', id: `${input}-${name}`, name, arguments: JSON.stringify(args) } };
        yield { type: 'finish', reason: { kind: 'tool-calls' } }; return;
      }
    }
    if (input.startsWith('compatibility:diff-')) {
      const calls = options.messages.slice(userIndex + 1).flatMap(m => m.content)
        .filter(b => b.type === 'tool-call').map(b => b.name);
      const name = !calls.includes('read') ? 'read' : !calls.includes('write') ? 'write' : null;
      if (name) {
        const args = { file_path: 'diff-fixture.txt', ...(name === 'write' ? {
          content: input.endsWith('-first') ? 'first native edit\n' : 'second native edit\n',
        } : {}) };
        yield { type: 'block-start', index: 0, blockType: 'tool-call' };
        yield { type: 'block-end', index: 0, block: { type: 'tool-call', id: `${input}-${name}`,
          name, arguments: JSON.stringify(args) } };
        yield { type: 'finish', reason: { kind: 'tool-calls' } };
        return;
      }
    }
    if (!answered && input === 'compatibility:agent-terminal') {
      yield { type: 'block-start', index: 0, blockType: 'tool-call' };
      yield { type: 'block-end', index: 0, block: { type: 'tool-call', id: 'fixture-shell', name: 'terminal_open',
        arguments: JSON.stringify({ type: 'shell', name: 'Offline agent terminal' }) } };
      yield { type: 'finish', reason: { kind: 'tool-calls' } };
      return;
    }
    if (!answered && input === 'compatibility:patch') {
      yield { type: 'block-start', index: 0, blockType: 'tool-call' };
      yield { type: 'block-end', index: 0, block: { type: 'tool-call', id: 'fixture-patch', name: 'apply_patch',
        arguments: JSON.stringify({ input: '*** Begin Patch\n*** Add File: patch-fixture.txt\n+native patch output\n*** End Patch' }) } };
      yield { type: 'finish', reason: { kind: 'tool-calls' } }; return;
    }
    if (!answered && input === 'compatibility:subagent') {
      const name = options.tools.find(t => t.name === 'subagent_spawn')?.name ?? options.tools.find(t => t.name === 'subagent_fork')?.name;
      if (!name) throw new Error('Native delegation tool unavailable');
      yield {type:'block-start',index:0,blockType:'tool-call'};
      yield {type:'block-end',index:0,block:{type:'tool-call',id:'fixture-child',name,
        arguments:JSON.stringify({description:'Offline child probe',prompt:'compatibility:slow-child'})}};
      yield {type:'finish',reason:{kind:'tool-calls'}};
      return;
    }
    if (!answered && input === 'compatibility:plan') {
      yield { type: 'block-start', index: 0, blockType: 'tool-call' };
      yield { type: 'block-end', index: 0, block: { type: 'tool-call', id: 'fixture-plan-review',
        name: 'exit_plan_mode', arguments: JSON.stringify({ plan: '# Offline plan\n\n1. Validate the control channel.' }) } };
      yield { type: 'finish', reason: { kind: 'tool-calls' } };
      return;
    }
    if (!answered && ['compatibility:ask','compatibility:approval','compatibility:multi'].includes(input)) {
      const call = { type: 'tool-call', id: 'fixture-interaction',
        name: !input.endsWith(':approval') ? 'ask_user_question' : 'cc_remote_test_approval',
        arguments: JSON.stringify(!input.endsWith(':approval') ? { questions: Array.from({length: input.endsWith(':multi') ? 3 : 1}, (_, i) => ({ id: 'fixture-choice-'+i, question: '选择离线验证路径',
          options: [{ label: '继续', description: '验证答案回传' }, { label: '取消', description: '不继续' }] })) } : {}) };
      yield { type: 'block-start', index: 0, blockType: 'tool-call' };
      yield { type: 'block-end', index: 0, block: call };
      yield { type: 'finish', reason: { kind: 'tool-calls' } };
      return;
    }
    const text = input.includes('compatibility:') ? 'DSH compatibility response.' : 'Compatibility test';
    yield { type: 'block-start', index: 0, blockType: 'reasoning' };
    yield { type: 'reasoning-delta', index: 0, text: 'Offline fixture reasoning.' };
    yield { type: 'block-end', index: 0, block: { type: 'reasoning', text: 'Offline fixture reasoning.' } };
    yield { type: 'block-start', index: 1, blockType: 'text' };
    for (const word of text.split(' ')) {
      await new Promise(resolve => setTimeout(resolve, input.includes('compatibility:slow') ? 300 : 5));
      options.signal?.throwIfAborted();
      yield { type: 'text-delta', index: 1, text: word + ' ' };
    }
    yield { type: 'block-end', index: 1, block: { type: 'text', text } };
    yield { type: 'usage', usage: { inputTokens: 100, cacheReadTokens: 20, cacheWriteTokens: 10, outputTokens: 20 } };
    yield { type: 'finish', reason: { kind: 'stop' } };
  }
}
export function apply(ctx) {
  ctx.connection.fetch.register({path:'/api/cc-remote.test-job',methods:['POST'],requestBody:'buffered',fetch:async request => {
    const {sessionId} = await request.json();
    if (!ctx.agents.get(sessionId)) return Response.json({}, {status:404});
    let settle;
    const done = new Promise(resolve => {settle = resolve});
    const id = ctx.jobs.start({kind:'bash',label:'Offline native job',owner:sessionId,
      run:handle => {handle.append('native output\n'); return {done,cancel:() => settle({status:'killed',detail:'test stop'})}}});
    return Response.json({id});
  }});

  ctx.connection.fetch.register({ path: '/api/cc-remote.test-state', methods: ['GET'], requestBody: 'buffered',
    fetch: () => Response.json({ ...telemetry, agents: ctx.agents.list().map(agent => agent.id) }),
  });
  ctx.llm.registerAdapter(['deepseek-official'], new ScriptedAdapter());
  ctx.tools.register(defineTool({ name: 'cc_remote_test_approval', description: 'Offline approval contract fixture', parameters: {},
    output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
    async execute(_args, exec) {
      const outcome = await ctx.approval.request({ agent: exec.agent, toolName: 'cc_remote_test_approval',
        reason: 'Offline test; no file mutation or network request', signal: exec.signal });
      return outcome;
    },
  }));
}
