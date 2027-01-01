// Cordis plugin. The Python owner selects the menu and authorizes each call.
export const name = 'anthill-domain'
export const inject = ['tools']
export function apply(ctx) {
  for (const tool of JSON.parse(process.env.ANTHILL_MENU)) {
    ctx.tools.register({
      ...tool,
      output: {
        schema: { type: 'string' },
        render: (_, value) => [{type: 'text', text: value}],
      },
      async execute(args, {signal, callId}) {
        const response = await fetch(process.env.ANTHILL_CALLBACK, {
          method: 'POST', body: JSON.stringify({name: tool.name, args, call_id: callId}), signal,
          redirect: 'error',
        })
        if (!response.ok) throw new Error('Anthill tool unavailable')
        return response.text()
      },
    })
  }
}
