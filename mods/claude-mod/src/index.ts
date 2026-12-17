import { childEnv } from './supervisor/workerSecrets';
import { hasSantaConfig, santaworkHome } from './supervisor/configBootstrap';
import { readSantaConfig, responseLanguage } from './supervisor/ninerouterEnv';
import { SupervisorBridge } from './supervisor/supervisorBridge';
import { DAGPipelineRunner } from './supervisor/dagRunner';
import { EXCLUSIVE_KEY } from './supervisor/exclusiveLock';
import { assignModes, jobModeConflict, modeFromArgs, parseMode, resolvePool } from './supervisor/swarmMode';
import { isPoolEffort, PoolMode, RESERVED_PROVIDER_IDS } from './supervisor/modelRouter';
import { getAgyModels, stripEffortSuffix } from './supervisor/cliBackends';
import { MissionControlUI } from './ui/MissionControl';
import { SantaServicesBridge } from './services/bridgeClient';
import { codeIndexCall, codeIndexQueryToken, codeIndexTarget, codeIndexWorkerNote, hostCodeIndexWorktreeId, CodeIndexTarget } from './services/codeIndex';
import { AutoSkillLearner } from './skills/autoSkillLearner';
import { folderDigest, readSkillFolder, SKILL_NAME_RE } from './skills/skillFolder';
import { toolNoteForHarness } from './skills/toolMapping';
export { claudeToolNote, antigravityToolNote, codexToolNote, toolNoteForHarness } from './skills/toolMapping';
import { daemonEnv, detectHarness, formatRecall, memoryContext, memoryPolicyLine, parentSessionId, RECALL_DEFAULTS } from './memory/memoryContext';
export { memoryPolicyLine } from './memory/memoryContext';
import { attestationForToolCall, parseRememberArgs, rememberFromPrompt, textSha } from './memory/attest';
import { listConflicts, MEMORY_ID, supersedeAfterReview, supersedeAfterSave } from './memory/supersede';
import { SwarmPipeline, ModelBadge, WorkerTask } from './types';
import { PROVIDERS, TASK_NEEDS } from './supervisor/taskProviders';
import { newerInstalledEntry } from './supervisor/pluginRoot';
import { canonicalRepositoryRoot, createPipelinePersister, DEFAULT_PIPELINE_RETENTION_DAYS, DEFAULT_RUNS_RETENTION_DAYS, acknowledgeLegacyStatus, canReportPipeline, ReportSettlement, reservePipelineReport, PipelineDoc, pipelineStatePath, sanitizeId, pruneRunFiles, readResumeState, runLogPath, runsDir, sessionPipelineReport, visiblePipelines } from './supervisor/pipelineState';
import { parseWaitArgs, waitForPipelines } from './supervisor/pipelineWait';
import { readRunnerInput, RunnerInputSignalError, waitForRunnerInput, writeRunnerInput } from './supervisor/runnerInput';
import { santaCommand, buildRedactedEventPayload, firstTurnHook, publishFirstTurn, renewFirstTurn, promptCapabilities, completeFirstTurn, releaseFirstTurn, writeHookOutput, computeHookIdentity, postAgentEnd, postDashboardJson } from './harness/harnessRuntime';
import { resolveAppConnection, runModConfigCli } from './services/appConfig';
export * from './harness/harnessRuntime';
export * as harnessRuntime from './harness/harnessRuntime';
import { titleForPrompt, titleForSessionStart, rememberFirstPrompt } from './hooks/sessionTitle';
import * as fs from 'fs';
import * as path from 'path';

/** Only operate on held copies created for task proposals, never an arbitrary queue-supplied path. */
function heldSkillPath(item: any, required = true): string {
  if (typeof item.skill_id !== 'string' || !SKILL_NAME_RE.test(item.skill_id)
      || typeof item.folder_digest !== 'string' || !/^[0-9a-f]{64}$/.test(item.folder_digest)
      || typeof item.source_path !== 'string') throw new Error('invalid skill metadata');
  if (!path.isAbsolute(item.source_path)) throw new Error('held path must be absolute');
  const state = path.resolve(santaworkHome());
  const root = path.join(state, 'skill-proposals');
  const held = path.resolve(item.source_path);
  const rel = path.relative(root, held).split(path.sep);
  if (rel.length !== 3 || rel.slice(0, 2).some(p => !SKILL_NAME_RE.test(p) && !/^[0-9a-f]{64}$/.test(p))
      || rel[2] !== `${item.skill_id}-${item.folder_digest.slice(0, 12)}`) throw new Error('path outside task proposal storage');
  // A symlink in any segment could otherwise escape the held root, including on rejection cleanup.
  for (const p of [...(process.env.HOME ? [process.env.HOME] : []), state, root,
                   path.join(root, rel[0]), path.join(root, rel[0], rel[1]), held]) {
    try { if (fs.lstatSync(p).isSymbolicLink()) throw new Error('symlink in held path'); }
    catch (e: any) { if (e?.code !== 'ENOENT' || required) throw e; }
  }
  if (required && !fs.statSync(held).isDirectory()) throw new Error('held folder missing');
  return held;
}

/**
 * SantaClaude repo root. When the plugin runs from the Claude plugin cache
 * (~/.claude/plugins/cache/...), the plugin ancestors may not include the repo, so resolve explicitly.
 */
export function resolveSantaRoot(): string {
  const candidates = [
    process.env.SANTAWORK_ROOT || process.env.SANTACLAUDE_ROOT,
    path.resolve(__dirname, '..', '..', '..'), // dev: mods/claude-mod/dist -> repo root
    path.resolve(__dirname, '..', '..'),       // legacy layout
    path.join(process.env.HOME || '', 'projects', 'SantaWork'),
  ].filter(Boolean) as string[];
  for (const c of candidates) {
    if (hasSantaConfig(c)) return c;
  }
  return candidates[candidates.length - 1];
}
const SANTA_ROOT = resolveSantaRoot();

const SYNC_USAGE = 'usage: sync [--dry-run]\n\nSync local/discovered skills to the Central Skill Resolver.\nWith --dry-run, print what would be pushed, Knowledge-Gate-screened and pruned without pushing or removing anything.';

export function formatSyncDryRun(res: { synced: string[]; failed: { id: string; error: string }[]; unchanged: number;
                                          skipped?: { id: string; reason: string }[]; removed?: string[] }): string {
  const gated = res.skipped ?? [];
  return [
    '🎅 SantaClaude: Skill sync dry run — nothing was pushed or removed.',
    `Would push (${res.synced.length}): ${res.synced.join(', ') || 'none'}`,
    `Would be screened by the Knowledge Gate first (${gated.length}): ${gated.map(s => s.id).join(', ') || 'none'}`,
    `Would prune from store (${res.removed?.length ?? 0}): ${(res.removed ?? []).join(', ') || 'none'}`,
    `Unchanged (${res.unchanged}).`,
  ].join('\n');
}

export function formatSyncResult(res: { synced: string[]; failed: { id: string; error: string }[]; unchanged: number;
                                         skipped?: { id: string; reason: string }[]; removed?: string[] }): string {
  const whole = res.skipped?.find(s => s.id === '*');
  if (whole) return `🎅 SantaClaude: skill sync skipped (${whole.reason})`;
  let msg = `🎅 SantaClaude: Synced ${res.synced.length} skill(s) to Central Skill Resolver: ${res.synced.join(', ') || 'none'} (${res.unchanged} unchanged)`;
  if (res.removed?.length) msg += `\n🧹 Removed ${res.removed.length} from store: ${res.removed.join(', ')}`;
  if (res.skipped?.length) msg += `\n🚫 ${res.skipped.length} held back: ` + res.skipped.map(s => `${s.id} (${s.reason})`).join(', ');
  if (res.failed.length > 0) {
    msg += `\n⚠️ ${res.failed.length} failed: ` + res.failed.map(f => `${f.id} (${f.error})`).join(', ');
  }
  return msg;
}

export class SantaClaudeMod {
  private supervisor: SupervisorBridge;
  private services: SantaServicesBridge;
  private activePipeline: SwarmPipeline | null = null;
  private statusReports: PipelineDoc[] = [];
  public acknowledgeStatus(): void {
    this.statusReports.forEach(acknowledgeLegacyStatus);
    this.statusReports = [];
  }
  constructor() {
    this.supervisor = new SupervisorBridge();
    this.services = new SantaServicesBridge();
  }

  /**
   * Build additional context for a user turn.
   * 1. Enforces SantaClaude Curated Memory policy (suppresses local CLAUDE.md / auto-memory).
   * 2. Resolves Just-in-Time skills from SantaClaude Skill Resolver and relevant approved memories.
   * Claude Code's UserPromptSubmit hook APPENDS stdout as context (it never replaces the prompt),
   * so we must NOT echo the prompt back. Returns '' when nothing useful to add.
   */
  public async buildPromptContext(
    prompt: string,
    opts: { includePrompt?: boolean; firstTurn?: boolean; sessionId?: string; harness?: string; cwd?: string; role?: string } = {}
  ): Promise<{ text: string; skill?: string }> {
    const harness = opts.harness || 'claude';
    const targetCwd = opts.cwd || process.cwd();
    const parts: string[] = [];
    if (opts.includePrompt) parts.push(prompt);
    if (opts.role === 'checker' || process.env.SANTA_ROLE === 'checker') return { text: parts.join('\n\n') };

    // 1. Policy directives: once per session, not every turn (token economy)
    const mem = memoryContext(targetCwd);
    const workerPolicyInjected = mem.origin === 'swarm' && process.env.SANTA_WORKER_POLICY_INJECTED === '1';
    if (opts.firstTurn && !workerPolicyInjected) {
      parts.push(memoryPolicyLine(mem, { harness }));
      // Boss Code Index note. Swarm workers get theirs from dagRunner's task prompt instead.
      if (mem.origin !== 'swarm') {
        const language = responseLanguage();
        parts.push(`[Human Response Language: Reply to the user in ${/^auto$/i.test(language) ? "the same language as the user's message" : language}.]`);
        const ciTarget = codeIndexTarget(targetCwd);
        if (ciTarget) {
          parts.push(codeIndexWorkerNote(ciTarget, santaCommand('code-index-reference')).trim());
        }
      }
    }

    // 2. JIT skill + 3. relevant approved memories + 4. active Project Goal, fetched in parallel within hook budget
    // Swarm workers already received the approved memories from the runner in their task prompt.
    if (mem.origin === 'swarm') return { text: parts.join('\n\n') };
    let skillId: string | undefined;
    const { fetchActiveGoalBlock } = await import('./services/goalClient');
    const services = Promise.all([
      this.services.resolveAndLoadFullSkill(prompt, { minScore: 0.52, timeoutMs: 4000 }).catch(() => null),
      this.services.recall(prompt, mem.project, RECALL_DEFAULTS.limit, RECALL_DEFAULTS.timeoutMs).catch(() => null),
      fetchActiveGoalBlock(targetCwd, opts.sessionId, process.env, 1200).catch(() => ''),
    ]);
    let timer: NodeJS.Timeout;
    const budget = new Promise<[null, null, string]>(resolve => { timer = setTimeout(() => resolve([null, null, '']), 4500); });
    const [skill, recall, goalBlock] = await Promise.race([services, budget]).finally(() => clearTimeout(timer));
    if (skill?.content) {
      skillId = skill.id;
      parts.push(`--- [SantaWork Active Skill: ${skill.id} (score ${(skill.score ?? 0).toFixed(2)})] ---\n${toolNoteForHarness(skill.content, harness)}${skill.content}\n---`);
    }
    const memBlock = Array.isArray(recall?.results) ? formatRecall(recall.results) : '';
    if (memBlock) parts.push(memBlock);
    if (goalBlock) parts.push(goalBlock);

    return { text: parts.join('\n\n'), skill: skillId };
  }

