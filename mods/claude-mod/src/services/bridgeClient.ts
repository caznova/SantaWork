import { loadTemplate } from '../harness/harnessRuntime';
import * as http from 'http';
import * as https from 'https';
import * as crypto from 'crypto';
import * as fs from 'fs';
import * as path from 'path';
import { santaworkHome } from '../supervisor/configBootstrap';
import { StringDecoder } from 'string_decoder';
import { Companion, PulledSkill, stagePulled } from '../skills/skillFolder';
import { codeIndexQueryToken } from './codeIndex';
import { authHeaders, normalizeServerUrl, resolveAppConnection } from './appConfig';

function readTokenFile(p: string): string {
  try { return fs.readFileSync(p, 'utf8').trim(); } catch { return ''; }
}

export class SantaServicesBridge {
  private codeIndexBaseUrl: string;
  private skillResolverBaseUrl: string;
  private workerMemoryBaseUrl: string;
  private codeIndexToken: string;
  private workerMemoryToken: string;
  private santaWorkToken: string;
  private santaWorkOrigin: string;

  /**
   * Central Services default to the SantaWork App's built-in central routes
   * (`${serverUrl}/api/central/{code-index,skill-resolver,worker-memory}`, http: or https:).
   * Per-service `SANTA_*_URL` overrides and explicit standalone hosts are supported.
   */
  constructor(
    studioHost: string = (process.env.SANTAWORK_STUDIO_HOST || process.env.SANTA_STUDIO_HOST || '').trim(),
    codeIndexPort: number = 19631,
    skillResolverPort: number = Number(process.env.SANTA_SKILL_RESOLVER_PORT) || 19753,
    workerMemoryPort: number = Number(process.env.SANTA_WORKER_MEMORY_PORT) || 19642
  ) {
    const conn = resolveAppConnection();
    this.santaWorkToken = conn.authToken;
    this.santaWorkOrigin = new URL(conn.serverUrl).origin;
    const base = (envUrl: string | undefined, central: string, port: number) =>
      (envUrl && normalizeServerUrl(envUrl)) || (studioHost ? `http://${studioHost}:${port}` : `${conn.serverUrl}/api/central/${central}`);
    this.codeIndexBaseUrl = base(process.env.SANTA_CODE_INDEX_URL, 'code-index', codeIndexPort);
    this.skillResolverBaseUrl = base(process.env.SANTA_SKILL_RESOLVER_URL, 'skill-resolver', skillResolverPort);
    this.workerMemoryBaseUrl = base(process.env.SANTA_WORKER_MEMORY_URL, 'worker-memory', workerMemoryPort);
    
    // Code-index queries use the read-only token; never pass the ingest/admin key to a worker.
    this.codeIndexToken = codeIndexQueryToken();
    // A swarm worker gets its own run token from the runner and never falls back to the boss's key file
    this.workerMemoryToken = process.env.SANTA_WORKER_MEMORY_TOKEN
      || (process.env.SANTA_SWARM === '1' ? '' : readTokenFile(path.join(santaworkHome(), 'worker-memory.token')));
  }

  /**
   * Fast Code Index lookup (AST / Symbol / Definition) with Auth Token
   */
  public async queryCodeIndex(projectId: string, query: string): Promise<any> {
    return this.postJson(
      `${this.codeIndexBaseUrl}/api/v1/search`,
      { project_id: projectId, query },
      this.codeIndexToken
    );
  }

  /**
   * Dynamic Skill Resolver: Shortlist ranking
   */
  public async resolveSkills(query: string, limit: number = 2, timeoutMs: number = 5000): Promise<any> {
    return this.postJson(`${this.skillResolverBaseUrl}/rpc`, {
      action: 'resolve',
      payload: { query, limit }
    }, undefined, timeoutMs);
  }

  /**
   * Export a skill's whole folder from the Central Store: SKILL.md plus its companion files (base64).
   */
  public async exportSkill(skillId: string, ownerClientId?: string): Promise<PulledSkill | null> {
    const owners = ownerClientId ? [ownerClientId] : ['santaclaude'];
    for (const owner of owners) {
      try {
        const res = await this.postJson(`${this.skillResolverBaseUrl}/rpc`, {
          action: 'export',
          payload: { skill_id: skillId, owner_client_id: owner }
        }, undefined, 3000);
        if (res?.skill_md) return res;
      } catch { /* try next owner */ }
    }
    return null;
  }

