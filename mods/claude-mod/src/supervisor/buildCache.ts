import * as fs from 'fs';
import * as path from 'path';
import { preparationProcess as run } from './preparationProcess';

/**
 * Build-cache sharing between task worktrees. Every task gets a fresh `git worktree add`, so git-ignored
 * build artifacts of the main checkout are missing there and every worker rebuilt them from scratch
 * (e.g., large Rust `target/` + Unity `Library/` directories per worktree).
 *
 * For one fresh worktree, right after createInstantWorktree and before the task starts:
 *  - symlink list (read-mostly caches: node_modules, .venv): a relative symlink into the MAIN checkout.
 *    Writers share it — that is accepted for package/venv dirs and documented in commands/run.md. git
 *    matches a trailing-slash ignore pattern (`node_modules/`, the common .gitignore style) against real
 *    directories only, never against a symlink, so the ignore is verified IN THE WORKTREE after linking
 *    and an entry whose pattern cannot match falls back to a private copy-on-write clone instead.
 *  - clone list (single-writer caches: Unity Library — two editors on one Library corrupt it): a
 *    copy-on-write clone (macOS `cp -Rc`, APFS clonefile: instant, no data copied until modified).
 *  - CARGO_TARGET_DIR: the main checkout's single cargo root's target dir. Cargo serializes concurrent
 *    builds on that dir with its own file lock, so sharing is safe; two workers just wait on each other.
 *
 * Everything is best-effort: any failure becomes a warning, never an exception that fails the task.
 * Symlinks/clones live inside the worktree under names whose git-ignore is verified in the worktree
 * itself, so `git status --porcelain` stays empty and releaseWorktree's `git worktree remove --force`
 * deletes them without touching the main checkout (a symlink is removed, never followed).
 */

export interface BuildCachePolicy {
  /** dir basenames to symlink into the main checkout (read-mostly caches; cloned instead when the repo's ignore pattern cannot match a symlink) */
  symlink: string[];
  /** dir basenames to copy-on-write clone (single-writer caches) */
  clone: string[];
  /** point CARGO_TARGET_DIR at the main checkout's single cargo root */
  cargo_target: boolean;
  /** directory levels below the repo root to walk for candidates and Cargo.toml files */
  max_depth: number;
}

export const DEFAULT_BUILD_CACHE_POLICY: BuildCachePolicy = {
  symlink: ['node_modules', '.venv'],
  clone: ['Library'],
  cargo_target: true,
  max_depth: 3,
};

export interface BuildCacheResult {
  /** extra env for the worker (currently only CARGO_TARGET_DIR); merge into the launch env */
  env: Record<string, string>;
  /** fully formatted lines for task.liveLog (one 📦 summary line) */
  lines: string[];
  /** raw warning messages; the caller prefixes them (`⚠️ build cache: …`) for the live log */
  warnings: string[];
}

const CLONE_FALLBACK_MAX_BYTES = 2 * 1024 * 1024 * 1024; // plain `cp -R` only below 2 GB

/** Code defaults, shallowly overridden by engine_policy.build_cache (absent keys keep their default). */
export function resolveBuildCachePolicy(override?: Partial<BuildCachePolicy> | null): BuildCachePolicy {
  const merged = { ...DEFAULT_BUILD_CACHE_POLICY, ...(override && typeof override === 'object' ? override : {}) };
  return {
    symlink: Array.isArray(merged.symlink) ? merged.symlink : DEFAULT_BUILD_CACHE_POLICY.symlink,
    clone: Array.isArray(merged.clone) ? merged.clone : DEFAULT_BUILD_CACHE_POLICY.clone,
    cargo_target: merged.cargo_target !== false,
    max_depth: Number.isInteger(merged.max_depth) && merged.max_depth > 0 ? merged.max_depth : DEFAULT_BUILD_CACHE_POLICY.max_depth,
  };
}

type Candidate = { rel: string; kind: 'symlink' | 'clone' };

