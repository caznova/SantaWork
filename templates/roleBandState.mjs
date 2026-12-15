export const STALE_MS = 30000;
export const POLL_MS = 3000;
export const TIMEOUT_MS = 2500;
const LIVE_STATUSES = ['active', 'running'];

export function isOffline(role/*: Role | null*/, now/*: number*/) {
  if (!role || !role.online) return true;
  if (role.failing && role.fetchedAt !== null && now - role.fetchedAt >= STALE_MS) return true;
  return false;
}

export function nextRole(prev/*: Role | null*/, result/*: { ok: true; boss: any } | { ok: false }*/, now/*: number*/)/*: Role*/ {
  if (result && result.ok) {
    const boss = result.boss;
    const kids = (boss?.children || [])
      .filter((c/*: any*/) => LIVE_STATUSES.includes(String(c?.status || '').toLowerCase()))
      .map((c/*: any*/) => ({
        name: c.label || c.title || c.role || c.id,
        kind: c.kind,
        status: String(c.status),
        model: c.model || null,
      }));
    return {
      online: true,
      label: boss?.label || null,
      pipeline: (boss?.children || []).find((c/*: any*/) => c?.pipeline)?.pipeline || null,
      kids,
      fetchedAt: now,
      failing: false,
    };
  }
  if (prev && prev.fetchedAt !== null) {
    return {
      ...prev,
      online: now - prev.fetchedAt < STALE_MS,
      failing: true,
    };
  }
  return {
    online: false,
    label: null,
    pipeline: null,
    kids: [],
    fetchedAt: null,
    failing: true,
  };
}

export function formatRoleBand(role/*: Role | null*/, now/*: number*/) {
  const offline = isOffline(role, now);
  const staleSec = role?.failing && !offline && role?.fetchedAt !== null
    ? Math.max(0, Math.floor((now - role.fetchedAt) / 1000))
    : null;
  const kids = Array.isArray(role?.kids) ? role.kids : [];
  const swarm = offline ? [] : kids.filter(k => k.kind !== 'subagent');
  const subagents = offline ? [] : kids.filter(k => k.kind === 'subagent');
  const formatKid = (k/*: Kid*/) => `${k.name}${k.model ? ` (${String(k.model).split('/').pop()})` : ''}`;

  return {
    offline,
    label: role?.label || null,
    pipeline: role?.pipeline || null,
    staleSec,
    subagentCount: subagents.length,
    swarmCount: swarm.length,
    noSwarmRunning: !offline && kids.length === 0,
    swarmItems: swarm.map(formatKid),
    subagentItems: subagents.map(formatKid),
    swarmLine: swarm.length
      ? `🐝 swarm${role?.pipeline ? ` ${role.pipeline}` : ''} · ${swarm.length} running: ${swarm.map(formatKid).join(' · ')}`
      : null,
  };
}
