import assert from 'node:assert/strict';
import { test } from 'node:test';
import { probe } from './qoder_cn_probe.mjs';

const model = 'deepseek-test';
const name = 'mcp__anthill_probe__read_fixture';

function mock({ returnedModel = model, callTool = true, credits, repeat = false } = {}) {
  return {
    model, auth: {}, z: { literal: value => value },
    tool: (name, desc, schema, handler) => ({ handler }),
    createSdkMcpServer: server => server,
    async *query({ prompt, options }) {
      assert.match(prompt, /synthetic-01/);
      assert.deepEqual(options.tools, [name]);
      assert.deepEqual(options.allowedTools, [name]);
      assert.deepEqual(options.settingSources, []);
      assert.equal(options.persistSession, false);
      assert.equal(options.maxTurns, 1);
      const content = [];
      if (callTool) {
        const [fixture] = options.mcpServers.anthill_probe.tools;
        const input = { record: 'synthetic-01' };
        const result = await fixture.handler(input);
        assert.equal(result.content[0].text, 'record is present');
        content.push({ type: 'tool_use', name, id: 'test-id', input });
        if (repeat) await fixture.handler(input);
      }
      yield { type: 'assistant', message: {
        model: returnedModel, content, usage: { input_tokens: 10, output_tokens: 5, credits },
      } };
      yield { type: 'result', subtype: 'error_max_turns' };
    },
  };
}

test('checks an actual native tool block and preserves unknown credit usage', async () => {
  const result = await probe(mock());
  assert.equal(result.passed, true);
  assert.equal(result.nativeToolCalls, 1);
  assert.equal(result.totalCredits, null);
  assert.equal(result.modelReplies[0].credits, null);
});

test('rejects fallback models, absent native calls, and repeated fixture execution', async () => {
  for (const options of [
    { returnedModel: 'other-model' }, { callTool: false }, { repeat: true },
  ]) {
    assert.equal((await probe(mock(options))).passed, false);
  }
});

test('accepts only an explicitly selected DeepSeek model', async () => {
  await assert.rejects(probe({ ...mock(), model: 'auto' }), /exact built-in DeepSeek/);
});
