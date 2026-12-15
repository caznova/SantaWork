import * as fs from 'fs';
import * as path from 'path';
import { santaworkHome } from '../supervisor/configBootstrap';
import { SantaServicesBridge } from '../services/bridgeClient';

export const MEMORY_ID = /^[A-Za-z0-9_.-]{1,128}$/;
const PROPOSAL_ID = /^kp_[0-9a-f]{16}$/;
const short = (s: unknown) => String(s).replace(/\s+/g, ' ').slice(0, 160);
const forgetCommand = (ids: string[]) => `node ${JSON.stringify(path.join(__dirname, '..', 'index.js'))} forget ${ids.join(' ')}`;

/** Advisory only: a failed scan must not turn a successful save into a failed command. */
export async function listConflicts(bridge: SantaServicesBridge, text: string, project: string | undefined, id: string): Promise<void> {
  try {
    const r = await bridge.recall(text, project, 6, 8000);
    if (r?.error || r?.detail || !Array.isArray(r?.results)) throw new Error(short(r?.detail || r?.error || 'missing results array'));
    const hits = r.results.filter((h: any) => h?.mem_id && h.mem_id !== id).slice(0, 5);
    if (!hits.length) { console.log('✓ no similar existing memories'); return; }
    console.log('⚠️ possible conflicts — run knowledge-supersede: replace or forget');
    for (const h of hits) console.log(`  ${h.mem_id} (${h.scope === 'shared' ? 'shared' : 'project'}, score ${Number(h.score || 0).toFixed(2)}) ${short(h.text)}`);
  } catch (e: any) {
    console.log(`⚠️ conflict check unavailable (${short(e.message)}): run the knowledge-supersede scan manually`);
  }
}

function notIndexed(id: string, ids: string[]): void {
  console.log(`⚠️ new memory ${id} is not indexed yet; old ids kept. Reconcile (POST /v1/admin/reconcile), confirm recall returns ${id}, then ${forgetCommand(ids)}`);
}

async function forgetOld(bridge: SantaServicesBridge, ids: string[], id: string): Promise<boolean> {
  let ok = true;
  for (const old of ids) {
    if (old === id) {
      console.error(`❌ old ids NOT forgotten (supersedes includes new memory ${id})`);
      process.exitCode = 1; return false;
    }
  }
  for (const old of ids) {
    const r = await bridge.forgetMemory(old);
    if (r.status === 200 || r.status === 202) console.log(`🗑️ superseded ${old} -> ${id}${r.status === 202 ? ' (vector index purge pending)' : ''}`);
    else {
      console.error(`❌ ${old} not superseded (HTTP ${r.status || 'n/a'}): ${short(r.body?.detail || r.body?.error || 'forget failed')}; after confirming recall returns ${id}, run ${forgetCommand([old])}`);
      ok = false; process.exitCode = 1;
    }
  }
  return ok;
}

type Pending = { proposal_id: string; new_mem_id: string; supersedes: string[]; created_at: string };
function recordPath(kp: string): string {
  if (!PROPOSAL_ID.test(kp)) throw new Error('invalid proposal id');
  return path.join(santaworkHome(), 'pending-supersedes', `${kp}.json`);
}
function readRecord(file: string): Pending {
  const r = JSON.parse(fs.readFileSync(file, 'utf8'));
  if (!PROPOSAL_ID.test(r?.proposal_id) || typeof r.new_mem_id !== 'string' || !MEMORY_ID.test(r.new_mem_id)
      || !Array.isArray(r.supersedes) || !r.supersedes.length || r.supersedes.some((id: unknown) => typeof id !== 'string' || !MEMORY_ID.test(id))) {
    throw new Error('invalid supersede record');
  }
  return r;
}

/** Per-proposal files avoid unrelated writers clobbering one JSON map. Lock only local state, never HTTP. */
function changeRecord(kp: string, change: (file: string) => void): void {
  const file = recordPath(kp), lock = `${file}.lock`;
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.mkdirSync(lock);
  try { change(file); } finally { fs.rmdirSync(lock); }
}

export async function supersedeAfterSave(bridge: SantaServicesBridge, res: any, ids: string[]): Promise<void> {
  if (!ids.length) return;
  if (!res?.mem_id || !['approved', 'pending'].includes(res.status) || res.error || res.detail) {
    console.log(`⚠️ old ids NOT forgotten (${short(res?.error || res?.detail || (['rejected', 'merged'].includes(res?.status) ? res.status : !res?.mem_id ? 'no mem_id' : res.status))})`); return;
  }
  if (res.status === 'approved') {
    if (res.published === true) await forgetOld(bridge, ids, res.mem_id);
    else notIndexed(res.mem_id, ids);
    return;
  }
  const kp = res.gate_shadow?.proposal_id;
  if (kp && PROPOSAL_ID.test(kp)) {
    try {
      changeRecord(kp, file => {
        let supersedes = ids;
        if (fs.existsSync(file)) {
          const old = readRecord(file);
          if (old.new_mem_id !== res.mem_id) throw new Error('new memory id mismatch');
          supersedes = [...new Set([...old.supersedes, ...ids])];
        }
        const record: Pending = { proposal_id: kp, new_mem_id: res.mem_id, supersedes, created_at: new Date().toISOString() };
        const tmp = `${file}.${process.pid}.tmp`;
        try { fs.writeFileSync(tmp, JSON.stringify(record), { mode: 0o600 }); fs.renameSync(tmp, file); }
        finally { fs.rmSync(tmp, { force: true }); }
      });
      console.log(`old ids kept until approved: review approve ${kp} will forget ${ids.join(' ')}`);
      return;
    } catch (e: any) {
      console.log(`⚠️ pending supersede record unavailable (${short(e.message)}); old ids kept`);
    }
  }
  console.log(`⚠️ old ids kept: approve ${kp || 'the proposal (find it with review)'}, confirm the new memory is approved and indexed with recall, then ${forgetCommand(ids)}`);
}

export async function supersedeAfterReview(bridge: SantaServicesBridge, kp: string, verdict: string, res: any): Promise<void> {
  let record: Pending;
  try {
    record = readRecord(recordPath(kp));
    if (record.proposal_id !== kp) throw new Error('proposal id mismatch');
  } catch (e: any) {
    if (e.code === 'ENOENT') return;
    console.log(`⚠️ pending supersede record unavailable (${short(e.message)}); old ids kept; run knowledge-supersede manually`); return;
  }
  if (res.status !== (verdict === 'approve' ? 'approved' : 'rejected')) return;
  if (verdict === 'reject') console.log(`old ids kept: rejected ${kp}`);
  else {
    if (res.mem_id && record.new_mem_id !== res.mem_id) {
      console.error('⚠️ old ids NOT forgotten (new memory id mismatch); pending supersede record kept'); process.exitCode = 1; return;
    }
    if (res.published !== true) { notIndexed(record.new_mem_id, record.supersedes); return; }
    if (!await forgetOld(bridge, record.supersedes, res.mem_id || record.new_mem_id)) return;
  }
  try {
    changeRecord(kp, file => {
      // A concurrent remember may have added ids while the HTTP requests were in flight.
      if (JSON.stringify(readRecord(file)) !== JSON.stringify(record)) throw new Error('record changed concurrently');
      fs.unlinkSync(file);
    });
  } catch (e: any) {
    console.log(`⚠️ pending supersede record retained (${short(e.message)}); verify with recall before manual cleanup`);
  }
}
