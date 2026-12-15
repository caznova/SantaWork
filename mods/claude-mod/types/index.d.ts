export type Kid = { name: string; kind: 'swarm' | 'script' | 'subagent'; status: string; model: string | null }
export type Role = {
  online: boolean            // dashboard reachable
  label: string | null       // this boss's session label ("2:Worker swa…")
  pipeline: string | null    // swarm pipeline name, when one is attached to this boss
  kids: Kid[]                // live children only
  fetchedAt: number | null   // epoch ms of the last successful poll
  failing: boolean           // last poll failed
}

declare module 'claude-code' {
  interface PluginState {
    'santaclaude': { role: Role | null }
  }
}
