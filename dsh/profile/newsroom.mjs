import { connect } from 'node:net';
import { defineTool } from '@deepseek-ai/dsh-tools';

export const name = 'newspaper-editor';
export const inject = ['tools', 'web', 'agents', 'llm'];

function exchange(action, args, signal) {
  return new Promise((resolve, reject) => {
    const socket = connect({ host: '127.0.0.1', port: Number(process.env.NEWSPAPER_EDITOR_PORT), signal });
    let data = '';
    socket.setEncoding('utf8');
    socket.on('connect', () => socket.write(JSON.stringify({ token: process.env.NEWSPAPER_EDITOR_TOKEN, action, args }) + '\n'));
    socket.on('data', chunk => { data += chunk; });
    socket.on('error', reject);
    socket.on('end', () => {
      try { resolve(JSON.parse(data)); } catch (error) { reject(error); }
    });
  });
}

export function apply(ctx) {
  const string = { type: 'string', required: true };
  const object = { type: 'object', additionalProperties: true, required: true };
  const names = [];
  let currentAgent;
  const exhausted = new Set();
  async function reserve(tool, signal) {
    const slot = await exchange('reserve', { tool }, signal);
    if (slot.remaining === 0 && currentAgent && !exhausted.has(tool)) {
      exhausted.add(tool);
      currentAgent.ctx.tools.restrict({ deny: [tool] });
    }
    return slot.allowed;
  }
  function tool(name, description, parameters, run) {
    names.push(name);
    ctx.tools.register(defineTool({ name, description, parameters,
      timeoutMs: 360000, isConcurrencySafe: () => true,
      output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
      async execute(args, { signal }) { return JSON.stringify(await run(args, signal)); },
    }));
  }
  tool('search_news', '主动补搜新闻线索，返回最多四条结果。', { query: string }, async ({ query }, signal) => {
    if (!await reserve('search_news', signal)) return { error: '补搜额度已用完，请用已有候选选稿。' };
    const result = await ctx.web.search({ query, maxResults: 4 }, signal);
    await exchange('searched', {}, signal);
    return result.sources.slice(0, 4).map(s => ({ title: s.title, url: s.url, snippet: s.snippet?.slice(0, 240) }));
  });
  tool('read_original', '阅读原文并登记证据，返回独立摘要和逐字引文。需要核实具体词句时可给 passage 关键词。',
    { url: string, passage: { type: 'string' } }, async ({ url, passage }, signal) => {
    if (!await reserve('read_original', signal)) return { error: '补读额度已用完，请复用已登记原文。' };
    const result = await ctx.web.fetch({ url }, signal);
    if (result.statusCode < 200 || result.statusCode >= 300) return { error: 'HTTP ' + result.statusCode };
    const text = result.body.content.slice(0, 6500);
    return exchange('source', { url, final_url: result.url, text, passage }, signal);
  });
  for (const [name, description, parameters] of [
    ['translate_article', '启动独立翻译并保存双语稿。返回稿件编号或需修正的字段。', { issue: string, section: string, article: object }],
    ['finish_issue', '交付指定编号的双语稿，程序最终核验后返回回执或修改意见。',
      { issue: string, title: string, summary: string, sections: object }],
  ]) tool(name, description, parameters, (args, signal) => exchange(name, args, signal));

  ctx.on('agent/created', ({ agent }) => {
    currentAgent = agent;
    agent.ctx.tools.restrict({ allow: names });
  });
  ctx.on('llm/stream', async function* (options, next) {
    for await (const chunk of next()) {
      if (chunk.type === 'finish' && chunk.reason.kind !== 'aborted') {
        const failure = chunk.reason.kind === 'error' ? chunk.reason.failure.code : null;
        process.stdout.write(JSON.stringify({ type: 'newspaper.model', failure }) + '\n');
      }
      yield chunk;
    }
  }, { global: true });
}
