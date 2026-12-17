import * as fs from 'fs';
import * as path from 'path';
import { spawn } from 'child_process';
import { workerBaseEnv } from '../memory/memoryContext';

/**
 * Pinned job category by Jev (mode_routes.pinned.jev = true), through a LOCAL python helper
 * (mods/claude-mod/scripts/jev_job_pick.py) that reuses the skill resolver's jev_choice.py Choice
 * transport — no service involved. It reads
 *   {state_text, options: {job: description}, timeout_s}
 * on stdin and prints {job|null, probability|null, ms, route, ninerouter_error?} or {error: <reason>, ninerouter_error?}.
 *
 * Route: the `jev` block of the SantaWork config (passed down as SANTAWORK_CONFIG), OpenCode Free
 * (provider opencode, model jev-1.13-free) by default; any primary failure falls back to direct TypeSafe.
 *
 * Egress is decided by the caller (dagRunner.jevStateText): the task title, the first 500 characters of the
 * task prompt, an optional "suggested job" hint and the job names/descriptions. Nothing else.
 *
 * Never stalls a task: a hard timeout kills the helper and any failure comes back as {error}, so the runner
 * falls back to task job > spec job > default_job. Keys are looked up by the helper itself and are never
 * passed on the command line, logged or returned here.
 *
 * Injection point for tests: SANTA_JEV_HELPER = path to an executable that is run instead of
 * `<python> jev_job_pick.py` (same stdin/stdout contract). SANTA_JEV_PYTHON overrides /usr/bin/python3.
 */
export type JevRoute = 'gemini' | 'opencode' | '9router' | 'typesafe' | 'vercel' | 'custom';
const ROUTES: readonly JevRoute[] = ['gemini', 'opencode', '9router', 'typesafe', 'vercel', 'custom'];

export interface JevJobPick {
  job: string | null;
  probability: number | null;
  ms: number;
  /** which route answered ('gemini' | 'opencode' | '9router' | 'typesafe' | 'vercel' | 'custom') */
  route?: JevRoute;
  /** short reason when the primary route failed before falling back to TypeSafe */
  ninerouterError?: string;
  /** set when Jev gave no usable answer; job is then null */
  error?: string;
}

export const JEV_TIMEOUT_MS = 5000;

/** The helper ships inside the plugin: dist/supervisor/ → mods/claude-mod/scripts/. */
export const helperScript = () => path.resolve(__dirname, '..', '..', 'scripts', 'jev_job_pick.py');

/** jev_choice.py lives in the SantaClaude checkout (config root), not in the plugin copy. */
export function jevChoicePath(configPath: string): string {
  return path.join(path.dirname(path.dirname(configPath)), 'services', 'skill-resolver', 'app',
                   'multi_client_resolver', 'jev_choice.py');
}

const sanitizeReason = (s: string): string => s.replace(/[^\w.:-]/g, '_').slice(0, 80);

export function pickJobWithJev(stateText: string, options: Record<string, string>,
                               opts: { configPath?: string; timeoutMs?: number } = {}): Promise<JevJobPick> {
  const timeoutMs = opts.timeoutMs ?? JEV_TIMEOUT_MS;
  const started = Date.now();
  const elapsed = () => Date.now() - started;
  return new Promise(resolve => {
    let done = false;
    let timer: NodeJS.Timeout | undefined;
    const finish = (r: JevJobPick) => { if (!done) { done = true; if (timer) clearTimeout(timer); resolve(r); } };
    const fail = (error: string, ninerouterError?: string) =>
      finish({ job: null, probability: null, ms: elapsed(), ...(ninerouterError ? { ninerouterError } : {}), error });

    const override = process.env.SANTA_JEV_HELPER;
    const command = override || process.env.SANTA_JEV_PYTHON || '/usr/bin/python3';
    const args = override ? [] : [helperScript()];
    if (!override && !fs.existsSync(args[0])) { fail('helper_missing'); return; }
    const env: NodeJS.ProcessEnv = { ...workerBaseEnv(process.env) };
    if (opts.configPath && !env.SANTA_JEV_CHOICE_PY) env.SANTA_JEV_CHOICE_PY = jevChoicePath(opts.configPath);
    // The helper reads the jev block (provider/endpoint/model) from the config itself.
    const configPath = process.env.SANTAWORK_CONFIG || opts.configPath;
    if (configPath) env.SANTAWORK_CONFIG = configPath;
    if (!override) {
      for (const key of ['GEMINI_API_KEY', 'GOOGLE_API_KEY', 'OPENCODE_API_KEY', 'TYPESAFE_API_KEY']) {
        if (process.env[key]) env[key] = process.env[key];
      }
    }

    let child: ReturnType<typeof spawn>;
    try { child = spawn(command, args, { stdio: ['pipe', 'pipe', 'ignore'], env }); }
    catch (err: any) { fail(`spawn_${err?.code || 'failed'}`); return; }
    timer = setTimeout(() => {
      try { child.kill('SIGKILL'); } catch {}
      child.stdout?.destroy(); child.stdin?.destroy(); // a grandchild holding the pipe must not keep us alive
      fail('timeout');
    }, timeoutMs);
    let out = '';
    child.stdout!.setEncoding('utf8');
    child.stdout!.on('data', (c: string) => { if (out.length < 65536) out += c; });
    child.on('error', (err: any) => fail(`spawn_${err?.code || 'failed'}`));
    child.on('close', () => {
      const line = out.trim().split('\n').pop() || '';
      let res: any;
      try { res = JSON.parse(line); } catch { fail('malformed_helper_output'); return; }
      if (!res || typeof res !== 'object') { fail('malformed_helper_output'); return; }
      const ninerouterError = typeof res.ninerouter_error === 'string' && res.ninerouter_error
        ? sanitizeReason(res.ninerouter_error) : undefined;
      if (typeof res.error === 'string' && res.error) { fail(sanitizeReason(res.error), ninerouterError); return; }
      const job = res.job ?? null;
      if (job !== null && (typeof job !== 'string' || !Object.hasOwn(options, job))) {
        fail('choice_outside_options', ninerouterError);
        return;
      }
      const p = res.probability === null || res.probability === undefined ? null : Number(res.probability);
      const route = ROUTES.find(r => r === res.route);
      finish({
        job,
        probability: p !== null && Number.isFinite(p) ? p : null,
        ms: typeof res.ms === 'number' && Number.isFinite(res.ms) ? Math.round(res.ms) : elapsed(),
        ...(route ? { route } : {}),
        ...(ninerouterError ? { ninerouterError } : {}),
      });
    });
    child.stdin!.on('error', () => { /* helper exited early: close/timeout decide */ });
    child.stdin!.end(JSON.stringify({ state_text: stateText, options, timeout_s: Math.max(1, (timeoutMs - 1000) / 1000) }));
  });
}
