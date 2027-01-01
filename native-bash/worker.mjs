import { spawn } from 'node:child_process'
import { Context } from '@deepseek-ai/cordis'
import { createHash } from 'node:crypto'
import { createInterface } from 'node:readline'
import { renderResult } from './render.ts'

const ctx = new Context()
const cwd = '/workspace/observations'
const sha = text => createHash('sha256').update(text).digest('hex')
const send = reply => process.stdout.write(JSON.stringify(reply) + '\n')
try {
  for (const mod of ['subprocess-local', 'bash-local']) {
    const plugin = (await import('@deepseek-ai/dsh-' + mod)).default
    await ctx.plugin(plugin, mod === 'bash-local' ? {cwd, maxOutputBytes:65536, maxTimeoutMs:120000} : {})
  }
  const shell = ctx.get('shell')
  async function run(command, timeoutMs) {
    const spec = shell.resolve({command, workdir:cwd, timeoutMs})
    return (await shell.execute(spec)).result()
  }
  async function observed(command, timeoutMs) {
    // A missing/overflowed watch never proves a read. Execution still belongs to DSH.
    const watch = spawn('python3', ['-I', '/opt/worker/access.py'], {
      stdio: ['pipe', 'pipe', 'ignore'], timeout: timeoutMs + 3000,
    })
    watch.on('error', () => watch.stdout.destroy())
    watch.stdin.on('error', () => {})
    const lines = createInterface({input: watch.stdout})[Symbol.asyncIterator]()
    try {
      const ready = (await lines.next()).value === 'ready'
      const result = await run(command, timeoutMs)
      watch.stdin.end('done\n')
      const paths = ready && (await lines.next()).value
      return [result, paths ? JSON.parse(paths) : null]
    } finally {
      watch.stdin.end()
    }
  }
  const probe = await run('printf ready', 3000)
  if (probe.stdout.text !== 'ready') throw new Error(JSON.stringify(probe))
  send({ready:true, executor:'dsh-bash-local'})
  for await (const line of createInterface({input:process.stdin})) {
    const {id, command, timeout_ms} = JSON.parse(line)
    const start = performance.now()
    try {
      const [r, accessed] = await observed(command, timeout_ms)
      send({id, accessed, output:renderResult(r), exit_code:r.exitCode, signal:r.signal,
        stdout:sha(r.stdout.text), stderr:sha(r.stderr.text), nonempty:!!r.stdout.text,
        truncated:r.stdout.truncated || r.stderr.truncated, timed_out:r.timedOut,
        aborted:r.aborted, duration_ms:performance.now()-start})
    } catch {
      send({id, error:'DSH execution failed'})
    }
  }
} finally {
  await ctx.fiber.dispose()
}