/**
 * One walk over the MAIN checkout up to max_depth: cache candidates by basename, plus every directory
 * holding a Cargo.toml (roots get filtered later). `.git`/`.worktrees` are always skipped, dot-dirs only
 * count when their name is in a list, and a handled candidate is never descended into (everything inside
 * it is covered by the link/clone itself).
 */
function scanMainCheckout(repoRoot: string, policy: BuildCachePolicy): { candidates: Candidate[]; cargoDirs: string[] } {
  const candidates: Candidate[] = [];
  const cargoDirs: string[] = [];
  const visit = (relDir: string, depth: number): void => {
    if (depth > policy.max_depth) return;
    let entries: fs.Dirent[];
    try { entries = fs.readdirSync(relDir ? path.join(repoRoot, relDir) : repoRoot, { withFileTypes: true }); }
    catch { return; }
    for (const e of entries) {
      if (!e.isDirectory()) continue; // Dirent: a symlink is isSymbolicLink(), never descended into
      if (e.name === '.git' || e.name === '.worktrees') continue;
      const rel = relDir ? `${relDir}/${e.name}` : e.name;
      if (policy.symlink.includes(e.name) || policy.clone.includes(e.name)) {
        candidates.push({ rel, kind: policy.symlink.includes(e.name) ? 'symlink' : 'clone' });
        continue;
      }
      if (e.name.startsWith('.')) continue;
      if (fs.existsSync(path.join(repoRoot, rel, 'Cargo.toml'))) cargoDirs.push(rel);
      visit(rel, depth + 1);
    }
  };
  if (fs.existsSync(path.join(repoRoot, 'Cargo.toml'))) cargoDirs.push('.');
  visit('', 1);
  return { candidates, cargoDirs };
}

/** git-ignored for this path in THIS tree — the worktree-side check is what keeps `git status` empty. */
async function isGitIgnoredIn(treeRoot: string, rel: string): Promise<boolean> {
  try { await run('git', ['-C', treeRoot, 'check-ignore', '-q', rel]); return true; }
  catch { return false; }
}

/** The candidate is a real directory in the main checkout (not a symlink, not a file). */
function isRealDir(p: string): boolean {
  try { return fs.lstatSync(p).isDirectory(); } catch { return false; }
}

function placeable(worktreeDir: string, rel: string, warnings: string[]): boolean {
  const dst = path.join(worktreeDir, rel);
  if (fs.existsSync(dst)) {
    warnings.push(`${rel} already exists in the worktree — left as is`);
    return false;
  }
  // the worktree checkout provides the parent dirs; if it does not, there is nothing to place the entry in
  if (!fs.existsSync(path.dirname(dst))) {
    warnings.push(`the worktree has no ${path.dirname(rel) || '.'}/ directory — cannot place ${rel}`);
    return false;
  }
  return true;
}

/**
 * @returns 'clone-instead' when a symlink was made but is not ignored in the worktree (a trailing-slash
 * ignore pattern never matches a symlink) and was removed again — the caller falls back to a clone.
 */
async function trySymlink(candidate: Candidate, repoRoot: string, worktreeDir: string, linked: string[], warnings: string[]): Promise<'linked' | 'skipped' | 'clone-instead'> {
  const src = path.join(repoRoot, candidate.rel);
  const dst = path.join(worktreeDir, candidate.rel);
  if (!isRealDir(src)) { warnings.push(`${candidate.rel} exists in the main checkout but is not a real directory — skipped`); return 'skipped'; }
  if (!await isGitIgnoredIn(repoRoot, candidate.rel)) { warnings.push(`${candidate.rel} is not git-ignored in the main checkout — not linking (it may be tracked source)`); return 'skipped'; }
  if (!placeable(worktreeDir, candidate.rel, warnings)) return 'skipped';
  try {
    fs.symlinkSync(path.relative(path.dirname(dst), src), dst, 'dir'); // relative: the worktree stays movable
  } catch (err: any) {
    warnings.push(`could not symlink ${candidate.rel}: ${err?.message || err}`);
    return 'skipped';
  }
  if (!await isGitIgnoredIn(worktreeDir, candidate.rel)) {
    // left in place, the worktree would look dirty, worktreeState() would report 'work' and
    // releaseWorktree would never release it ('still holds unmerged work' on the next run)
    warnings.push(`${candidate.rel}'s ignore pattern does not match a symlink in the worktree — falling back to a clone`);
    try { fs.rmSync(dst, { force: true }); }
    catch (err: any) { warnings.push(`could not remove the symlink ${candidate.rel}: ${err?.message || err} — the worktree will look dirty`); return 'skipped'; }
    return 'clone-instead';
  }
  linked.push(candidate.rel);
  return 'linked';
}