  /** Stage the skill, and the skills it points into, where every session/worker on this host can use them. */
  public stageExport(skillId: string, exp: PulledSkill, stageRoot?: string): Promise<{ content: string; dir?: string }> {
    return stagePulled(skillId, exp, id => this.exportSkill(id), stageRoot);
  }

  /**
   * Two-phase: Resolve matching skill ID + Load full SKILL.md content
   */
  public async resolveAndLoadFullSkill(
    query: string,
    opts: { minScore?: number; decidedMinScore?: number; timeoutMs?: number } = {}
  ): Promise<{ id: string; content: string; score?: number; dir?: string } | null> {
    const minScore = opts.minScore ?? 0.52;   // below this the match is noise (e.g. chit-chat → "github" @0.44)
    const decidedMinScore = opts.decidedMinScore ?? 0.45; // floor for jev_choice to block noisy ~0.39 matches
    const timeoutMs = opts.timeoutMs ?? 1500; // never hold a chat turn longer than this
    try {
      const resolveRes = await this.resolveSkills(query, 1, timeoutMs);
      const top = resolveRes?.shortlist?.[0] || resolveRes?.skills?.[0];
      const topSkillId = top?.id || top?.name;
      if (!topSkillId) return null;
      // A jev_choice pick is a choice probability (split votes can sit ~0.48-0.51),
      // so it uses a slightly lower floor (`decidedMinScore`) than raw embedding similarity (`minScore`),
      // while still rejecting low-confidence noise (e.g. 0.39).
      const decided = top.selector === 'jev_choice';
      const cutoff = decided ? decidedMinScore : minScore;
      if (typeof top.score === 'number' && top.score < cutoff) return null;

      const exp = await this.exportSkill(topSkillId);
      if (!exp) return null;
      let staged: { content: string; dir?: string };
      try {
        staged = await this.stageExport(topSkillId, exp);
      } catch (e: any) {
        // Still inject SKILL.md, and say plainly its helper files are missing rather than let it run absent paths
        staged = { content: loadTemplate('prompts').skillStageFailure.replace('{skill}', () => topSkillId)
          .replace('{reason}', () => String(e?.message || e)) + exp.skill_md };
      }
      return { id: topSkillId, content: staged.content, score: top.score, ...(staged.dir ? { dir: staged.dir } : {}) };
    } catch {
      return null;
    }
  }

  /**
   * Learn / Upload a new skill into Central Skill Resolver
   */
  public async learnSkill(skillId: string, skillName: string, skillMd: string, companions: Companion[] = [],
                          sourceDir?: string): Promise<any> {
    try {
      return await this.postJson(`${this.skillResolverBaseUrl}/rpc`, {
        action: 'learn_skill',
        payload: {
          skill_id: skillId,
          skill_name: skillName,
          skill_md: skillMd,
          ...(companions.length ? { companion_files: companions.map(c => ({
            rel_path: c.rel_path, content_base64: c.content.toString('base64') })) } : {}),
          ...(sourceDir ? { source_dir: sourceDir } : {})
        }
      }, undefined, 60000);
    } catch (e: any) {
      return { error: e?.message || 'Failed to upload skill' };
    }
  }

  /** Remove a skill from the SantaClaude store. */
  public async forgetSkill(skillId: string): Promise<any> {
    return this.postJson(`${this.skillResolverBaseUrl}/rpc`, { action: 'forget_skill', payload: { skill_id: skillId } });
  }

  /** Skill ids currently in the SantaClaude store, or null when the resolver is unreachable. */
  public async listStoreSkills(): Promise<string[] | null> {
    const res = await this.postJson(`${this.skillResolverBaseUrl}/rpc`, { action: 'inventory_get', payload: {} });
    return Array.isArray(res?.skills) ? res.skills.map((s: any) => s.id) : null;
  }

  /**
   * Worker Memory retrieve with Auth Token
   */
  public async searchMemory(scope: string, query: string): Promise<any> {
    return this.postJson(
      `${this.workerMemoryBaseUrl}/api/v1/memory/search`,
      { scope, query },
      this.workerMemoryToken
    );
  }

  /** Store a memory; placement/approval follow the SantaClaude policy on the server. */
  public async remember(body: { text: string; kind?: string; project?: string; origin: 'chat' | 'swarm';
                                role?: string; important?: boolean; session_id?: string }): Promise<any> {
    return this.postJson(`${this.workerMemoryBaseUrl}/v1/santa/remember`, body, this.workerMemoryToken, 30000);
  }

