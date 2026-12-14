// Standalone Qoder CN native-tool probe. No Anthill or user data is sent.
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const toolName = 'mcp__anthill_probe__read_fixture';
const fixture = 'synthetic-01';

export async function probe({ query, createSdkMcpServer, tool, z, auth, model }) {
  if (!/^deepseek[-_a-z0-9.]+$/i.test(model ?? '')) {
    throw new Error('Choose an exact built-in DeepSeek model ID from the Qoder CN catalog.');
  }
  const cwd = await mkdtemp(join(tmpdir(), 'anthill-qoder-probe-'));
  const abortController = new AbortController();
  const timeout = setTimeout(() => abortController.abort(), 30_000);
  let calls = 0;
  try {
    const read = tool('read_fixture', 'Return a fixed synthetic record; no external access.',
      { record: z.literal(fixture) }, async ({ record }) => {
        if (record !== fixture || calls++) {
          return { isError: true, content: [{ type: 'text', text: 'Unexpected probe input.' }] };
        }
        return { content: [{ type: 'text', text: 'record is present' }] };
      });
    const stream = query({
      prompt: 'Call the only available tool exactly once with record "synthetic-01".',
      options: {
        auth, model, cwd, abortController, maxTurns: 1, persistSession: false,
        settingSources: [], skills: [], plugins: [],
        tools: [toolName], allowedTools: [toolName], strictMcpConfig: true,
        mcpServers: { anthill_probe: createSdkMcpServer({ name: 'anthill_probe', tools: [read] }) },
        extraArgs: { 'max-model-request-retries': '0' },
      },
    });
    const modelReplies = [];
    let nativeToolCalls = 0;
    let result;
    for await (const event of stream) {
      if (event.type === 'assistant') {
        for (const block of event.message.content ?? []) {
          if (block.type !== 'tool_use') continue;
          if (block.name !== toolName || block.input?.record !== fixture || !block.id) {
            throw new Error('Unexpected tool call in SDK response.');
          }
          nativeToolCalls++;
        }
        modelReplies.push({
          model: event.message.model,
          finishReason: event.message.stop_reason ?? null,
          inputTokens: event.message.usage?.input_tokens ?? null,
          outputTokens: event.message.usage?.output_tokens ?? null,
          credits: event.message.usage?.credits ?? null,
        });
      }
      if (event.type === 'result') result = event;
    }
    const exactModel = modelReplies.length === 1 &&
      modelReplies[0].model?.toLowerCase() === model.toLowerCase();
    const backendEnded = result?.subtype === 'success' || result?.subtype === 'error_max_turns';
    return {
      passed: exactModel && nativeToolCalls === 1 && calls === 1 && backendEnded,
      requestedModel: model, nativeToolCalls, localFixtureCalls: calls, modelReplies,
      end: result?.subtype ?? null, totalCredits: result?.total_credits ?? null,
    };
  } finally {
    clearTimeout(timeout);
    abortController.abort();
    await rm(cwd, { recursive: true, force: true });
  }
}

async function main() {
  const args = process.argv.slice(2);
  if (args.length !== 2 || args[0] !== '--live') {
    console.log('Usage: node scripts/qoder_cn_probe.mjs --live <built-in-DeepSeek-model-ID>');
    console.log('Without --live this program sends no requests. Live mode may consume Qoder CN Credits.');
    return;
  }
  const model = args[1];
  if (!/^deepseek[-_a-z0-9.]+$/i.test(model)) throw new Error('Invalid model ID.');
  const sdk = await import('@qodercn-ai/qodercn-agent-sdk');
  const { z } = await import('zod');
  const auth = process.env.QODERCN_PERSONAL_ACCESS_TOKEN ? sdk.accessTokenFromEnv() : sdk.qodercliAuth();
  const result = await probe({ ...sdk, z, auth, model });
  console.log(JSON.stringify(result, null, 2));
  if (!result.passed) process.exitCode = 1;
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch(error => {
    // Never emit SDK errors verbatim: they may contain authentication details.
    console.error('Qoder probe failed. Check the CN SDK installation, login and built-in model ID.');
    process.exitCode = 1;
  });
}