  /**
   * Custom Slash Command: /santa
   */
  public async handleSlashCommand(_command: string, args: string[]): Promise<string> {
    const sub = args[0] || 'status';
    if (sub === 'cancel') {
      try { return (await import('./supervisor/pipelineCancel')).requestCancel(args.slice(1)); }
      catch (err: any) { process.exitCode = 1; return `🎅 cancel: ${err.message}`; }
    }

    if (sub === 'diff') {
      try {
        const { execSync } = require('child_process');
        const diff = execSync('git diff HEAD -U1 | head -n 60', { env: childEnv(), encoding: 'utf-8' }).trim();
        return diff ? `🔍 SantaClaude In-Chat Pre-Merge Diff:\n\`\`\`diff\n${diff}\n\`\`\`` : '🔍 Clean working tree. No uncommitted changes.';
      } catch (e: any) {
        return `Diff error: ${e.message}`;
      }
    }

    if (sub === 'ui') {
      const url = resolveAppConnection().serverUrl;
      try {
        const { execFileSync } = require('child_process');
        execFileSync('open', [url], { env: childEnv() });
        return `🎅 SantaClaude: Opened Mission Control & Observability Dashboard in browser (${url})`;
      } catch (e: any) {
        return `🎅 SantaClaude Dashboard: ${url}`;
      }
    }

    if (sub === 'status' || sub === 'dashboard') {
      // Swarms run detached, so a fresh process has no in-memory pipeline: read the persisted state
      // files (launch-state ones with a live runner, finished ones from the last 2 h) instead.
      const modes = `🎛️ Enabled modes: ${this.supervisor.router.enabled().join(', ')} (priority pinned > fast; pinned always on); backend harness: ${this.supervisor.defaultCli()}`;
      const views: string[] = [];
      if (this.activePipeline) views.push(MissionControlUI.renderDashboard(this.activePipeline));
      const snapshots = visiblePipelines(Date.now(), args.includes('--all'));
      for (const snap of snapshots) views.push(MissionControlUI.renderDashboard(pipelineFromSnapshot(snap)));
      this.statusReports = snapshots.filter(d => !d.chat_sid);
      if (!views.length) {
        const url = resolveAppConnection().serverUrl;
        try {
          const { execFileSync } = require('child_process');
          execFileSync('open', [url], { env: childEnv() });
        } catch {}
        return `🎅 SantaClaude: Opened Mission Control at ${url} (No active terminal swarm pipeline running).\n${modes}`;
      }
      return `${modes}\n\n${views.join('\n\n')}`;
    }

    if (sub === 'pool') {
      const r = this.supervisor.router;
      const cd = r.cooldowns();
      const recentFailures = r.recentPinnedFailures();
      const enabled = r.enabled();
      const fastEff = r.fastEffort();
      const agyListing = getAgyModels();
      const fmtCd = (key: string) => {
        const entry = cd[key];
        if (!entry) return '';
        const d = new Date(entry.until * 1000);
        const hhmm = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
        const rsn = entry.reason.length > 60 ? `${entry.reason.slice(0, 59)}…` : entry.reason;
        return `  ⏸ cooldown until ${hhmm} (${rsn})`;
      };
      const fmtAgyMissing = (m: ModelBadge, eff: string) => {
        if (m.provider !== 'agy' || !agyListing.ok) return '';
        const target = `${m.model}-${eff}`;
        return agyListing.models.has(target) ? '' : `  ⚠️ agy has no ${target}`;
      };
      // fast entry lines keep "  N. [provider/model] effort=..." (+ "◀ next" for fast): dashboard/server.py parses them
      const ordered = (mode: PoolMode) => {
        const activeList = r.pool(mode);
        const activeKeys = new Set(activeList.map(m => `${m.provider}/${m.model}`));
        return [...activeList, ...r.allPool(mode).filter(m => !activeKeys.has(`${m.provider}/${m.model}`))];
      };
      const off = (mode: PoolMode) => enabled.includes(mode) ? '' : ' (off)';
      const nxt = r.peek('fast')?.model;
      const fast = ordered('fast').map((m, i) => {
        const key = `${m.provider}/${m.model}`;
        return `  ${i + 1}. [${key}] effort=${fastEff}${m.model === nxt ? '  ◀ next' : ''}${fmtCd(key)}${fmtAgyMissing(m, fastEff)}`;
      }).join('\n');
      const pc = r.pinnedConfig();
      const cards = pc.cards.map(card => {
        const namesLine = card.names.length
          ? card.names.map(n => `${n.name}${n.name === pc.defaultJob ? ' (default)' : ''}`).join(', ')
          : '(none — ⚠️ unreachable card)';
        const bossTag = card.label === pc.defaultBoss ? ' [default boss]' : '';
        const entries = card.models.map((m, i) => {
          const key = `${m.provider}/${m.model}`;
          return `      ${i + 1}. [${key}]${fmtCd(key)}${key in recentFailures ? '  ⏳ recent-fail' : ''}`;
        });
        return `  ▸ ${card.label}${bossTag}${card.description ? ` — ${card.description}` : ''}\n` +
          `    names: ${namesLine}\n` +
          (entries.length ? entries.join('\n') : '      (no models — ⚠️ tasks on this card fail fast)');
      }).join('\n');
      const warns = [...r.warnings()];
      if (agyListing.ok) {
        for (const m of r.allPool('fast')) {
          const target = `${m.model}-${fastEff}`;
          if (m.provider === 'agy' && !agyListing.models.has(target)) {
            warns.push(`fast pool entry agy/${m.model}: agy has no ${target}`);
          }
        }
      }
      const warnSection = warns.length ? `\n${warns.map(w => `⚠️ ${w}`).join('\n')}` : '';
      return `🎅 SantaClaude Model Pools (via 9router)\nbackend harness: ${this.supervisor.defaultCli()}\n` +
        `enabled: ${enabled.join(', ')} (priority pinned > fast; pinned always on)\n` +
        `fast  (round-robin, effort ${fastEff} (set in dashboard))${off('fast')}:\n${fast || '  (empty)'}\n` +
        `pinned (random per card, skips recently failed):\n` +
        `  effort: per task (spec), default medium\n` +
        `  decision model: ${pc.jev ? 'on — configured decision model picks the job from the task title + first 500 prompt chars' : 'off'}\n` +
        `  default job: ${pc.defaultJob || 'none'}\n` +
        `  default boss: ${pc.defaultBoss || 'none'}\n` +
        (cards || '  (no cards — pinned tasks fail fast)') +
        warnSection;
    }

    if (sub === 'rotate') {
      const mode = args[1] || 'fast';
      if (mode === 'pinned') return '🔄 pinned pool: nothing to rotate — each card draws randomly (skipping recently failed models)';
      if (mode !== 'fast') return '🎅 usage: /santa rotate [fast|pinned]';
      const { skipped, next } = this.supervisor.router.rotate('fast');
      return `🔄 fast pool: skipped [${skipped}] → next dispatch will use [${next}]`;
    }

    if (sub === 'run') {
      return this.runFromSpec(args.slice(1));
    }

    if (sub === 'sync') {
      const flags = args.slice(1);
      const bad = flags.filter(f => !['--dry-run', '--help', '-h'].includes(f));
      if (bad.length) return `🎅 SantaClaude: unknown sync flag(s): ${bad.join(', ')}\n${SYNC_USAGE}`;
      if (flags.includes('--help') || flags.includes('-h')) return SYNC_USAGE;
      const dryRun = flags.includes('--dry-run');
      const learner = new AutoSkillLearner(this.services);
      const res = await learner.syncDiscoveredSkills(undefined, undefined, { dryRun });
      return dryRun ? formatSyncDryRun(res) : formatSyncResult(res);
    }

    if (sub === 'index' || sub === 'init-project') {
      try {
        const { execFileSync } = require('child_process');
        const scriptPath = path.resolve(SANTA_ROOT, 'scripts', 'ensure-project-watcher.py');
        const out = execFileSync('python3', [scriptPath, '--path', process.cwd()], { env: { ...childEnv(), SANTAWORK_AUTH_TOKEN: process.env.SANTAWORK_AUTH_TOKEN }, encoding: 'utf-8' });
        const res = JSON.parse(out);
        if (res.skipped) return `🎅 SantaWork Code Index: Skipped (${res.reason})`;
        if (!res.ok) return `🎅 SantaWork Code Index Error: ${res.error || 'failed to register watcher'}`;
        return `🎅 SantaWork Code Index: Project [${res.project_id}] registered with built-in watcher (${res.path})`;
      } catch (e: any) {
        return `🎅 SantaClaude Code Index Provisioning Error: ${e.message}`;
      }
    }

    return `🎅 SantaClaude Commands:
  /santa status                 - Show Swarm Mission Control dashboard (+ which pools are enabled)
  /santa pool                   - Show the pools: fast (round-robin, ◀ next),
                                  pinned (random per job card, skips recently failed), default job/boss, enabled ticks and Jev on/off
  /santa rotate [fast]          - Skip the next fast model (pinned is random: nothing to rotate)
  /santa sync [--dry-run]       - Sync local/discovered skills to Central Skill Resolver (--dry-run previews without writing)
  /santa index                  - Register the current project with the built-in Code Index watcher
  node mods/claude-mod/dist/index.js code-index <search|symbols|refs|deps|read|status|projects|def|lsp-refs|hover|lsp-status> [--project <id>] [--worktree <id>] ...
                                - Query the read-only Code Index; flags override env, then host identity, then cwd (default worktree: host identity or main)
  /santa run <spec.json> [--mode fast|pinned] [--parallel N] [--goal <goalId>] [--milestone <M#>]
                                - Launch parallel worker pipeline from a spec file
                                  request: task "mode" (task "job" = pinned) > --mode > spec "mode" >
                                  default pinned (pool = fast if requested and enabled, else pinned)
                                  pinned job: task "job" > spec "job" > default_job, or the configured decision model when pinned.jev is on
  /santa run --task "<prompt>" [--mode ...]  - Single LLM worker (quick)
  /santa cancel <pipelineId> [--task <taskId>] --reason "<text>" - Stop without relay (reason: 1–200 chars)
  node mods/claude-mod/dist/index.js wait <pipelineId> [<pipelineId> ...] [--any] [--timeout <seconds>] [--interval <ms>]
                                - Block until a background pipeline finishes (read-only notification helper)`;
  }

