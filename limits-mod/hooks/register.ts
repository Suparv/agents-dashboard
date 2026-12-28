import type { Register } from 'claude-code'

// Written on every measurement, not only when a limit moves, so `at` says how fresh the figures are.
export const register: Register = on => {
  on('session.measure', async ($, e, next) => {
    const limits = e.rateLimits.filter(limit => limit.kind === 'five_hour' || limit.kind === 'seven_day')
    const home = (await $.env.get('USERPROFILE')) ?? (await $.env.get('HOME'))
    if (limits.length > 0 && home) {
      const at = new Date(await $.clock.now()).toISOString()
      await $.fs.write(`${home}/.claude/agents-dashboard-limits.json`, JSON.stringify({ at, limits }))
    }
    return next(e)
  })
}
