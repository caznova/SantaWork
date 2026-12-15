import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import { formatRoleBand, nextRole, POLL_MS, TIMEOUT_MS } from './roleBandState'

// The SantaClaude dashboard already folds hook events + active_pipeline.json into Project → Boss → children.
// Connection per scripts/mod_config.cjs precedence (env > ~/.santawork > checked-in > default :19898).
// ponytail: the module runtime may lack require/node builtins — then env/default only; auth headers
// are attempted via a second fetch argument and dropped when the host API rejects it.
const resolved = (() => {
  try {
    const { resolveModConnection } = require('../../scripts/mod_config.cjs')
    return resolveModConnection({ modName: 'claude-mod', modDir: require('node:path').resolve(__dirname, '..'), env: process.env })
  } catch {
    const port = process.env.SANTAWORK_PORT || process.env.SANTA_DASHBOARD_PORT
    const base = process.env.SANTAWORK_SERVER_URL || process.env.SANTAWORK_URL || process.env.SANTA_DASHBOARD_URL
      || (port ? `http://127.0.0.1:${port}` : '')
      || 'http://127.0.0.1:19898'
    return { serverUrl: base.replace(/\/+$/, ''), authToken: process.env.SANTAWORK_AUTH_TOKEN || '' }
  }
})()
const HIERARCHY = `${resolved.serverUrl}/api/hierarchy`
const HEADERS = resolved.authToken ? { Authorization: `Bearer ${resolved.authToken}`, 'X-SantaWork-Token': resolved.authToken } : undefined

const role = atom({ plugin: 'santaclaude', key: 'role' } as const, null)
let inFlight = false

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const sessionId = await $.session.id()

    const poll = async () => {
      if (inFlight) return
      inFlight = true
      try {
        let result: { ok: true; boss: any } | { ok: false }
        try {
          const res = await Promise.race([
            HEADERS ? $.http.fetch(HIERARCHY, { headers: HEADERS }).catch(() => $.http.fetch(HIERARCHY)) : $.http.fetch(HIERARCHY),
            $.clock.sleep(TIMEOUT_MS).then(() => null),
          ])
          if (res && res.ok) {
            const boss = (JSON.parse(res.text).projects || [])
              .flatMap((p: any) => p.bosses || [])
              .find((b: any) => b.session_id === sessionId)
            result = { ok: true, boss }
          } else {
            result = { ok: false }
          }
        } catch {
          result = { ok: false }
        }
        const now = Date.now()
        await update($, role, prev => {
          const next_ = nextRole(prev, result, now)
          return JSON.stringify(prev) === JSON.stringify(next_) ? prev : next_
        })
      } finally {
        inFlight = false
      }
    }

    await poll()
    $.clock.every(POLL_MS, poll)
    return next(e)
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const r = await read($, role)
    if (e.props.hasSurvey || r === null) {
      return next(e)
    }
    const { Box, Text } = $.ui.resolve(e)
    const { offline, staleSec, swarmItems, subagentCount, noSwarmRunning } = formatRoleBand(r, Date.now())

    return (
      <Box flexDirection="column">
        <Box>
          <Text bold color="yellow">👑 Boss</Text>
          <Text dimColor>{r.label ? ` · ${r.label}` : ''}</Text>
          {offline ? <Text dimColor> · dashboard offline</Text> : null}
          {noSwarmRunning ? <Text dimColor> · no swarm running</Text> : null}
          {subagentCount ? <Text dimColor>{` · ${subagentCount} subagent${subagentCount > 1 ? 's' : ''}`}</Text> : null}
          {staleSec !== null ? <Text dimColor>{` · stale ${staleSec}s`}</Text> : null}
        </Box>
        {swarmItems.length ? (
          <Box>
            <Text color="magenta">{`🐝 swarm${r.pipeline ? ` ${r.pipeline}` : ''} · ${swarmItems.length} running: `}</Text>
            <Text wrap="truncate-end">{swarmItems.join(' · ')}</Text>
          </Box>
        ) : null}
      </Box>
    )
  })
}
