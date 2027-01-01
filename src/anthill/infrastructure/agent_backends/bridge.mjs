// Cordis plugin. The Python owner selects the menu and authorizes each call.
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'

const resolve = createRequire(process.argv[1]).resolve
const { createUserMessage } = await import(pathToFileURL(resolve('@deepseek-ai/dsh-llm')))
export const name = 'anthill-domain'
export const inject = ['tools']
export function apply(ctx) {
  const optional = []
  const menu = JSON.parse(process.env.ANTHILL_MENU)
  let forced = menu.length === 1 && menu[0].name === 'handoff'

  async function callback(name, args, exec) {
    const response = await fetch(process.env.ANTHILL_CALLBACK, {
      method: 'POST', body: JSON.stringify({name, args, call_id: exec.callId}), signal: exec.signal,
      redirect: 'error',
    })
    if (!response.ok) throw new Error('Anthill tool unavailable')
    if (response.headers.get('Anthill-Handoff') === 'required') {
      forced = true
      for (const dispose of optional.splice(0)) dispose()
    }
    const text = response.headers.get('Anthill-Notice')
    if (text) exec.deferContext(createUserMessage({
      content: [{type: 'text', text}],
      source: {kind: 'anthill-domain', form: 'notice', summary: 'Investigation progress'},
    }))
    return response.text()
  }

  // Denied calls still need an auditable result and a bounded correction turn.
  ctx.on('tools/pre-execute', async (exec, next) => {
    if (!forced || exec.name === 'handoff') return next()
    return {kind: 'deny', reason: await callback(exec.name, exec.arguments, exec)}
  })
  for (const tool of menu) {
    const unregister = ctx.tools.register({
      ...tool,
      output: {
        schema: { type: 'string' },
        render: (_, value) => [{type: 'text', text: value}],
      },
      execute: (args, exec) => callback(tool.name, args, exec),
    })
    if (tool.name !== 'handoff') optional.push(unregister)
  }
}