async function directorySize(dir: string): Promise<number> {
  let total = 0;
  const stack = [dir];
  while (stack.length) {
    const d = stack.pop()!;
    let entries: fs.Dirent[];
    try { entries = await fs.promises.readdir(d, { withFileTypes: true }); } catch { continue; }
    for (const e of entries) {
      const p = path.join(d, e.name);
      if (e.isDirectory()) stack.push(p);
      else { try { total += (await fs.promises.lstat(p)).size; } catch { /* unreadable entry: undercount, best-effort */ } }
    }
  }
  return total;
}

function formatBytes(bytes: number): string {
  return bytes >= 1024 * 1024 * 1024 ? `${(bytes / (1024 * 1024 * 1024)).toFixed(1)} GB`
    : bytes >= 1024 * 1024 ? `${(bytes / (1024 * 1024)).toFixed(0)} MB` : `${bytes} B`;
}

async function tryClone(candidate: Candidate, repoRoot: string, worktreeDir: string, cloned: string[], warnings: string[], summaryNote?: string): Promise<void> {
  const src = path.join(repoRoot, candidate.rel);
  const dst = path.join(worktreeDir, candidate.rel);
  if (!isRealDir(src)) { warnings.push(`${candidate.rel} exists in the main checkout but is not a real directory — skipped`); return; }
  if (!await isGitIgnoredIn(repoRoot, candidate.rel)) { warnings.push(`${candidate.rel} is not git-ignored in the main checkout — not cloning (it may be tracked source)`); return; }
  if (!placeable(worktreeDir, candidate.rel, warnings)) return;
  // nothing partial may survive a failed attempt: a leftover dst would dirty the worktree forever
  const removeLeftover = async (why: string): Promise<void> => {
    try { await fs.promises.rm(dst, { recursive: true, force: true }); }
    catch (err: any) { warnings.push(`could not remove ${candidate.rel} from the worktree (${why}): ${err?.message || err} — the worktree will look dirty`); }
  };
  try {
    await run('cp', ['-Rc', src, dst]); // APFS clonefile: no data copied
  } catch { /* non-APFS or cp without -c: fall through to the small-directory plain copy */
    await removeLeftover('a failed clonefile copy');
    const bytes = await directorySize(src);
    if (bytes >= CLONE_FALLBACK_MAX_BYTES) {
      warnings.push(`${candidate.rel} is ${formatBytes(bytes)} — clonefile unavailable and a plain copy exceeds the 2 GB limit; skipped`);
      return;
    }
    try {
      await run('cp', ['-R', src, dst]);
    } catch (err: any) {
      await removeLeftover('a failed plain copy');
      warnings.push(`could not clone ${candidate.rel}: ${err?.message || err}`);
      return;
    }
  }
  if (!await isGitIgnoredIn(worktreeDir, candidate.rel)) {
    // a tracked path can never reach this point (checked above), but the invariant is explicit: the worktree stays clean
    await removeLeftover('it is not git-ignored in the worktree');
    warnings.push(`${candidate.rel} is not git-ignored in the worktree — clone removed to keep the worktree clean`);
    return;
  }
  cloned.push(summaryNote ? `${candidate.rel} (${summaryNote})` : candidate.rel);
}