  /**
   * Ask the Knowledge Gate about one SKILL.md before it is pushed. A stable ref per (skill, content) makes a
   * resync a replay (same answer, nothing new recorded). Null when the gate cannot be reached.
   */
  public async screenSkill(skillId: string, skillMd: string, sha: string, sourcePath?: string)
      : Promise<{ action: string | null; explanation: string | null } | null> {
    const env = {
      envelope_version: 1,
      work_unit: { kind: 'sync', ref: `sync:${skillId}:${sha.slice(0, 16)}`.slice(0, 200) },
      provenance: { actor_kind_claimed: 'sync', collector: 'skill-sync' },
      proposals: [{ proposal_key: 'k1', op: 'new', target: 'skill', kind: 'skill',
                    payload: { skill_id: skillId, skill_md: skillMd, ...(sourcePath ? { source_path: sourcePath.slice(0, 1024) } : {}) } }],
    };
    const r = await this.request('POST', `${this.workerMemoryBaseUrl}/v1/knowledge/proposals`, env, this.workerMemoryToken, 8000);
    const p = r.status === 202 ? r.body?.proposals?.[0] : null;
    return p ? { action: p.decision?.action ?? null, explanation: p.decision?.explanation ?? null } : null;
  }

  /** File one completed swarm task's held skill for boss review; no resolver write happens here. */
  public async proposeTaskSkill(pipelineId: string, taskId: string, id: string, md: string, sourcePath: string,
                                digest: string, change: 'new' | 'update', companions: Companion[]): Promise<{ status: number; body: any }> {
    return this.request('POST', `${this.workerMemoryBaseUrl}/v1/knowledge/proposals`, {
      envelope_version: 1,
      work_unit: { kind: 'swarm_task', ref: `swarm:${pipelineId}/${taskId}/${id}:${digest.slice(0, 16)}`,
                   exit_code: 0, status: 'completed' },
      provenance: { actor_kind_claimed: 'swarm', collector: 'task-skills' },
      proposals: [{ proposal_key: 'k1', op: 'new', target: 'skill', kind: 'skill', payload: {
        skill_id: id, skill_md: md, source_path: sourcePath, folder_digest: digest, change,
        companions: companions.map(c => ({ rel_path: c.rel_path,
          sha256: crypto.createHash('sha256').update(c.content).digest('hex'), bytes: c.content.length }))
      } }],
    }, this.workerMemoryToken, 8000);
  }

  /** The boss's review queue (admin key = boss in this single-user deployment). */
  public async knowledgeQueue(limit = 50): Promise<{ status: number; body: any }> {
    return this.request('GET', `${this.workerMemoryBaseUrl}/v1/knowledge/queue?limit=${limit}`, undefined,
                        this.workerMemoryToken, 10000);
  }

  public async knowledgeReview(proposalId: string, verdict: 'approve' | 'reject', note?: string): Promise<{ status: number; body: any }> {
    return this.request('POST', `${this.workerMemoryBaseUrl}/v1/knowledge/review`,
                        { proposal_id: proposalId, verdict, note }, this.workerMemoryToken, 30000);
  }

  /** A read-only run token bound to one worker run and its project. Null when it cannot be minted. */
  public async mintRunToken(project: string, runId: string, ttlSeconds: number): Promise<string | null> {
    const res = await this.request('POST', `${this.workerMemoryBaseUrl}/v1/run-tokens`,
      { project, role: 'swarm:worker', run_id: runId.slice(0, 128), permissions: ['read'],
        ttl_seconds: Math.max(60, Math.min(ttlSeconds, 86400)) }, this.workerMemoryToken, 5000);
    return res.status === 200 && typeof res.body?.token === 'string' ? res.body.token : null;
  }

  /** Knowledge Gate attestation from a hook (shadow; see memory/attest.ts). Never throws. */
  public async attest(body: any, timeoutMs = 800): Promise<{ status: number; body: any }> {
    return this.request('POST', `${this.workerMemoryBaseUrl}/v1/knowledge/attestations`, body,
                        this.workerMemoryToken, timeoutMs);
  }

  /** Approved memories from shared + project (or default), best first. */
  public async recall(query: string, project?: string, limit = 5, timeoutMs = 3000,
                      token: string = this.workerMemoryToken): Promise<any> {
    const res = await this.request('POST', `${this.workerMemoryBaseUrl}/v1/santa/recall`, { query, project, limit },
                                   token, timeoutMs);
    return res.status === 200 ? res.body : { error: res.body?.error || `HTTP ${res.status || 'n/a'}`, detail: res.body?.detail };
  }

