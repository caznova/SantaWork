import * as crypto from 'crypto';
import * as fs from 'fs';
import * as path from 'path';
import { santaworkHome } from '../supervisor/configBootstrap';
import { SantaServicesBridge } from '../services/bridgeClient';
import { registrySkillRoots } from '../harness/harnessRuntime';
import { SKILL_NAME_RE, folderDigest, readSkillFolder } from './skillFolder';

export class AutoSkillLearner {
  private services: SantaServicesBridge;

  constructor(services?: SantaServicesBridge) {
    this.services = services || new SantaServicesBridge();
  }

  /**
   * Default skill roots scanned by sync: SantaClaude's own skills and SANTAWORK_SKILL_SOURCES (':'-separated).
   * Harness skill folders (~/.claude/skills, ~/.gemini/config/skills, ...) are opt-in via
   * SANTAWORK_SCAN_HARNESS_SKILLS=1, so an emptied Central Skill Resolver stays empty: then every declared
   * root of the harness profiles (templates/harnesses.json runtime.skillRoots) joins, with the historical
   * literal roots and SANTACLAUDE_SKILL_SOURCES as fallback when no registry is readable.
   * ~/.santawork/skills/learned (legacy auto-synthesized skills) is never scanned.
   */
  public static defaultSkillSources(): string[] {
    const home = process.env.HOME || '';
    const split = (value: string | undefined) => (value || '').split(':').filter(Boolean);
    const own = path.join(santaworkHome(), 'skills', 'own');  // SantaClaude's own skills: <name>/SKILL.md
    const extra = split(process.env.SANTAWORK_SKILL_SOURCES);
    if (process.env.SANTAWORK_SCAN_HARNESS_SKILLS !== '1') return [...new Set([own, ...extra])];
    const legacy = split(process.env.SANTACLAUDE_SKILL_SOURCES);
    const registry = registrySkillRoots(process.env);
    if (registry.length) return [...new Set([...registry, own, ...legacy, ...extra])];
    const optional = [
      path.join(home, '.gemini', 'config', 'skills'), path.join(home, '.codex', 'skills'),
      path.join(process.env.PI_CODING_AGENT_DIR || path.join(home, '.pi', 'agent'), 'skills'),
      path.join(home, '.zcode', 'skills'), path.join(home, '.zcode', 'cli', 'skills'),
      path.join(home, '.agents', 'skills'),
    ].filter(dir => { try { return fs.statSync(dir).isDirectory(); } catch { return false; } });
    return [...new Set([path.join(home, '.claude', 'skills'), own, ...optional, ...legacy, ...extra])];
  }

  /**
   * Recursively find SKILL.md files (skips dot-dirs, node_modules and the santaclaude dir name).
   * Symlinked directories are followed: an entry whose target is a directory is walked like a
   * directory, so installs that link skill folders in (e.g. ZCode) are discovered too. `visited`
   * tracks the real paths already walked, so a symlink loop — or two roots pointing at the same
   * folder when callers share one set — cannot walk anything twice.
   * A folder with its own SKILL.md is one skill: everything below it belongs to that skill (it is
   * uploaded as the skill's companion files), so the nested SKILL.md files of router-style skills are
   * not registered as separate skills. Folders without a SKILL.md (categories) are still descended.
   */
  public static findSkillFiles(root: string, maxDepth = 5, visited: Set<string> = new Set()): string[] {
    const found: string[] = [];
    const realpath = (p: string): string => { try { return fs.realpathSync(p); } catch { return p; } };
    const walk = (dir: string, depth: number) => {
      const real = realpath(dir);
      if (visited.has(real)) return;
      visited.add(real);
      let entries: fs.Dirent[];
      try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch { return; }
      const isSkillFolder = entries.some(e => e.isFile() && e.name === 'SKILL.md');
      for (const e of entries) {
        const full = path.join(dir, e.name);
        if (e.isFile() && e.name === 'SKILL.md') found.push(full);
        else if (!isSkillFolder && depth < maxDepth && !e.name.startsWith('.')
          && e.name !== 'node_modules' && e.name !== 'santaclaude') {
          let isDirectory = e.isDirectory();
          if (!isDirectory && e.isSymbolicLink()) {
            try { isDirectory = fs.statSync(full).isDirectory(); } catch { isDirectory = false; }
          }
          if (isDirectory) walk(full, depth + 1);
        }
      }
    };
    walk(root, 0);
    return found;
  }

