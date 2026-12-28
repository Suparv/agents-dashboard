import { expect, mock, test } from 'claude-code/testing'

const CONTEXT = { window: 200000 } as never

test('saves the 5-hour and weekly limits', async ($, on) => {
  const written: { path: string; text: unknown }[] = []
  mock.clock(on)
  mock.env(on, { USERPROFILE: 'C:/home' })
  on('fs.write', (_, e) => {
    written.push(e as never)
    return { value: undefined } as never
  })
  on('session.measure', (_, e) => ({ changed: e.changed }))
  const fiveHour = { kind: 'five_hour', percentUsed: 11, resetsAt: '2030-01-01T10:00:00.000Z' }
  const weekly = { kind: 'seven_day', percentUsed: 39.5 }
  await $.session.measure({ context: CONTEXT, changed: ['rateLimits'], rateLimits: [fiveHour, weekly, { kind: 'spend_limit', percentUsed: 5 }] })
  expect(written.length).toBe(1)
  expect(written[0]?.path.replaceAll('\\', '/')).toBe('C:/home/.claude/agents-dashboard-limits.json')
  expect(JSON.parse(String(written[0]?.text)).limits).toEqual([fiveHour, weekly])
})

test('writes nothing before the first reading', async ($, on) => {
  let writes = 0
  mock.clock(on)
  mock.env(on, { USERPROFILE: 'C:/home' })
  on('fs.write', () => {
    writes++
    return { value: undefined } as never
  })
  on('session.measure', (_, e) => ({ changed: e.changed }))
  await $.session.measure({ context: CONTEXT, changed: ['context'], rateLimits: [] })
  expect(writes).toBe(0)
})