  /**
   * Admin hard-delete of one memory (DELETE /v1/admin/memories/{id}). The gateway enforces require_admin, so a
   * worker/run token gets 403. 200 = fully purged, 202 = row gone but vector-index purge pending.
   */
  public async forgetMemory(memId: string): Promise<{ status: number; body: any }> {
    return this.request('DELETE', `${this.workerMemoryBaseUrl}/v1/admin/memories/${encodeURIComponent(memId)}`,
                        undefined, this.workerMemoryToken, 30000);
  }

  private async postJson(targetUrl: string, payload: any, authToken?: string, timeoutMs: number = 5000): Promise<any> {
    return (await this.request('POST', targetUrl, payload, authToken, timeoutMs)).body;
  }

  /** status 0 = transport error/timeout (body = {error}). Never rejects. */
  private request(method: string, targetUrl: string, payload: any, authToken?: string,
                  timeoutMs: number = 5000): Promise<{ status: number; body: any }> {
    return new Promise((resolve) => {
      const parsed = new URL(targetUrl);
      const data = payload === undefined ? '' : JSON.stringify(payload);

      const headers: Record<string, string> = {
        'Content-Type': 'application/json',
        'Content-Length': String(Buffer.byteLength(data)),
        ...(parsed.origin === this.santaWorkOrigin ? authHeaders(this.santaWorkToken) : {}),
      };

      if (authToken) {
        headers['Authorization'] = `Bearer ${authToken}`;
      }

      // One hard deadline for the whole call (DNS + connect + response). The `timeout` option below is
      // an inactivity timeout: a peer that trickles a body it never finishes keeps resetting it, so it
      // is not a budget. Settle exactly once and clear both timers on every path, so a finished request
      // leaves no handle for the process to wait on.
      let settled = false;
      let deadlineTimer: ReturnType<typeof setTimeout> | undefined;
      let connectTimer: ReturnType<typeof setTimeout> | undefined;
      const settle = (result: { status: number; body: any }) => {
        if (settled) return;
        settled = true;
        if (deadlineTimer) clearTimeout(deadlineTimer);
        if (connectTimer) clearTimeout(connectTimer);
        deadlineTimer = connectTimer = undefined;
        resolve(result);
      };

      const client = parsed.protocol === 'https:' ? https : http;
      const req = client.request({
        hostname: parsed.hostname,
        port: parsed.port || (parsed.protocol === 'https:' ? 443 : 80),
        path: parsed.pathname + (parsed.search || ''),
        method,
        headers,
        timeout: timeoutMs
      }, (res) => {
        // Decode as one UTF-8 stream across chunk boundaries: concatenating the chunks' own
        // decodings splits multi-byte characters (Thai is 3 bytes) and corrupts them into U+FFFD.
        const decoder = new StringDecoder('utf8');
        let body = '';
        res.on('data', chunk => { body += decoder.write(chunk); });
        res.on('end', () => {
          let parsedBody: any = body;
          try { parsedBody = JSON.parse(body); } catch {}
          settle({ status: res.statusCode || 0, body: parsedBody });
        });
        // destroying mid-body surfaces here; without a listener it would take the process down
        res.on('error', err => settle({ status: 0, body: { error: err.message } }));
      });

      deadlineTimer = setTimeout(() => {
        req.destroy(new Error('deadline'));
        settle({ status: 0, body: { error: 'deadline' } });
      }, timeoutMs);

      // A route that never answers is the common dead-service case; give the connect its own short
      // budget (counted from the socket, so a slow DNS is left to the deadline) instead of letting it
      // eat the caller's whole timeout.
      req.on('socket', (socket) => {
        const connected = () => {
          if (connectTimer) { clearTimeout(connectTimer); connectTimer = undefined; }
        };
        if (!socket.connecting) { connected(); return; }
        connectTimer = setTimeout(() => {
          req.destroy(new Error('connect timeout'));
          settle({ status: 0, body: { error: 'connect timeout' } });
        }, Math.min(timeoutMs, 3000));
        socket.once('connect', connected);
      });

      req.on('error', err => settle({ status: 0, body: { error: err.message } }));
      req.on('timeout', () => {
        req.destroy();
        settle({ status: 0, body: { error: 'timeout' } });
      });

      if (data) req.write(data);
      req.end();
    });
  }
}