/**
 * The single cargo root: a Cargo.toml directory that is a `[workspace]` or has no Cargo.toml above it.
 * Exactly one → its target dir in the MAIN checkout (cargo's own file lock serializes concurrent builds).
 * Zero or several → nothing is set and the roots list says why.
 */
function findCargoRoot(repoRoot: string, cargoDirs: string[], warnings: string[]): { target?: string; roots: string[] } {
  const dirSet = new Set(cargoDirs);
  const roots = cargoDirs.filter(rel => {
    let content = '';
    try { content = fs.readFileSync(path.join(repoRoot, rel, 'Cargo.toml'), 'utf8'); } catch { return false; }
    if (/^\s*\[workspace\]/m.test(content)) return true;
    let parent = path.dirname(rel);
    while (parent !== '.' && parent !== '/') {
      if (dirSet.has(parent)) return false; // a member: its Cargo.toml belongs to an upper one
      parent = path.dirname(parent);
    }
    return true;
  });
  if (roots.length !== 1) return { roots };
  const target = path.join(repoRoot, roots[0] === '.' ? '' : roots[0], 'target');
  try { fs.mkdirSync(target, { recursive: true }); }
  catch (err: any) { warnings.push(`could not create ${target}: ${err?.message || err}`); return { roots }; }
  return { target, roots };
}

/**
 * Prepare one fresh task worktree so the worker starts with the main checkout's build caches.
 * Never throws: every problem is collected in `warnings`; the caller logs lines/warnings and merges
 * `env` into the worker's launch env. Skipped entirely by the caller when worktreeDir === repoRoot
 * (no isolation → the worker already runs in the main checkout).
 */
export async function prepareBuildCache(worktreeDir: string, repoRoot: string, policyOverride?: Partial<BuildCachePolicy> | null,
                                        includeLibrary = true): Promise<BuildCacheResult> {
  const policy = resolveBuildCachePolicy(policyOverride);
  const env: Record<string, string> = {};
  const lines: string[] = [];
  const warnings: string[] = [];
  try {
    const { candidates, cargoDirs } = scanMainCheckout(repoRoot, policy);
    const linked: string[] = [];
    const cloned: string[] = [];
    for (const candidate of candidates) {
      if (!includeLibrary && path.basename(candidate.rel) === 'Library') continue;
      if (candidate.kind === 'symlink') {
        if (await trySymlink(candidate, repoRoot, worktreeDir, linked, warnings) !== 'clone-instead') continue;
        await tryClone(candidate, repoRoot, worktreeDir, cloned, warnings, 'ignore pattern needs a real dir');
      } else {
        await tryClone(candidate, repoRoot, worktreeDir, cloned, warnings);
      }
    }

    // CARGO_TARGET_DIR: an explicit override in the (worker-inherited) environment always wins
    let cargoSegment = '';
    if (policy.cargo_target) {
      if (process.env.CARGO_TARGET_DIR) cargoSegment = 'CARGO_TARGET_DIR already set in the environment — left untouched';
      else {
        const { target, roots } = findCargoRoot(repoRoot, cargoDirs, warnings);
        if (target) {
          env.CARGO_TARGET_DIR = target;
          cargoSegment = `CARGO_TARGET_DIR=${target}`;
        } else if (roots.length === 0) cargoSegment = 'no Cargo.toml found — CARGO_TARGET_DIR unset';
        else cargoSegment = `${roots.length} cargo roots (${roots.join(', ')}) — CARGO_TARGET_DIR unset`;
      }
    }

    const segments = [
      linked.length ? `linked ${linked.sort().join(', ')}` : '',
      cloned.length ? `cloned ${cloned.sort().join(', ')}` : '',
      cargoSegment,
    ].filter(Boolean);
    lines.push(segments.length ? `📦 build cache: ${segments.join(' · ')}` : '📦 build cache: nothing to share');
  } catch (err: any) {
    warnings.push(`preparation failed: ${err?.message || err}`);
  }
  return { env, lines, warnings };
}