  /**
   * /santa run — build a SwarmPipeline from a JSON spec (or a single --task prompt) and run it
   * with the two pool pick rules (fast round-robin / pinned random job-card draws) and
   * relay failover. Spec shape:
   *   { "name": "...", "tasks": [ { "id","title","type":"script_only|llm_worker","command"|"prompt","skills":[],"dependsOn":[],"scope":[] } ] }
   * An llm_worker may pin "model" (+ "provider", "effort"): "agy" / "muse" use their own CLI; provider "a" uses the configured Claude, Pi or Maki CLI.
   * Pool per task (swarmMode.ts): the request is task "mode" (a task "job" implies pinned) > --mode > spec "mode" >
   * fast if other tasks depend on it > none; it lands in fast when fast is ticked in
   * mode_routes.enabled, else in pinned (always enabled) — re-resolved at every pick.
   * Pinned tasks draw randomly from one job card, avoiding recent failures: task "job" > spec "job" > default_job (or Jev's pick).
   *
   * Default (the slash command): validate the spec here, then launch a detached runner
   * (`run ... --foreground --pipeline-id <id>`) and return a launch receipt — the caller's shell
   * (a boss session) must not stay blocked for the whole pipeline. --foreground is the runner itself.
   */
  private async runFromSpec(args: string[]): Promise<string> {
    const get = (flag: string) => { const i = args.indexOf(flag); return i >= 0 ? args[i + 1] : undefined; };
    let pipelineRetentionDays = DEFAULT_PIPELINE_RETENTION_DAYS, runsRetentionDays = DEFAULT_RUNS_RETENTION_DAYS;
    try {
      const policy = JSON.parse(fs.readFileSync(this.supervisor.configPath, 'utf8')).engine_policy;
      if (Number.isFinite(policy?.pipeline_retention_days) && policy.pipeline_retention_days >= 0)
        pipelineRetentionDays = policy.pipeline_retention_days;
      runsRetentionDays = policy?.runs_retention_days ?? DEFAULT_RUNS_RETENTION_DAYS;
    } catch (err: any) {
      console.warn(`⚠️ retention config: ${err.code || 'invalid JSON'}; using ${DEFAULT_PIPELINE_RETENTION_DAYS} days for pipeline state and ${DEFAULT_RUNS_RETENTION_DAYS} days for runs`);
    }
    let launchTasks: any[] | undefined;
    const inputPath = get('--runner-input');
    if (inputPath) {
      if (!args.includes('--foreground')) return '🎅 runner input requires --foreground';
      const pipelineId = get('--pipeline-id');
      try {
        const input = readRunnerInput(inputPath);
        args = [...input.args, '--foreground', '--pipeline-id', pipelineId!];
        launchTasks = input.tasks;
      } catch (error: any) {
        const reason = `runner input unavailable (${error.code || 'invalid input'}); launch cancelled before consumption`;
        console.error(reason); // detached stdout/stderr is already the run log
        process.exitCode = 1;
        try {
          const snap = JSON.parse(fs.readFileSync(pipelineStatePath(pipelineId!), 'utf8'));
          const failed = pipelineFromSnapshot(snap);
          failed.status = 'failed';
          for (const task of failed.tasks) { task.status = 'failed'; task.liveLog.push(`❌ ${reason}`); }
          createPipelinePersister({ cwd: snap.cwd, sessionId: snap.session_id, harness: snap.launch_harness || detectHarness(),
            repositoryRoot: snap.repositoryRoot, launchOrigin: snap.launchOrigin }, undefined, pipelineRetentionDays * 86400000)(failed, true);
        } catch (stateError: any) { console.error(`cannot record runner input failure (${stateError.code || 'invalid state'})`); }
        return `🎅 ${reason}\nLog: ${runLogPath(pipelineId!)}`;
      }
    }
    const foreground = args.includes('--foreground');
    const givenPipelineId = get('--pipeline-id'); // set by the launcher: keep updating ITS state file
    const argMode = modeFromArgs(args);
    if (argMode.error) return `🎅 ${argMode.error}`;
    const parallel = parseInt(get('--parallel') || '4', 10) || 4;
    const inlineTask = get('--task');
    const resumedFrom = get('--resume');
    if (args.includes('--resume')) {
      if (args.includes('--task')) return '🎅 --resume cannot be used with inline --task; supply the original spec';
      if (!resumedFrom || resumedFrom.startsWith('--')) return '🎅 --resume requires a previous pipeline id';
      if (resumedFrom === givenPipelineId) return '🎅 --resume must create a new pipeline id';
    }
    const specPath = args.find(a => a.endsWith('.json'));

    let name = 'adhoc';
    let rawTasks: any[] = [];
    let specMode: { mode?: PoolMode; error?: string } = {};
    let specFile: any = null;
    if (inlineTask) {
      rawTasks = launchTasks ?? [{ id: `t${Date.now().toString(36)}`, title: inlineTask.slice(0, 60), type: 'llm_worker', prompt: inlineTask }];
    } else if (specPath && fs.existsSync(specPath)) {
      let spec: any;
      try { spec = JSON.parse(fs.readFileSync(specPath, 'utf8')); }
      catch (e: any) { return `🎅 cannot read spec ${specPath}: ${e.message}`; }
      specFile = spec;
      name = spec.name || path.basename(specPath, '.json');
      rawTasks = spec.tasks || [];
      specMode = parseMode(spec.mode, 'spec');
    } else {
      return '🎅 usage: /santa run <spec.json> | --task "<prompt>"  [--mode fast|pinned] [--parallel N]';
    }
    const pipelineId = givenPipelineId || `pipe_${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;
    if (specFile?.after !== undefined && !Array.isArray(specFile.after)) return '🎅 spec after must be an array of pipeline ids';
    const after: unknown[] = [...(specFile?.after || [])];
    for (let i = 0; i < args.length; i++) if (args[i] === '--after') {
      const id = args[++i];
      if (!id || id.startsWith('--')) return '🎅 spec --after requires a pipeline id';
      after.push(id);
    }
    if (after.length > 20) return '🎅 spec after accepts at most 20 pipeline ids';
    for (const id of after) {
      if (typeof id !== 'string' || !id || sanitizeId(id) !== id) return '🎅 spec after contains an invalid pipeline id';
      if (id === pipelineId) return '🎅 spec after cannot name the pipeline itself';
      try { if (!fs.statSync(pipelineStatePath(id)).isFile()) throw new Error('not a file'); }
      catch { return `🎅 spec after: no pipeline state file for "${id}"`; }
    }
    const afterPolicy = specFile?.afterPolicy === undefined ? 'completed' : specFile.afterPolicy;
    if (afterPolicy !== 'completed' && afterPolicy !== 'finished') return '🎅 spec afterPolicy must be "completed" or "finished"';
    if (!rawTasks.length) return '🎅 spec has no tasks';
    const ids = rawTasks.map((t: any) => String(t.id));
    const dup = ids.find((id, i) => ids.indexOf(id) !== i);
    if (dup) return `🎅 spec has duplicate task id "${dup}" — ids must be unique (each task gets its own worktree)`;
    let previous: PipelineDoc | undefined;
    if (resumedFrom) {
      try { previous = readResumeState(resumedFrom, ids, process.cwd()); }
      catch (err: any) { process.exitCode = 1; return `🎅 ${err.message}`; }
    }
    for (const t of rawTasks) {
      if (t.readOnly !== undefined && typeof t.readOnly !== 'boolean') return `🎅 spec task "${t.id}" has invalid readOnly — expected a boolean`;
      if (t.allowCommit !== undefined && typeof t.allowCommit !== 'boolean') return `🎅 spec task "${t.id}" has invalid allowCommit — expected a boolean`;
      if (t.worktree !== undefined && t.worktree !== 'none') return `🎅 spec task "${t.id}" has invalid worktree — expected "none"`;
      if (t.worktree === 'none') {
        if (t.continueWorktree) return `🎅 spec task "${t.id}": worktree "none" cannot be used with continueWorktree`;
        const old = previous?.tasks?.find(old => old.id === String(t.id));
        if (old && old.worktree_mode !== 'none' && old.worktree) return `🎅 spec task "${t.id}": worktree "none" cannot resume a task that had a worktree`;
        if (!/^[a-zA-Z0-9_-][a-zA-Z0-9._-]*$/.test(String(t.id))) return `🎅 spec task "${t.id}" has invalid scratch task id`;
      }
      if (t.continueWorktree !== undefined && typeof t.continueWorktree !== 'boolean') {
        return `🎅 spec task "${t.id}" has invalid continueWorktree — expected a boolean`;
      }
      if (t.exclusive !== undefined && t.exclusive !== true
          && (typeof t.exclusive !== 'string' || !EXCLUSIVE_KEY.test(t.exclusive))) {
        return `🎅 spec task "${t.id}": exclusive must be true or a key matching [A-Za-z0-9_.-]{1,64}`;
      }
      if (t.base !== undefined) {
        if (typeof t.base !== 'string') return `🎅 spec task "${t.id}": base must be a task id string`;
        if (t.base === String(t.id)) return `🎅 spec task "${t.id}": base cannot name itself`;
        const upstream = rawTasks.find(u => String(u.id) === t.base);
        if (!upstream) return `🎅 spec task "${t.id}": base names unknown task "${t.base}"`;
        if (t.worktree === 'none' || upstream.worktree === 'none') return `🎅 spec task "${t.id}": base cannot use worktree "none" on either task`;
        if (t.dependsOn !== undefined && !Array.isArray(t.dependsOn)) return `🎅 spec task "${t.id}": base requires dependsOn to be an array`;
        if (!(t.dependsOn || []).includes(t.base)) t.dependsOn = [...(t.dependsOn || []), t.base];
      }
      if (t.skills !== undefined) {
        if (!Array.isArray(t.skills)) return `🎅 spec task "${t.id}" has invalid skills — expected an array of skill ids`;
        const bad = t.skills.find((id: any) => typeof id !== 'string' || !SKILL_NAME_RE.test(id));
        if (bad !== undefined) return `🎅 spec task "${t.id}" has invalid skill id ${JSON.stringify(bad)}`;
      }
      if (t.onUpstreamFailure !== undefined && t.onUpstreamFailure !== 'cancel' && t.onUpstreamFailure !== 'run') {
        return `🎅 spec task "${t.id}" has invalid onUpstreamFailure — expected "cancel" or "run"`;
      }
      if (t.idleTimeoutMinutes !== undefined && (typeof t.idleTimeoutMinutes !== 'number'
          || !Number.isFinite(t.idleTimeoutMinutes) || t.idleTimeoutMinutes <= 0)) {
        return `🎅 spec task "${t.id}" has invalid idleTimeoutMinutes — expected a positive finite number; got ${JSON.stringify(t.idleTimeoutMinutes)}`;
      }
      if (t.maxDurationMinutes !== undefined && t.maxDurationMinutes !== null
          && (typeof t.maxDurationMinutes !== 'number' || !Number.isFinite(t.maxDurationMinutes) || t.maxDurationMinutes < 0)) {
        return `🎅 spec task "${t.id}" has invalid maxDurationMinutes — expected null or a non-negative finite number (0/null disables the wall cap); got ${JSON.stringify(t.maxDurationMinutes)}`;
      }
      if (t.maxTurns !== undefined && (typeof t.maxTurns !== 'number' || !Number.isSafeInteger(t.maxTurns) || t.maxTurns <= 0)) {
        return `🎅 spec task "${t.id}" has invalid maxTurns — expected a positive integer; got ${JSON.stringify(t.maxTurns)}`;
      }
      if (t.expectedArtifacts !== undefined) {
        if (!Array.isArray(t.expectedArtifacts) || t.expectedArtifacts.length > 20
            || t.expectedArtifacts.some((p: unknown) => typeof p !== 'string' || !p.trim())) {
          return `🎅 spec task "${t.id}" has invalid expectedArtifacts — expected at most 20 non-empty path strings; got ${JSON.stringify(t.expectedArtifacts)}`;
        }
      }
      if (t.uniqueWorktreeOnCollision !== undefined && typeof t.uniqueWorktreeOnCollision !== 'boolean') {
        return `🎅 spec task "${t.id}" has invalid uniqueWorktreeOnCollision — expected a boolean; got ${JSON.stringify(t.uniqueWorktreeOnCollision)}`;
      }
      if (t.mcpServers !== undefined && (!Array.isArray(t.mcpServers)
          || t.mcpServers.some((name: unknown) => typeof name !== 'string' || !/^[A-Za-z0-9_.-]+$/.test(name))
          || new Set(t.mcpServers).size !== t.mcpServers.length)) {
        return `🎅 spec task "${t.id}" has invalid mcpServers — expected unique server names matching [A-Za-z0-9_.-]+`;
      }
      for (const [field, known] of [['excludeProviders', PROVIDERS], ['allowProviders', PROVIDERS], ['needs', TASK_NEEDS]] as const) {
        if (t[field] === undefined) continue;
        if (!Array.isArray(t[field]) || t[field].some((v: any) => typeof v !== 'string' || !(known as readonly string[]).includes(v))) {
          return `🎅 spec task "${t.id}" has invalid ${field} — expected an array of ${known.join(', ')}; got ${JSON.stringify(t[field])}`;
        }
      }
    }
    if (specMode.error) return `🎅 ${specMode.error}`;
    const taskModes = rawTasks.map((t: any) => parseMode(t.mode, `task ${t.id}`));
    const badTask = taskModes.find(m => m.error);
    if (badTask) return `🎅 ${badTask.error}`;
    // pinned job names: a task/spec "job" must name a configured card job name (and not a duplicate across cards)
    const router = this.supervisor.router;
    const pinnedCfg = router.pinnedConfig();
    const categories = router.jobsGroupedByCard();
    const badJob = (job: unknown, where: string) => {
      if (job === undefined) return null;
      if (typeof job !== 'string' || !pinnedCfg.jobs.includes(job)) {
        return `🎅 ${where}: unknown job ${JSON.stringify(job)} — categories: ${categories}`;
      }
      if (pinnedCfg.duplicateNames.includes(job)) {
        return `🎅 ${where}: job "${job}" is duplicated across multiple pinned cards — fix mode_routes.pinned.cards`;
      }
      return null;
    };
    const specJob = inlineTask ? undefined : specFile?.job;
    const specEffort = inlineTask ? undefined : specFile?.effort;
    const specJobError = badJob(specJob, 'spec');
    if (specJobError) return specJobError;
    for (const [i, t] of rawTasks.entries()) {
      const err = badJob(t.job, `task ${t.id}`) || jobModeConflict(String(t.id), t.job, taskModes[i].mode);
      if (err) return err.startsWith('🎅') ? err : `🎅 ${err}`;
    }
    const explicit = argMode.mode ? { mode: argMode.mode, source: '--mode' }
      : specMode.mode ? { mode: specMode.mode, source: 'spec mode' } : undefined;
    const enabled = router.enabled();
    const mode: PoolMode = resolvePool(explicit?.mode, enabled).pool;

    const pipeline: SwarmPipeline = {
      launchHarness: detectHarness(process.env),
      pipelineId, // unique: it names the state file
      ...(after.length ? { after: [...new Set(after as string[])], afterPolicy } : {}),
      name,
      ...(resumedFrom ? { resumedFrom } : {}),
      status: 'idle',
      mode,
      ...(specJob ? { job: specJob } : {}),
      ...(specEffort !== undefined ? { effort: String(specEffort) } : {}),
      activeModelPool: router.pool(mode, mode === 'pinned' ? (specJob || pinnedCfg.defaultJob) : undefined),
      roundRobinIndex: 0,
      tasks: rawTasks.map((t: any, i: number) => ({
        id: String(t.id),
        title: t.title || String(t.id),
        type: t.type === 'script_only' ? 'script_only' : 'llm_worker',
        command: t.command,
        prompt: t.prompt,
        continueWorktree: t.worktree === 'none' ? false : !!resumedFrom || t.continueWorktree,
        worktree: t.worktree,
        base: t.base,
        exclusive: t.exclusive,
        skills: t.skills,
        excludeProviders: t.excludeProviders,
        allowProviders: t.allowProviders,
        needs: t.needs,
        idleTimeoutMinutes: t.idleTimeoutMinutes,
        maxDurationMinutes: t.maxDurationMinutes,
        maxTurns: t.maxTurns,
        expectedArtifacts: t.expectedArtifacts,
        uniqueWorktreeOnCollision: t.uniqueWorktreeOnCollision,
        mcpServers: t.mcpServers,
        scope: t.scope || [],
        readOnly: t.readOnly,
        allowCommit: t.allowCommit,
        dependsOn: t.dependsOn || [],
        onUpstreamFailure: t.onUpstreamFailure,
        status: 'pending',
        liveLog: [],
        ...(taskModes[i].mode ? { mode: taskModes[i].mode } : {}),
        ...(t.job ? { job: t.job } : {}),
        ...(t.effort !== undefined ? { effort: String(t.effort) } : {}),
        ...(t.model ? { modelBadge: { provider: String(t.provider || 'a'), model: stripEffortSuffix(String(t.provider || 'a'), String(t.model)), effort: isPoolEffort(t.effort) ? t.effort : 'low', backend: RESERVED_PROVIDER_IDS.includes(String(t.provider || 'a')) ? 'direct' : 'custom' } } : {}),
      })),
    };
    if (previous) for (const task of pipeline.tasks) {
      const old = previous.tasks!.find(t => t.id === task.id)!;
      if (old.status === 'completed') {
        task.status = 'completed';
        task.worktreeDir = old.worktree;
        task.headSha = old.headSha;
        task.hasUncommittedChanges = old.hasUncommittedChanges;
        task.finalResult = old.finalResult;
        task.summaryPath = old.summary_file;
        task.liveLog = [`✅ completed in ${resumedFrom}`];
      } else {
        task.previousOutcome = `${old.status || 'unknown'} — ${old.live_log?.slice(-1)[0] || ''}`;
      }
    }
    // the request is fixed now; the pool shown here follows today's ticks and is re-resolved at every pick
    assignModes(pipeline.tasks, explicit, enabled);
    for (const t of pipeline.tasks) {
      if (t.type !== 'llm_worker' || t.command) continue;
      if (t.mode === 'pinned' || t.requestedMode === 'pinned') {
        const eff = t.effort !== undefined ? t.effort : specEffort;
        if (eff !== undefined && eff !== '' && !isPoolEffort(eff)) {
          return `🎅 task ${t.id}: invalid pinned effort ${JSON.stringify(eff)} — expected low, medium or high`;
        }
      }
    }
    const modesUsed = [...new Set(pipeline.tasks.map(t => t.mode!))];
    const emptyPool = modesUsed.find(m => m !== 'pinned' && !router.pool(m).length);
    if (emptyPool) return `🎅 no usable models in the ${emptyPool} pool — check config/santawork.json`;
    // pinned needs a job: fail fast now when today's ticks already put a worker task there without one
    // (tasks with an explicit model pin or with Jev on don't need a pre-selected job; the runner checks again because ticks can change)
    const jobless = pinnedCfg.jev ? undefined : pipeline.tasks.find(t =>
      t.type === 'llm_worker' && !t.command && !t.modelBadge && t.mode === 'pinned' && !t.job && !specJob && !pinnedCfg.defaultJob);
    if (jobless) {
      return `🎅 task ${jobless.id} runs in the pinned pool but has no job: set "job" on the task or the spec, or mode_routes.pinned.default_job (categories: ${categories})`;
    }

    const flagVal = (name: string): string | undefined => {
      const idx = args.indexOf(name);
      if (idx >= 0 && args[idx + 1] && !args[idx + 1].startsWith('--')) return args[idx + 1];
      const eq = args.find(a => a.startsWith(`${name}=`));
      return eq ? eq.slice(name.length + 1) : undefined;
    };
    const goalId = flagVal('--goal') || (typeof specFile?.goalId === 'string' ? specFile.goalId.trim() : undefined) || (typeof specFile?.goal_id === 'string' ? specFile.goal_id.trim() : undefined);
    const milestoneId = flagVal('--milestone') || (typeof specFile?.milestoneId === 'string' ? specFile.milestoneId.trim() : undefined) || (typeof specFile?.milestone_id === 'string' ? specFile.milestone_id.trim() : undefined);

    this.activePipeline = pipeline;
    // the dashboard polls ~/.santawork/pipelines/<pipelineId>.json (one file per pipeline, so concurrent swarms
    // never overwrite each other); written atomically, at most every 200ms (workers stream many chunks)
    const repoRoot = await this.supervisor.mainRepositoryRoot();
    let repositoryRoot: string | undefined;
    try { repositoryRoot = canonicalRepositoryRoot(process.cwd()); }
    catch { console.warn('🎅 launch repository identity unavailable; this pipeline cannot be resumed unless its persisted cwd resolves to a repository'); }
    const persist = createPipelinePersister({ cwd: repoRoot, sessionId: parentSessionId() || null, harness: pipeline.launchHarness,
      repositoryRoot, launchOrigin: inlineTask ? 'inline' : 'spec' }, undefined, pipelineRetentionDays * 86400000);
    const linkGoalPipeline = async (): Promise<string> => {
      if (!goalId) return '';
      try {
        const { requestGoalApi } = await import('./services/goalClient');
        const res = await requestGoalApi('POST', 'link-pipeline', {
          body: { goal_id: goalId, pipeline_id: pipeline.pipelineId, ...(milestoneId ? { milestone_id: milestoneId } : {}) },
          timeoutMs: 2500,
        });
        if (res.status === 200) return `\nGoal:     linked ${goalId}${milestoneId ? `/${milestoneId}` : ''}`;
        return `\nGoal:     ⚠️ link failed (HTTP ${res.status})`;
      } catch {
        return `\nGoal:     ⚠️ link skipped (dashboard unreachable)`;
      }
    };

    if (!foreground) {
      // Launch-and-return: spawn ourselves as a detached runner and hand the caller a receipt instead of
      // blocking the boss's shell for the whole pipeline (it once waited 6h10m on one swarm). The initial
      // state file is written HERE so /santaclaude:status already knows the pipeline; the child re-parses
      // the same request with --foreground, preserving our pipeline AND inline task ids.
      // The short-lived launcher necessarily sees --task in argv; never forward it to a long-lived runner.
      persist(pipeline, true);
      if (persist.error) return `🎅 cannot write pipeline state (${persist.error}) — not launching blind`;
      const { spawn } = require('child_process');
      fs.mkdirSync(runsDir(), { recursive: true });
      const out = fs.openSync(runLogPath(pipeline.pipelineId), 'a');
      let inputFile: string | undefined;
      let child: import('child_process').ChildProcess | undefined;
      let signalAfterConsumption: NodeJS.Signals | undefined;
      const signalWarning = (signal: NodeJS.Signals) => `⚠️ launcher received ${signal} after the runner took its input — the pipeline IS running; stop it with ${santaCommand()} cancel ${pipeline.pipelineId} --reason "..."`;
      try {
        inputFile = inlineTask ? writeRunnerInput({ args, tasks: rawTasks }) : undefined;
        const runnerArgs = inputFile ? ['--runner-input', inputFile] : args;
        child = spawn(process.execPath, [__filename, 'run', ...runnerArgs, '--foreground', '--pipeline-id', pipeline.pipelineId],
          { detached: true, stdio: ['ignore', out, out], env: { ...childEnv(), SANTA_HARNESS: pipeline.launchHarness } });
        // Attach ownership/signal handlers immediately; OS spawn alone is not a consumption ACK.
        if (inputFile) signalAfterConsumption = await waitForRunnerInput(child!, inputFile,
          signal => process.stdout.write(`${signalWarning(signal)}\n`));
        else await new Promise<void>((resolve, reject) => { child!.once('spawn', resolve); child!.once('error', reject); });
        child!.unref();
      } catch (error: any) {
        if (inputFile) {
          try { fs.rmSync(inputFile, { force: true }); }
          catch (cleanup: any) { error.message += `; input cleanup retry failed (${cleanup.code})`; }
        }
        child?.unref(); // a delayed child must reject the now-missing handoff, never run tasks
        pipeline.status = 'failed';
        for (const task of pipeline.tasks) { task.status = 'failed'; task.liveLog.push(`❌ ${error.message}`); }
        persist(pipeline, true);
        process.exitCode = error instanceof RunnerInputSignalError ? error.exitCode : 1;
        return `🎅 launch failed: ${error.message}\nLog: ${runLogPath(pipeline.pipelineId)}`;
      } finally { fs.closeSync(out); }
      const goalLinkLine = await linkGoalPipeline();
      const cli = santaCommand();
      return `🎅 Swarm launched in the background (this command does not wait for it).
Pipeline: ${pipeline.name} [${pipeline.pipelineId}] — ${pipeline.tasks.length} task(s)${resumedFrom ? `\nResumed from: ${resumedFrom}` : ''}${goalLinkLine}
Runner:   pid ${child!.pid} (detached — survives this session)
Log:      ${runLogPath(pipeline.pipelineId)}
Commands (wait blocks; status is a snapshot):
  ${cli} wait ${pipeline.pipelineId}
  ${cli} status` +
        (signalAfterConsumption ? `\n${signalWarning(signalAfterConsumption)}` : '');
    }
    const { installRunnerSignalHandlers, runnerShutdown, onRunnerShutdown } = require('./supervisor/childRegistry') as typeof import('./supervisor/childRegistry');
    installRunnerSignalHandlers();
    const runner = new DAGPipelineRunner(this.supervisor, parallel);
    persist(pipeline, true);
    if (!givenPipelineId && goalId) await linkGoalPipeline();
    void pruneRunFiles(runsRetentionDays, [pipeline.pipelineId, ...(pipeline.resumedFrom ? [pipeline.resumedFrom] : [])]);
    // killed or crashed mid-run: don't leave the dashboard showing a pipeline that runs forever
    const onExit = () => {
      if (pipeline.status !== 'running' && pipeline.status !== 'idle') return;
      pipeline.status = 'failed';
      for (const t of pipeline.tasks) {
        if (t.status === 'completed' || t.status === 'failed') continue;
        t.status = 'failed';
        const shutdown = runnerShutdown();
        t.liveLog.push(shutdown
          ? `❌ Aborted: runner received ${shutdown.signal} at ${shutdown.at} (runner pid ${process.pid})`
          : '❌ Aborted: swarm runner exited');
      }
      persist(pipeline, true);
    };
    process.once('exit', onExit);
    const unsubscribeShutdown = onRunnerShutdown(onExit);
    const ok = await runner.executePipeline(pipeline, repoRoot, (p, terminal) => persist(p, terminal || !!runnerShutdown()));
    unsubscribeShutdown();
    if (runner.operatorCancelled) process.exitCode = 1;
    process.removeListener('exit', onExit);
    if (persist.error) persist(pipeline, true);
    // turn state is per pipeline: useless once it ends (any pool: ticks may have moved a relay elsewhere)
    for (const m of ['fast', 'pinned'] as const) this.supervisor.router.reset(m, pipeline.pipelineId);
    return MissionControlUI.renderDashboard(pipeline) + `\n\nResult: ${ok ? '✅ all tasks passed' : '❌ some tasks failed'}` +
      (persist.error ? `\n⚠️ dashboard state not saved: ${persist.error}` : '');
  }
}

/** Rebuild a dashboard-renderable pipeline from a persisted snapshot (supervisor/pipelineState.ts). */
function pipelineFromSnapshot(snap: PipelineDoc & { runner_gone?: boolean }): SwarmPipeline {
  const modelBadge = (t: NonNullable<PipelineDoc['tasks']>[number]): ModelBadge | undefined => {
    if (!t.model) return undefined;
    const [provider, ...name] = t.model.split('/');
    const effort = t.effort;
    return { provider, model: name.join('/') || '?', backend: t.backend === 'direct' ? 'direct' : '9router',
      effort: isPoolEffort(effort) || effort === 'minimal' || effort === 'xhigh' || effort === 'max' ? effort : 'low' };
  };
  return {
    pipelineId: String(snap.pipelineId || 'unknown'),
    resumedFrom: snap.resumedFrom,
    launchHarness: snap.launch_harness || undefined,
    name: String(snap.name || snap.pipelineId || 'unknown'),
    status: (snap.runner_gone ? 'runner gone' : String(snap.status || 'unknown')) as SwarmPipeline['status'],
    activeModelPool: [],
    roundRobinIndex: 0,
    tasks: (Array.isArray(snap.tasks) ? snap.tasks : []).map(t => ({
      id: String(t.id || '?'),
      title: String(t.title || t.id || '?'),
      type: t.type === 'script_only' ? ('script_only' as const) : ('llm_worker' as const),
      scope: t.scope || [], dependsOn: t.depends_on || [],
      workerCli: t.cli && t.cli !== 'script' ? t.cli : undefined,
      attempts: t.attempts, startedAt: t.started_at ?? undefined,
      mode: t.task_mode ?? undefined, requestedMode: t.requested_mode, modeReason: t.mode_reason ?? undefined,
      poolRemap: t.pool_remap ?? undefined, pinnedCard: t.pinned_card ?? undefined, pinnedJob: t.pinned_job ?? undefined,
      jevLine: t.jev_line ?? undefined, jevMeta: t.jev_meta ?? undefined, effort: t.effort ?? undefined,
      status: String(t.status || 'pending') as WorkerTask['status'],
      liveLog: Array.isArray(t.live_log) ? t.live_log.map(String) : [],
      durationMs: t.duration_ms || undefined,
      worktreeDir: t.worktree,
      modelBadge: modelBadge(t),
    })),
  };
}

// Single instance used by the CLI / hook entrypoints below (lazy so read-only commands like `wait` never touch ~/.santawork)
let _modInstance: SantaClaudeMod | null = null;
const getModInstance = () => (_modInstance ??= new SantaClaudeMod());

// CLI / Hook Invocation Entrypoint
const CODE_INDEX_USAGE = 'usage: code-index <search|symbols|refs|deps|read|status|projects|def|lsp-refs|hover|lsp-status> [--project <id>] [--worktree <id>] ... (flag > SANTA_CODE_INDEX_PROJECT/WORKTREE env > host identity > cwd)';

/** Parse the read-only code-index commands without passing unchecked flags to the server. */
function codeIndexCommand(argv: string[]): { tool: string; args: Record<string, unknown>; timeoutMs: number; projectId?: string; worktreeId?: string } | null {
  const [command, ...rest] = argv;
  const names: Record<string, string> = { search: 'search_code', symbols: 'search_symbols', refs: 'references',
                                           deps: 'dependencies', read: 'read_source', status: 'index_status',
                                           projects: 'list_projects', def: 'lsp_definition', 'lsp-refs': 'lsp_references',
                                           hover: 'lsp_hover', 'lsp-status': 'lsp_status' };
  const tool = names[command];
  if (!tool) return null;
  const positional: string[] = [];
  const options: Record<string, unknown> = {};
  const selectors: Record<string, string> = {};
  const allowed: Record<string, string[]> = { search: ['mode', 'limit'], symbols: ['kind', 'fuzzy', 'limit'],
    refs: ['edge-kind', 'resolution', 'limit'], deps: ['depth', 'limit'], read: ['generation', 'file-sha256'],
    status: [], projects: [], def: [], 'lsp-refs': [], hover: [], 'lsp-status': [] };
  for (let i = 0; i < rest.length; i++) {
    const arg = rest[i];
    if (arg === '--project' || arg === '--worktree') {
      const key = arg === '--project' ? 'projectId' : 'worktreeId';
      const value = rest[++i];
      if (Object.hasOwn(selectors, key) || !value || value.startsWith('--')) return null;
      selectors[key] = value;
      continue;
    }
    if (!arg.startsWith('--')) { positional.push(arg); continue; }
    const name = arg.slice(2);
    if (!allowed[command].includes(name) || Object.hasOwn(options, name)) return null;
    if (name === 'fuzzy') { options.fuzzy = true; continue; }
    const value = rest[++i];
    if (!value || value.startsWith('--')) return null;
    if (name === 'limit' || name === 'depth') {
      if (!/^[1-9]\d*$/.test(value)) return null;
      options[name] = Number(value);
      if (!Number.isSafeInteger(options[name])) return null;
    } else options[name] = value;
  }
  const counts: Record<string, number> = { search: 1, symbols: 1, refs: 1, deps: 1, read: 3, status: 0, projects: 0,
                                          def: 3, 'lsp-refs': 3, hover: 3, 'lsp-status': 0 };
  if (positional.length !== counts[command] || positional.some(p => p.startsWith('--'))) return null;
  if (options.mode && !['auto', 'structural', 'semantic', 'hybrid'].includes(String(options.mode))) return null;
  if (options.depth && Number(options.depth) > 3) return null;
  if (options.resolution && !['exact', 'candidate', 'unresolved'].includes(String(options.resolution))) return null;
  if (options['edge-kind'] && !['call', 'import'].includes(String(options['edge-kind']))) return null;
  const args: Record<string, unknown> = {};
  if (command === 'search') args.query = positional[0];
  if (command === 'symbols') args.name = positional[0];
  if (command === 'refs') args.target = positional[0];
  if (command === 'deps' || command === 'read') args.path = positional[0];
  if (command === 'def' || command === 'lsp-refs' || command === 'hover') {
    const [file, line, col] = positional;
    if (!/^[1-9]\d*$/.test(line) || !/^\d+$/.test(col) ||
        !Number.isSafeInteger(Number(line)) || !Number.isSafeInteger(Number(col))) return null;
    args.path = file; args.line = Number(line); args.col_utf16 = Number(col);
  }
  if (command === 'read') {
    const [start, end] = positional.slice(1);
    if (![start, end].every(s => /^[1-9]\d*$/.test(s) && Number.isSafeInteger(Number(s))) || Number(start) > Number(end)) return null;
    args.start_line = Number(start); args.end_line = Number(end);
  }
  for (const [key, value] of Object.entries(options)) args[key.replace(/-/g, '_')] = value;
  const timeoutMs: Record<string, number> = { def: LSP_ATTEMPT_TIMEOUT_MS, 'lsp-refs': LSP_ATTEMPT_TIMEOUT_MS,
                                              hover: LSP_ATTEMPT_TIMEOUT_MS, 'lsp-status': LSP_ATTEMPT_TIMEOUT_MS };
  return { tool, args, timeoutMs: timeoutMs[command] ?? 10000, ...selectors };
}

// The lsp_* client budget, in ONE place. The server adapter guarantees an answer - a result or a
// clean {ready:false, retry_after_s} - within WALL_TIMEOUT_S = 35s (services/code-index/app/
// lsp_adapter.py: backend work stops at 30s, the last 5s are cleanup reserve). One attempt here
// gets the wall plus margin; the whole command (first attempt + one retry after a not-ready
// answer) is bounded by two attempts plus the capped retry wait.
const LSP_SERVER_WALL_MS = 35000;
const LSP_ATTEMPT_TIMEOUT_MS = LSP_SERVER_WALL_MS + 5000;
const LSP_MAX_RETRY_WAIT_MS = 10000;
const LSP_TOTAL_BUDGET_MS = 2 * LSP_ATTEMPT_TIMEOUT_MS + LSP_MAX_RETRY_WAIT_MS;
const LSP_RETRYABLE_TOOLS = new Set(['lsp_definition', 'lsp_references', 'lsp_hover']);

/** Parse a tool result's {ready:false, retry_after_s} answer, or null for any other result. */
function lspNotReadyRetryMs(text: string): number | null {
  try {
    const body = JSON.parse(text);
    if (!body || body.ready !== false) return null;
    const s = Number(body.retry_after_s);
    return Math.min(Number.isFinite(s) && s >= 0 ? s * 1000 : 2000, LSP_MAX_RETRY_WAIT_MS);
  } catch { return null; }
}

/**
 * Who a hook event belongs to, as the dashboard keys it (session_id + agent_id).
 * - boss: agent_id = first 8 chars of its session
 * - Agent-tool subagent: "<boss8>:<subagent id 8>" (Claude Code sets agent_id/agent_type inside subagents)
 * - swarm worker: its own `claude --print` session, reported under the boss that launched it as "<boss8>:w-<task>"
 */
function hookIdentity(hook: any): { sessionId: string; agentId: string; role: string } {
  return computeHookIdentity({ harness: 'claude', rawSessionId: hook.session_id || process.env.CLAUDE_SESSION_ID,
    subagentId: hook.agent_id, subagentType: hook.agent_type });
}

/** Read the hook's JSON stdin; resolves {} if nothing arrives within timeoutMs (e.g. run by hand from a TTY). */
function readStdinJson(timeoutMs: number): Promise<any> {
  return new Promise(resolve => {
    if (process.stdin.isTTY) return resolve({});
    let raw = '';
    const done = () => { try { resolve(raw ? JSON.parse(raw) : {}); } catch { resolve({}); } };
    const t = setTimeout(done, timeoutMs);
    process.stdin.setEncoding('utf8');
    process.stdin.on('data', (c: string) => { raw += c; });
    process.stdin.on('end', () => { clearTimeout(t); done(); });
  });
}

if (require.main === module) {
  const action = process.argv[2] || 'status';
  if (action !== 'prompt-submit') process.stdout.on('error', (err: NodeJS.ErrnoException) => {
    if (err.code === 'EPIPE') process.exit(0);
    throw err;
  });
  if (action === 'run' && !process.env.SANTA_NO_DELEGATE) {
    const newer = newerInstalledEntry(__dirname);
    if (newer) {
      console.error(`🎅 [SantaClaude] this session runs a stale plugin copy (${path.resolve(__dirname, '..')}); delegating to ${newer}`);
      const r = require('child_process').spawnSync(process.execPath, [newer, ...process.argv.slice(2)], {
        stdio: 'inherit', env: { ...childEnv(), SANTA_NO_DELEGATE: '1' },
      });
      if (!r.error) process.exit(r.status ?? 1);
      console.error(`🎅 [SantaClaude] could not start ${newer} (${r.error.message}); running this copy instead`);
    }
  }
  if (action === 'msg') {
    // Keep ordinary commands cold: msg is the only action that loads its HTTP client.
    void import('./services/agentMail').then(({ runAgentMail }) => runAgentMail(process.argv.slice(3)))
      .then(code => { process.exitCode = code; })
      .catch(() => { process.exitCode = 1; });
  } else if (action === 'goal') {
    // Lazy-loaded so ordinary hooks/run/wait never pay HTTP client import cost.
    void import('./services/goalClient').then(({ runGoalCli }) => runGoalCli(process.argv.slice(3)))
      .then(code => { process.exitCode = code; })
      .catch(err => { console.error(err instanceof Error ? err.message : String(err)); process.exitCode = 1; });
  } else if (action === 'mesh') {
    void import('./services/meshClient').then(({ runMeshCli }) => runMeshCli(process.argv.slice(3)))
      .then(code => { process.exitCode = code; })
      .catch(err => { console.error(err instanceof Error ? err.message : String(err)); process.exitCode = 1; });
  } else if (action === 'mod-config') {
    process.exitCode = runModConfigCli(process.argv.slice(3));
  } else if (action === 'session-start') {
    // Ensure Dashboard is running
    try {
      const conn = resolveAppConnection();
      const base = conn.serverUrl;
      const mod = base.startsWith('https:') ? require('https') : require('http');
      const req = mod.get(`${base}/api/status`, { timeout: 800 }, () => {});
      req.on('error', () => {
        if (!conn.enabled) return;
        const { spawn } = require('child_process');
        const dashPath = path.resolve(SANTA_ROOT, 'dashboard', 'server.py');
        const child = spawn('python3', [dashPath], { detached: true, stdio: 'ignore', env: daemonEnv() });
        child.unref();
      });
    } catch {}

    // Automatic sync is opt-in (auto_sync_skills: true): an emptied Central Skill Resolver stays empty.
    const syncPromise = readSantaConfig().auto_sync_skills === true
      ? new AutoSkillLearner().syncDiscoveredSkills().catch(() => null) : null;

    // Register the current project with the built-in Code Index watcher.
    try {
      const scriptPath = path.resolve(SANTA_ROOT, 'scripts', 'ensure-project-watcher.py');
      if (fs.existsSync(scriptPath)) {
        const { spawn } = require('child_process');
        const child = spawn('python3', [scriptPath, '--path', process.cwd()], {
          detached: true,
          stdio: 'ignore',
          env: { ...daemonEnv(), SANTAWORK_AUTH_TOKEN: process.env.SANTAWORK_AUTH_TOKEN },
        });
        child.unref();
      }
    } catch {}

    // Daily-numbered session title ("<n>:<title>"); stdin = SessionStart payload. Never delay startup > 1.2s.
    readStdinJson(500).then(async payload => {
      const [title, syncRes] = await Promise.all([
        Promise.race([titleForSessionStart(payload), new Promise<null>(r => setTimeout(() => r(null), 1200))]),
        Promise.race([syncPromise, new Promise<null>(r => setTimeout(() => r(null), 1200))]),
      ]);
      const syncLine = syncRes && (syncRes.synced.length || syncRes.failed.length || syncRes.removed.length)
        ? formatSyncResult(syncRes)
        : '';
      const settlements: ReportSettlement[] = [];
      const report = canReportPipeline() && (!payload.role || payload.role === 'boss')
        ? sessionPipelineReport(payload.cwd || process.cwd(), settlements) : '';
      const context = [syncLine, report].filter(Boolean).join('\n\n');
      const output = title ? JSON.stringify({ hookSpecificOutput: {
        hookEventName: 'SessionStart', sessionTitle: title, ...(context ? { additionalContext: context } : {}),
      } }) : context;
      if (output) process.stdout.write(`${output}\n`, err => settlements.forEach(settle => settle(!err)));
    });
  } else if (action === 'code-index') {
    const command = codeIndexCommand(process.argv.slice(3));
    if (!command) { console.error(CODE_INDEX_USAGE); process.exit(2); }
    const cwdTarget = codeIndexTarget(process.cwd());
    const envTarget: CodeIndexTarget | null = process.env.SANTA_CODE_INDEX_URL && process.env.SANTA_CODE_INDEX_PROJECT && process.env.SANTA_CODE_INDEX_WORKTREE
      ? { serverUrl: process.env.SANTA_CODE_INDEX_URL, projectId: process.env.SANTA_CODE_INDEX_PROJECT,
          worktreeId: process.env.SANTA_CODE_INDEX_WORKTREE }
      : null;
    const baseTarget = envTarget || cwdTarget;
    if (!baseTarget) { console.error('code-index: this project has no code-index watcher; run /santaclaude:index'); process.exit(1); }
    const hostWorktreeId = hostCodeIndexWorktreeId();
    const projectId = command.projectId || envTarget?.projectId || baseTarget.projectId;
    const worktreeId = command.worktreeId || envTarget?.worktreeId || hostWorktreeId || (command.projectId ? 'main' : baseTarget.worktreeId);
    if (!projectId || !worktreeId) { console.error('code-index: project and worktree ids are required'); process.exit(1); }
    if (projectId.startsWith('task_')) { console.error(`code-index: project id ${projectId} is not allowed (task_* worktrees are never indexed)`); process.exit(1); }
    if (worktreeId.startsWith('task_')) { console.error(`code-index: worktree id ${worktreeId} is not allowed (task_* worktrees are never indexed)`); process.exit(1); }
    const target: CodeIndexTarget = { ...baseTarget, projectId, worktreeId };
    const args = command.tool === 'list_projects' ? command.args
      : { project_id: target.projectId, worktree_id: target.worktreeId, ...command.args };
    (async () => {
      const token = codeIndexQueryToken();
      if (command.projectId || command.worktreeId) {
        const listed = await codeIndexCall(target.serverUrl, token, 'list_projects', {}, 10000);
        if (!listed.ok) { console.error(listed.text); process.exitCode = 1; return; }
        let projects: any[];
        try { projects = JSON.parse(listed.text); }
        catch { console.error('code-index: server returned an invalid project list'); process.exitCode = 1; return; }
        if (!Array.isArray(projects)) { console.error('code-index: server returned an invalid project list'); process.exitCode = 1; return; }
        const knownIds = [...new Set(projects.filter(p => typeof p?.project_id === 'string').map(p => p.project_id))];
        if (!projects.some(p => p?.project_id === projectId && p?.worktree_id === worktreeId)) {
          console.error(`code-index: unknown project/worktree ${projectId}/${worktreeId}; known projects: ${knownIds.join(', ') || '(none)'}`);
          process.exitCode = 1; return;
        }
      }
      const deadline = Date.now() + (LSP_RETRYABLE_TOOLS.has(command.tool) ? LSP_TOTAL_BUDGET_MS : command.timeoutMs);
      let res = await codeIndexCall(target.serverUrl, token, command.tool, args, command.timeoutMs);
      // A cold backend answers {ready:false, retry_after_s} inside its budget instead of making
      // us time out blind: wait as told and retry exactly once (the first attempt already paged
      // in the toolchain), then report warm-up plainly rather than fake an empty result.
      const retryMs = res.ok && LSP_RETRYABLE_TOOLS.has(command.tool) ? lspNotReadyRetryMs(res.text) : null;
      if (retryMs !== null) {
        if (Date.now() + retryMs + 1000 <= deadline) {
          await new Promise(r => setTimeout(r, retryMs));
          res = await codeIndexCall(target.serverUrl, token, command.tool, args,
                                    Math.max(1000, Math.min(command.timeoutMs, deadline - Date.now())));
        }
        if (res.ok && lspNotReadyRetryMs(res.text) !== null) {
          console.error('code-index: LSP still warming up; try again in a few seconds');
          process.exitCode = 1;
          return;
        }
      }
      if (!res.ok) { console.error(res.text); process.exitCode = 1; }
      else console.log(res.text);
    })();
  } else if (action === 'scan') {
    void import('./memory/scan').then(async ({ scan }) => { process.exitCode = await scan(process.argv.slice(3)); });
  } else if (action === 'remember') {
    // Placement/approval decided server-side; superseding waits for an indexed replacement.
    const { text, kind, important, supersedes } = parseRememberArgs(process.argv.slice(3));
    if (!text || supersedes.some(id => !MEMORY_ID.test(id))) {
      console.error('usage: remember [--important] [--kind fact|preference|decision] [--supersedes <mem_id>[,<mem_id>...]] <text>'); process.exit(2);
    }
    const mem = memoryContext(), bridge = new SantaServicesBridge();
    bridge.remember({ text, kind, project: mem.project, origin: mem.origin, role: mem.role, important,
                      session_id: parentSessionId() || undefined })
      .then(async res => {
        // The Knowledge Gate decides: rejected and merged are answers, not errors.
        if (res?.status === 'rejected') console.log(`🚫 not saved (Knowledge Gate): ${res.reason}`);
        else if (res?.status === 'merged') console.log(`↪ already proposed and waiting for review: merged into ${res.merged_into}`);
        else if (!res?.mem_id || res.error || res.detail) {
          console.error(`❌ memory not saved: ${JSON.stringify(res).slice(0, 200)}`); process.exitCode = 1;
        } else {
          const pid = res.gate_shadow?.proposal_id;
          const held = res.status === 'pending' && pid ? ` — held for review (${res.gate_shadow?.decision || 'no rule decided'}); `
            + `approve: /santaclaude:review approve ${pid}` : '';
          console.log(`🧠 saved ${res.mem_id} → ${res.scope === 'shared' ? 'shared' : res.project} (${res.status})${held}`);
          if (res.status === 'approved' || res.status === 'pending') await listConflicts(bridge, text, mem.project, res.mem_id);
        }
        await supersedeAfterSave(bridge, res, supersedes);
      });
  } else if (action === 'review') {
    // review                         -> what waits for the boss
    // review approve|reject <kp_id> [note...]
    const [verb, id, ...noteWords] = process.argv.slice(3);
    const bridge = new SantaServicesBridge();
    (async () => {
      let items: any[];
      if (verb === 'approve' || verb === 'reject') {
        if (!id || !/^kp_[0-9a-f]{16}$/.test(id)) { console.error('usage: review approve|reject <kp_id> [note]'); process.exit(2); }
        const q = await bridge.knowledgeQueue(200);
        if (q.status !== 200 || !Array.isArray(q.body?.items)) {
          console.error(`❌ queue unavailable (HTTP ${q.status || 'n/a'})`); process.exitCode = 1; return;
        }
        items = q.body.items;
        const item = items.find(i => i.proposal_id === id);
        if (!item) { console.error(`❌ ${id} is not in the first 200 queued items; nothing recorded`); process.exitCode = 1; return; }
        if (item.target === 'skill') {
          let held: string;
          try { held = heldSkillPath(item, verb === 'approve'); }
          catch (e: any) { console.error(`❌ ${id} invalid held folder: ${e.message}; nothing recorded`); process.exitCode = 1; return; }
          if (verb === 'approve') {
            try {
              const file = path.join(held, 'SKILL.md');
              if (!fs.statSync(file).isFile() || fs.lstatSync(file).isSymbolicLink()) throw new Error('SKILL.md missing or symlinked');
              const md = fs.readFileSync(file, 'utf8');
              const { companions, skipped } = readSkillFolder(held);
              if (skipped.length) throw new Error(`held folder contains skipped files: ${skipped.map(s => s.path).join(', ')}`);
              if (folderDigest(md, companions) !== item.folder_digest) throw new Error('folder digest mismatch');
              const res = await bridge.learnSkill(item.skill_id, item.skill_id, md, companions);
              if (res?.status !== 'ok' || res.companion_count !== companions.length) {
                throw new Error(res?.error || res?.message || `resolver kept ${res?.companion_count ?? 0}/${companions.length} helper files`);
              }
            } catch (e: any) {
              console.error(`❌ ${id} skill not approved: ${e.message}; nothing recorded`); process.exitCode = 1; return;
            }
          }
          const r = await bridge.knowledgeReview(id, verb, noteWords.join(' ') || undefined);
          if (r.status !== 200 || r.body?.status !== (verb === 'approve' ? 'approved' : 'rejected') || r.body?.target !== 'skill') {
            console.error(`❌ ${id} ${verb} review failed (HTTP ${r.status || 'n/a'}): ${r.body?.detail || JSON.stringify(r.body).slice(0, 200)}${verb === 'approve' ? '; uploaded but not recorded; rerunning approve is safe' : '; held copy retained'}`);
            process.exitCode = 1; return;
          }
          try { fs.rmSync(held, { recursive: true, force: true }); }
          catch (e: any) {
            console.error(`❌ ${id} ${verb} recorded, but held copy not deleted at ${held}: ${e.message}`);
            process.exitCode = 1; return;
          }
          console.log(`✅ ${verb === 'approve' ? 'approved' : 'rejected'} ${id}: ${r.body.status} (${item.skill_id})`);
          return;
        }
        const r = await bridge.knowledgeReview(id, verb, noteWords.join(' ') || undefined);
        const accepted = verb === 'approve' ? ['approved', 'updated', 'deleted'].includes(r.body?.status) : r.body?.status === 'rejected';
        if (r.status !== 200 || !accepted) { console.error(`❌ ${verb} failed (HTTP ${r.status || 'n/a'}): ${r.body?.detail || JSON.stringify(r.body).slice(0, 200)}`); process.exitCode = 1; return; }
        console.log(`✅ ${verb === 'approve' ? 'approved' : 'rejected'} ${id}: ${r.body.status}${r.body.mem_id ? ` (${r.body.mem_id})` : ''}`);
        await supersedeAfterReview(bridge, id, verb, r.body);
        return;
      }
      const q = await bridge.knowledgeQueue();
      if (q.status !== 200 || !Array.isArray(q.body?.items)) { console.error(`❌ queue unavailable (HTTP ${q.status || 'n/a'})`); process.exitCode = 1; return; }
      items = q.body.items;
      if (!items.length) { console.log('📭 Knowledge queue is empty'); return; }
      console.log(`📬 Knowledge queue: ${items.length} item(s)`);
      for (const i of items) {
        if (i.target === 'skill') {
          console.log(`\n${i.proposal_id}  ${i.op} skill/${i.kind} · ${i.actor} · ${i.skill_id} (${i.change})`);
          console.log(`  ${Array.isArray(i.companions) ? i.companions.length : 0} companion(s) · held: ${i.source_path}`);
          console.log(`  why: ${i.reason || i.why || ''}`);
          continue;
        }
        const extra = [i.tags?.length ? `tags: ${i.tags.join(', ')}` : '', i.corroborations ? `+${i.corroborations} corroborations` : '']
          .filter(Boolean).join(' · ');
        console.log(`\n${i.proposal_id}  ${i.op} ${i.target}/${i.kind} · ${i.actor} · ${i.scope || ''} ${i.project || ''}`);
        console.log(`  "${i.text}"`);
        console.log(`  why: ${i.why}${extra ? `\n  ${extra}` : ''}`);
      }
      console.log('\napprove: /santaclaude:review approve <id> · reject: /santaclaude:review reject <id> [reason]');
    })();
  } else if (action === 'forget') {
    // forget <mem_id...> — admin hard-delete; the gateway rejects non-admin tokens (403)
    const ids = process.argv.slice(3).map(s => s.trim()).filter(Boolean);
    if (!ids.length || ids.some(id => !MEMORY_ID.test(id))) {
      console.error('usage: forget <mem_id> [mem_id...]'); process.exit(2);
    }
    (async () => {
      const bridge = new SantaServicesBridge();
      let failed = 0;
      for (const id of ids) {
        const { status, body } = await bridge.forgetMemory(id);
        if (status === 200) console.log(`🗑️ deleted ${id}`);
        else if (status === 202) console.log(`🗑️ deleted ${id} (vector index purge pending)`);
        else {
          failed++;
          const why = status === 403 ? 'admin key required' : status === 404 ? 'not found'
            : status === 401 ? 'missing/invalid token' : JSON.stringify(body).slice(0, 200);
          console.error(`❌ ${id} not deleted (HTTP ${status || 'n/a'}): ${why}`);
        }
      }
      process.exit(failed ? 1 : 0);
    })();
  } else if (action === 'skill-sync') {
    // Stop hook: catch SKILL.md files created/edited during the turn (by any tool or by hand)
    new AutoSkillLearner().syncDiscoveredSkills()
      .then(res => { if (res.synced.length > 0 || res.failed.length > 0 || res.removed.length > 0) console.log(formatSyncResult(res)); })
      .catch(() => {});
  } else if (action === 'tool-event') {
    const isPost = process.argv[3] === 'post';
    // Claude Code delivers hook payload as JSON on stdin; env vars are a legacy fallback.
    let raw = '';
    process.stdin.setEncoding('utf8');
    process.stdin.on('data', (c: string) => { raw += c; });
    process.stdin.on('end', () => {
      let hook: any = {};
      try { hook = raw ? JSON.parse(raw) : {}; } catch {}
      const eventType = hook.hook_event_name || (isPost ? 'PostToolUse' : 'PreToolUse');
      const toolName = hook.tool_name || process.env.CLAUDE_TOOL_NAME || 'unknown';
      const inp = hook.tool_input ?? process.env.CLAUDE_TOOL_INPUT ?? '';
      const out = hook.tool_response ?? process.env.CLAUDE_TOOL_OUTPUT ?? '';
      const { sessionId, agentId, role } = hookIdentity(hook);
      void postDashboardJson('/api/events', buildRedactedEventPayload({
        eventType, harness: detectHarness(process.env), sessionId, agentId, role, cwd: hook.cwd,
        toolName, toolInput: inp, toolOutput: isPost ? out : '',
      }), { timeoutMs: 500 });

      // Knowledge Gate: a Bash `remember` that saved a memory was made by this actor (shadow attestation)
      const att = isPost ? attestationForToolCall(hook, role, agentId, sessionId) : null;
      if (att) new SantaServicesBridge().attest(att).catch(() => {});
    });
  } else if (action === 'agent-end') {
    // SessionEnd (boss or swarm worker exits) / SubagentStop: tell the dashboard so live views drop the agent now.
    readStdinJson(500).then(hook => {
      const { sessionId, agentId } = hookIdentity(hook);
      return postAgentEnd(sessionId, agentId, hook.reason || hook.hook_event_name || 'end', { timeoutMs: 800 });
    }).then(() => process.exit(0));
  } else if (action === 'first-turn') {
    const [, , , operation, harness, sessionId] = process.argv;
    if (operation === 'capabilities') {
      if (!promptCapabilities(require('./harness/harnessRuntime'))) process.exit(1);
      fs.writeSync(1, 'fenced-prompt-v2\n');
      process.exit(0);
    }
    const token = fs.readFileSync(0, 'utf8');
    if (!sessionId || !harness || !/^[a-f0-9-]{32,36}$/.test(token)) process.exit(2);
    const opts = { publisherPid: process.ppid };
    if (operation === 'publish') process.exit(publishFirstTurn(harness, sessionId, token, opts) ? 0 : 1);
    if (operation === 'renew') process.exit(renewFirstTurn(harness, sessionId, token) ? 0 : 1);
    if (operation === 'complete') process.exit(completeFirstTurn(harness, sessionId, token, opts) ? 0 : 1);
    if (operation === 'release') process.exit(releaseFirstTurn(harness, sessionId, token, opts) ? 0 : 1);
    process.exit(2);
  } else if (action === 'prompt-submit') {
    console.log = console.info = console.debug = console.error;
    // UserPromptSubmit hook: stdin = {session_id, prompt, cwd,...}; stdout is ADDED as context.
    let inputData = '';
    process.stdin.setEncoding('utf8');
    process.stdin.on('data', chunk => inputData += chunk);
    process.stdin.on('end', async () => {
      let payload: any = {};
      try { payload = JSON.parse(inputData || '{}'); } catch { /* ignore */ }
      // Opt-in keeps running sessions with the old hooks snapshot entirely legacy. Never spool prompt text.
      if (process.argv[3] === 'lifecycle' && process.env.SANTA_BUS !== '0' && payload?.session_id) {
        const root = path.join(santaworkHome(), 'agent-bus');
        try {
          if (JSON.parse(fs.readFileSync(path.join(root, 'client.json'), 'utf8')).enabled === true) {
            const parent = process.env.SANTA_HOOK_PPID || '';
            const ppid = /^\d+$/.test(parent) ? Number(parent) : NaN;
            fs.appendFileSync(path.join(root, 'spool.jsonl'), JSON.stringify({
              hook_event_name: 'UserPromptSubmit', session_id: String(payload.session_id),
              santa: { v: 2, ts: Date.now(), ...(Number.isSafeInteger(ppid) && ppid > 1 ? { ppid } : {}) },
            }) + '\n');
          }
        } catch { /* Optional local lifecycle publication must not block a prompt. */ }
      }
      const prompt = typeof payload?.prompt === 'string' ? payload.prompt : '';
      const structured = payload?.harness === 'maki' || process.argv.includes('--structured') || process.env.SANTA_STRUCTURED_PROMPT_SUBMIT === '1';
      const isDashboardChat = process.env.SANTA_DASHBOARD_CHAT === '1';
      const owner = isDashboardChat && payload?.harness === 'maki'
        && typeof payload.firstTurnToken === 'string' && /^[a-f0-9]{32}$/.test(payload.firstTurnToken)
        ? payload.firstTurnToken : undefined;
      function formatOutput(additionalContext: string, title?: string | null, hasMail = false, firstTurn = false) {
        return structured || title || hasMail
          ? JSON.stringify({ firstTurnToken: owner && (firstTurn ? owner : null), hookSpecificOutput: { hookEventName: 'UserPromptSubmit',
              ...(title && !structured ? { sessionTitle: title } : {}),
              ...(structured || additionalContext ? { additionalContext } : {}) } })
          : additionalContext;
      }
      async function emitEmpty() {
        const output = formatOutput('');
        if (output) await writeHookOutput(output);
      }
      if (process.env.SANTA_ROLE === 'checker' || payload?.role === 'checker' || process.argv.includes('--role=checker')
          || process.argv.some((arg, i) => arg === '--role' && process.argv[i + 1] === 'checker')) {
        await emitEmpty();
        return;
      }
      // Knowledge Gate: the operator typed /santaclaude:remember -> the memory it saves is human_typed (shadow attestation)
      const typed = rememberFromPrompt(prompt);
      if (typed) {
        await Promise.race([
          new SantaServicesBridge().attest({ kind: 'human_typed', actor_kind: 'boss_human', text_sha: textSha(typed.text),
                                             session_id: String(payload.session_id || '').slice(0, 100) || undefined }),
          new Promise(r => setTimeout(r, 900)),
        ]);
      }
      if (!prompt.trim() || prompt.trimStart().startsWith('/')) {
        await emitEmpty();
        process.exit(0);
      }
      // Dashboard Chat: its agent_watcher.py already delivers Agent Mail into the chat and it manages
      // chat titles in chats.json, so both the mail hook and the title generation are skipped here.
      const harness = typeof payload?.harness === 'string' && /^(claude|pi|maki|agy|codex|zcode)$/.test(payload.harness) ? payload.harness : 'claude';
      const sidForMail = typeof payload?.session_id === 'string' ? payload.session_id : process.env.CLAUDE_SESSION_ID || '';
      const mailRootPath = path.join(santaworkHome(), 'agent-bus');
      const clientPath = path.join(mailRootPath, 'client.json');
      // An absent config is the normal standalone path: one existsSync, no mail import, no spool write.
      const configuredBus = process.env.SANTA_BUS !== '0' && fs.existsSync(clientPath);
      const pendingPath = configuredBus && /^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$/.test(sidForMail)
        ? path.join(mailRootPath, 'deliver', `${sidForMail}.json`) : '';
      // No delivery cache means no agent-mail module, config parsing, or spool write. This is the normal
      // synchronous prompt path even when the bus is configured but has no mail for this session.
      const pendingMail = !isDashboardChat && !!pendingPath && fs.existsSync(pendingPath);
      try {
        const mail = pendingMail ? await import('./hooks/agentMailHook') : undefined;
        if (payload.cwd) { try { process.chdir(payload.cwd); } catch {} }
        await firstTurnHook(harness, sidForMail, async (firstTurn, mailContext) => {
          if (firstTurn && !isDashboardChat && !structured) rememberFirstPrompt(sidForMail, prompt);
          const [ctx, title] = await Promise.all([
            getModInstance().buildPromptContext(prompt,
              { firstTurn, sessionId: sidForMail, harness, cwd: typeof payload.cwd === 'string' ? payload.cwd : undefined }),
            isDashboardChat || structured ? null
              : Promise.race([titleForPrompt(payload, firstTurn), new Promise<null>(r => setTimeout(() => r(null), 1200))]),
          ]);
          return formatOutput([ctx.text, mailContext].filter(Boolean).join('\n\n'), title, !!mailContext, firstTurn);
        }, true, { owner, mail, raw: true });
      } catch (err) {
        console.error(err);
        process.exit(1);
      }
      process.exit(0);
    });
  } else if (action === 'wait') {
    const parsed = parseWaitArgs(process.argv.slice(3));
    if ('error' in parsed) {
      console.error(parsed.error);
      process.exit(2);
    }
    waitForPipelines(parsed.pipelineIds, parsed.opts).then(res => {
      if (res.error) console.error(res.error);
      const settlements: ReportSettlement[] = [];
      const output = (res.parts || [res]).map(part => {
        if (!part.output || !part.doc || !canReportPipeline(part.doc) || ![0, 1, 3].includes(part.code)) return part.output;
        const settle = reservePipelineReport(part.doc);
        if (settle) settlements.push(settle);
        else if (part.doc.chat_sid)
          return `Owner notification already handled or pending for ${part.doc.pipelineId}; use status for recent results or status --all for retained results older than 2 hours.`;
        return part.output;
      }).filter(Boolean).join('\n\n');
      if (output) process.stdout.write(`${output}\n`, err => {
        settlements.forEach(settle => settle(!err));
        process.exit(err ? 1 : res.code);
      });
      else process.exit(res.code);
    });
  } else if (action === 'sync') {
    // Flags parsed here (not only in handleSlashCommand) so --help and unknown flags exit without
    // syncing — a mistake must never silently trigger a real publish, and help must exit non-zero-free.
    const flags = process.argv.slice(3);
    const bad = flags.filter(f => !['--dry-run', '--help', '-h'].includes(f));
    if (bad.length) {
      console.error(`${SYNC_USAGE}\n\n🎅 SantaClaude: unknown sync flag(s): ${bad.join(', ')}`);
      process.exit(2);
    }
    if (flags.includes('--help') || flags.includes('-h')) {
      console.log(SYNC_USAGE);
      process.exit(0);
    }
    getModInstance().handleSlashCommand('/santa', process.argv.slice(2)).then(res => {
      process.stdout.write(`${res}\n`, err => { if (!err) getModInstance().acknowledgeStatus(); });
    });
  } else {
    getModInstance().handleSlashCommand('/santa', process.argv.slice(2)).then(res => {
      process.stdout.write(`${res}\n`, err => { if (!err) getModInstance().acknowledgeStatus(); });
    });
  }
}