  /** Skill id = frontmatter `name:` if present, else the containing folder name. */
  public static skillIdFor(file: string, content: string): string {
    const fm = content.match(/^---\s*\n([\s\S]*?)\n---/);
    const name = fm?.[1].match(/^name:\s*["']?([^"'\n]+?)["']?\s*$/m)?.[1];
    return (name || path.basename(path.dirname(file))).trim();
  }

  /**
   * Sync each skill's whole folder (SKILL.md + helper files) from all skill roots to Central Skill Resolver.
   * Only pushes skills whose folder changed since the last confirmed push (folder digest cache),
   * and only records a push as done when the resolver answers status "ok" and kept every file.
   *
   * With `opts.dryRun` nothing is published or pruned: learn_skill/forget_skill are never called,
   * no attestation is recorded and the state file is left untouched. Read-only lookups stay allowed
   * (inventory_get); Knowledge Gate screening is skipped because filing a proposal is a write, so
   * every would-be push is reported as would-be-screened instead. The lists are returned for printing.
   */
  public async syncDiscoveredSkills(
    sources: string[] = AutoSkillLearner.defaultSkillSources(),
    statePath: string = path.join(santaworkHome(), 'skill-sync-state.json'),
    opts: { dryRun?: boolean } = {}
  ): Promise<{ synced: string[]; failed: { id: string; error: string }[]; unchanged: number;
               skipped: { id: string; reason: string }[]; removed: string[] }> {
    // Swarm workers inherit the plugin's hooks and HOME: a worker's SKILL.md edits must never publish or prune
    if (process.env.SANTA_SWARM === '1') {
      return { synced: [], failed: [], unchanged: 0, removed: [],
               skipped: [{ id: '*', reason: 'swarm worker: skill sync belongs to the boss session' }] };
    }
    // Keep top-level digest strings for dashboard readers; legacy files have no root metadata.
    const state: Record<string, string> = Object.create(null);
    const rootOf: Record<string, string | null> = Object.create(null);
    try {
      const saved = JSON.parse(fs.readFileSync(statePath, 'utf-8'));
      for (const [id, digest] of Object.entries(saved)) {
        if (id.startsWith('__') || typeof digest !== 'string') continue;
        state[id] = digest;
        rootOf[id] = typeof saved.__roots__?.[id] === 'string' ? saved.__roots__[id] : null;
      }
    } catch { /* first run */ }
    const scannedRoots = new Set(sources.map(root => {
      try { return fs.realpathSync(root); } catch { return path.resolve(root); }
    }));

    // Same id in several roots → newest file wins.
    const latest = new Map<string, { file: string; content: string; mtime: number; root: string }>();
    const visitedDirs = new Set<string>();
    for (const root of scannedRoots) {
      for (const file of AutoSkillLearner.findSkillFiles(root, 5, visitedDirs)) {
        let content: string, mtime: number;
        try { content = fs.readFileSync(file, 'utf-8'); mtime = fs.statSync(file).mtimeMs; } catch { continue; }
        const id = AutoSkillLearner.skillIdFor(file, content);
        const prev = latest.get(id);
        if (!prev || mtime > prev.mtime) latest.set(id, { file, content, mtime, root });
      }
    }

    // Connected nodes share one store, so the sha cache alone is not the truth: a skill another client
    // pruned must be re-pushed. Null = resolver unreachable → trust the cache.
    const pruneCandidates = Object.keys(state).filter(id => !latest.has(id) &&
      (rootOf[id] === null ? latest.size > 0 : scannedRoots.has(rootOf[id])));
    const inStore = latest.size || pruneCandidates.length ? await this.services.listStoreSkills() : null;
    const storeIds = inStore ? new Set(inStore) : null;
    let stateChanged = false;

    const synced: string[] = [];
    const failed: { id: string; error: string }[] = [];
    let unchanged = 0;
    const gated: { id: string; reason: string }[] = [];
    if (opts.dryRun) {
      // Read-only preview: compute exactly what a real sync would do, then stop before any write.
      const removed = storeIds ? pruneCandidates.filter(id => storeIds.has(id)) : [];
      for (const [id, { content, file }] of latest) {
        const sha = crypto.createHash('sha256').update(content).digest('hex');
        const { companions } = readSkillFolder(path.dirname(file));
        const folder = path.basename(path.dirname(file));
        const sourceDir = folder !== id && SKILL_NAME_RE.test(folder) ? folder : undefined;
        const digest = folderDigest(content, companions, sourceDir ? `source_dir=${sourceDir}` : '');
        if (state[id] === digest && (!storeIds || storeIds.has(id))) { unchanged++; continue; }
        synced.push(id);
        // Screening files a proposal (a write), so the verdict is unknown here: report, don't call.
        gated.push({ id, reason: 'dry run: would be screened by the Knowledge Gate before publish' });
      }
      return { synced, failed, unchanged, skipped: gated, removed };
    }
    for (const [id, { content, file, root }] of latest) {
      const sha = crypto.createHash('sha256').update(content).digest('hex');
      const { companions } = readSkillFolder(path.dirname(file));
      // The folder name lets a puller repoint ~/.claude/skills/<folder>/... when it is not named like the skill
      const folder = path.basename(path.dirname(file));
      const sourceDir = folder !== id && SKILL_NAME_RE.test(folder) ? folder : undefined;
      const digest = folderDigest(content, companions, sourceDir ? `source_dir=${sourceDir}` : '');
      if (state[id] === digest && (!storeIds || storeIds.has(id))) {
        if (rootOf[id] !== root) { rootOf[id] = root; stateChanged = true; }
        unchanged++;
        continue;
      }
      // Knowledge Gate first: junk (generated templates, raw logs, secrets...) never reaches the JIT store.
      // An unreachable gate does not block the operator's own skills.
      const verdict = typeof (this.services as any).screenSkill === 'function'
        ? await this.services.screenSkill(id, content, sha, file).catch(() => null) : null;
      if (verdict?.action === 'auto_reject') { gated.push({ id, reason: `Knowledge Gate: ${verdict.explanation}` }); continue; }
      const res = await this.services.learnSkill(id, id, content, companions, sourceDir);
      // A resolver older than companion support answers ok and drops the files: caching that would never resend them
      if (res?.status === 'ok' && companions.length && res.companion_count !== companions.length) {
        failed.push({ id, error: `resolver kept ${res.companion_count ?? 0}/${companions.length} helper files (older resolver?)` });
      } else if (res?.status === 'ok') {
        state[id] = digest;
        rootOf[id] = root;
        stateChanged = true;
        synced.push(id);
      } else {
        failed.push({ id, error: res?.error || res?.message || 'unexpected resolver response' });
      }
    }

    // Prune only skills this client pushed and no longer selects. Pruning everything outside the local
    // set made each machine delete the other's skills (and auto-learned ones from other workers).
    const removed: string[] = [];
    for (const id of pruneCandidates) {
      if (!storeIds) break;
      if (storeIds.has(id)) {
        const res = await this.services.forgetSkill(id);
        if (res?.status !== 'ok') {
          failed.push({ id, error: `forget: ${res?.error || res?.message || 'unexpected resolver response'}` });
          continue;
        }
        removed.push(id);
      }
      delete state[id];
      delete rootOf[id];
      stateChanged = true;
    }

    if (stateChanged) {
      fs.mkdirSync(path.dirname(statePath), { recursive: true });
      const tmp = `${statePath}.${crypto.randomUUID()}.tmp`;
      try {
        fs.writeFileSync(tmp, JSON.stringify({ ...state, __roots__: rootOf }, null, 2), { flag: 'wx' });
        fs.renameSync(tmp, statePath);
      } finally { fs.rmSync(tmp, { force: true }); }
    }
    return { synced, failed, unchanged, skipped: gated, removed };
  }
}
