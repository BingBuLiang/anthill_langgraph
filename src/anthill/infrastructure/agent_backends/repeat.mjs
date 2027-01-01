// Keep the native detector and its session resets. Only its view of Bash
// arguments omits the diagnostic rationale. Never mutate SDK history.
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'

const resolve = createRequire(process.argv[1]).resolve
const reminder = await import(pathToFileURL(resolve('@deepseek-ai/dsh-repeat-tool-reminder')))
export const { name, Config } = reminder

export function apply(ctx, config) {
  reminder.apply({
    on(event, listener) {
      if (event !== 'tools/post-execute') return ctx.on(event, listener)
      return ctx.on(event, (exec, result, next) => {
        if (exec.name !== 'bash' || !Object.hasOwn(exec.arguments ?? {}, 'purpose')) {
          return listener(exec, result, next)
        }
        const { purpose, ...args } = exec.arguments
        return listener({ ...exec, arguments: args }, result, next)
      })
    },
  }, config)
}
