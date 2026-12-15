import { childEnv } from '../supervisor/workerSecrets';
import * as crypto from 'crypto';
import * as fs from 'fs';
import * as path from 'path';
import { santaworkHome } from '../supervisor/configBootstrap';
import { execFileSync } from 'child_process';
import { WorkerTask } from '../types';
import { AutoSkillLearner } from './autoSkillLearner';
import { Companion, decodeCompanions, findSkillRefs, folderDigest, MAX_LINKED, PulledSkill,
         readSkillFolder, rewriteInstallPaths, SKILL_NAME_RE } from './skillFolder';

export interface TaskSkillResolver {
  resolveSkills(query: string, limit: number): Promise<any>;
  exportSkill(id: string): Promise<PulledSkill | null>;
  proposeTaskSkill(pipelineId: string, taskId: string, id: string, md: string, sourcePath: string,
                   digest: string, change: 'new' | 'update', companions: Companion[]): Promise<{ status: number; body: any }>;
}

export interface TaskSkillState {
  folder: string;
  staged: Map<string, string>;
  prompt: string;
}

/**
 * Prompt block for staged task-folder skills. The empty case (no staged skill, nothing missing, no 9router)
 * is by far the most common, so it gets a 3-line form; every other case keeps the skill bullets, the
 * missing list, the 9router key rule and the two skill-authoring rules. Header and footer are stable:
 * prompt-ordering tests anchor on them.
 */
export function taskSkillPrompt(folder: string, skills: { id: string; description: string }[], missing: string[] = [],
                                hasNinerouter = false): string {
  const header = '--- [SantaClaude Task Skills] ---';
  if (!skills.length && !missing.length && !hasNinerouter) {
    return [header, `None staged (folder: ${folder}).`, '---'].join('\n');
  }
  return [header, `Task skill folder: ${folder}`,
    ...skills.map(skill => `- ${skill.id}: ${skill.description}`),
    ...(missing.length ? [`Missing skills (do not use their unresolved paths): ${missing.join(', ')}`] : []),
    ...(hasNinerouter ? ['NINEROUTER_URL/NINEROUTER_KEY are in env for 9router image/TTS; pass via Authorization header only — never print/echo/write the key.'] : []),
    'Paths in SKILL.md are relative to its folder; keep {SKILL_DIR}.',
    `New/edited skills under ${folder}/<id>/SKILL.md (relative paths only) go to Knowledge Gate on success.`,
    '---'].join('\n');
}

interface Member { id: string; md: string; companions: Companion[]; own: string[] }

const isText = (buf: Buffer) => {
  try { new TextDecoder('utf-8', { fatal: true }).decode(buf); return true; } catch { return false; }
};
const escapeRe = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const reason = (e: any) => String(e?.message || e);

function commonExclude(worktree: string): void {
  const common = execFileSync('git', ['rev-parse', '--git-common-dir'], { cwd: worktree, env: childEnv(), encoding: 'utf8' }).trim();
  const file = path.join(path.resolve(worktree, common), 'info', 'exclude');
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const lock = `${file}.santa.lock`;
  let fd: number | undefined;
  for (let attempt = 0; attempt < 40; attempt++) {
    try { fd = fs.openSync(lock, 'wx'); break; }
    catch (e: any) {
      if (e?.code !== 'EEXIST') throw e;
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 50);
    }
  }
  if (fd === undefined) throw new Error(`timed out locking ${file}`);
  try {
    const current = fs.existsSync(file) ? fs.readFileSync(file, 'utf8') : '';
    if (!current.split(/\r?\n/).includes('/.santa/')) fs.appendFileSync(file, `${current && !current.endsWith('\n') ? '\n' : ''}/.santa/\n`);
  } finally { fs.closeSync(fd); fs.rmSync(lock, { force: true }); }
}

function description(md: string): string {
  const front = md.match(/^---\s*\n([\s\S]*?)\n---/);
  return front?.[1].match(/^description:\s*["']?([^\n"']+)["']?\s*$/m)?.[1]?.trim() || '(no description)';
}

function links(member: Member): Set<string> {
  const found = new Set<string>();
  for (const body of [member.md, ...member.companions.filter(c => isText(c.content)).map(c => c.content.toString('utf8'))]) {
    for (const id of findSkillRefs(body, member.own)) found.add(id);
  }
  return found;
}

function relativeInstallPaths(text: string, member: Member, staged: Set<string>): string {
  return rewriteInstallPaths(text, (name, original) => member.own.includes(name) ? '.' : staged.has(name) ? `../${name}` : original);
}

/** Only paths into a skill directory under this task folder are portable; leave every other absolute path alone. */
function relativeTaskPaths(text: string, folder: string, id: string): string {
  const roots = new Set([folder, fs.realpathSync(folder)]);
  // On macOS /var resolves to /private/var. Both spellings can appear in worker-authored files.
  for (const root of [...roots]) {
    if (root.startsWith('/private/')) roots.add(root.slice('/private'.length));
  }
  for (const root of [...roots].sort((a, b) => b.length - a.length)) {
    const re = new RegExp(`${escapeRe(root)}/([A-Za-z0-9][A-Za-z0-9._-]{0,63})(?=/)`, 'g');
    text = text.replace(re, (original, sibling, offset) => {
      if (offset > 0 && /[A-Za-z0-9._/-]/.test(text[offset - 1])) return original;
      return SKILL_NAME_RE.test(sibling) ? sibling === id ? '.' : `../${sibling}` : original;
    });
  }
  return text;
}

/** Pull once for the whole task, before any CLI attempt; the returned prompt is reused on every relay. */
export async function stageTaskSkills(task: WorkerTask, worktree: string, resolver: TaskSkillResolver, hasNinerouter: boolean): Promise<TaskSkillState> {
  const folder = path.join(worktree, '.santa', 'skills');
  const staged = new Map<string, string>();
  try { commonExclude(worktree); } catch (e) { task.liveLog.push(`⚠️ task skills: could not update git exclude: ${reason(e)}`); }
  const roots = new Set(task.skills || []);
  if (hasNinerouter) {
    for (const id of ['9router', '9router-image', '9router-tts']) roots.add(id);
  }
  const explicitCount = roots.size;
  if (explicitCount > MAX_LINKED + 1) task.liveLog.push(`⚠️ task skills: ${explicitCount} explicit ids exceed the ${MAX_LINKED + 1}-skill cap`);
  try {
    const res = await resolver.resolveSkills(task.prompt || '', 2);
    const matches = res?.shortlist || res?.skills || [];
    for (const match of (Array.isArray(matches) ? matches : []).slice(0, 2)) {
      const id = match?.id || match?.name;
      if (typeof id === 'string' && SKILL_NAME_RE.test(id) && typeof match.score === 'number' && match.score >= 0.52) roots.add(id);
    }
  } catch (e) { task.liveLog.push(`⚠️ task skills: resolver lookup failed: ${reason(e)}`); }

  const members = new Map<string, Member>();
  const seen = new Set<string>();
  const queue = [...roots];
  if (queue.length > MAX_LINKED + 1 && explicitCount <= MAX_LINKED + 1) {
    task.liveLog.push(`⚠️ task skills: cap of ${MAX_LINKED + 1} leaves some resolver matches unstaged`);
  }
  for (const id of queue) seen.add(id);
  while (queue.length && members.size < MAX_LINKED + 1) {
    const id = queue.shift()!;
    if (!SKILL_NAME_RE.test(id)) { task.liveLog.push(`⚠️ task skills: invalid id ${JSON.stringify(id)}`); continue; }
    try {
      const exp = await resolver.exportSkill(id);
      if (!exp?.skill_md) { task.liveLog.push(`⚠️ task skills: ${id} could not be exported`); continue; }
      const member: Member = { id, md: exp.skill_md, companions: decodeCompanions(exp.companion_files),
        own: [id, ...(exp.source_dir && SKILL_NAME_RE.test(exp.source_dir) ? [exp.source_dir] : [])] };
      members.set(id, member);
      for (const ref of links(member)) if (!seen.has(ref)) { seen.add(ref); queue.push(ref); }
    } catch (e) { task.liveLog.push(`⚠️ task skills: ${id} could not be exported: ${reason(e)}`); }
  }
  const missing = [...seen].filter(id => !members.has(id));
  const available = new Set<string>();
  for (const member of members.values()) {
    try {
      const dir = path.join(folder, member.id);
      fs.mkdirSync(folder, { recursive: true });
      if (fs.existsSync(dir)) throw new Error('folder already exists; refusing to overwrite task work');
      fs.mkdirSync(dir);
      available.add(member.id);
    } catch (e) { task.liveLog.push(`⚠️ task skills: ${member.id} could not be staged: ${reason(e)}`); }
  }
  for (const member of members.values()) {
    if (!available.has(member.id)) continue;
    const dir = path.join(folder, member.id);
    try {
      fs.writeFileSync(path.join(dir, 'SKILL.md'), relativeInstallPaths(member.md, member, available));
      for (const companion of member.companions) {
        const dest = path.join(dir, ...companion.rel_path.split('/'));
        fs.mkdirSync(path.dirname(dest), { recursive: true });
        const body = isText(companion.content)
          ? Buffer.from(relativeInstallPaths(companion.content.toString('utf8'), member, available)) : companion.content;
        fs.writeFileSync(dest, body, { mode: companion.content.subarray(0, 2).toString() === '#!' ? 0o755 : 0o644 });
      }
      const md = fs.readFileSync(path.join(dir, 'SKILL.md'), 'utf8');
      staged.set(member.id, folderDigest(md, readSkillFolder(dir).companions));
    } catch (e) {
      fs.rmSync(dir, { recursive: true, force: true });
      task.liveLog.push(`⚠️ task skills: ${member.id} could not be staged: ${reason(e)}`);
    }
  }
  // A failed folder may have been another folder's link target; do not leave that link pointing at a missing copy.
  for (const member of members.values()) {
    if (!staged.has(member.id)) continue;
    const dir = path.join(folder, member.id);
    const actual = new Set(staged.keys());
    const md = relativeInstallPaths(member.md, member, actual);
    fs.writeFileSync(path.join(dir, 'SKILL.md'), md);
    for (const companion of member.companions.filter(c => isText(c.content))) {
      fs.writeFileSync(path.join(dir, ...companion.rel_path.split('/')),
        relativeInstallPaths(companion.content.toString('utf8'), member, actual),
        { mode: companion.content.subarray(0, 2).toString() === '#!' ? 0o755 : 0o644 });
    }
    staged.set(member.id, folderDigest(md, readSkillFolder(dir).companions));
  }
  for (const id of seen) if (!staged.has(id) && !missing.includes(id)) missing.push(id);
  if (missing.length) task.liveLog.push(`⚠️ task skills: missing linked/selected skills: ${missing.join(', ')}`);
  const list = [...staged.keys()].map(id => ({ id, description: description(fs.readFileSync(path.join(folder, id, 'SKILL.md'), 'utf8')) }));
  return { folder, staged, prompt: taskSkillPrompt(folder, list, missing, hasNinerouter) };
}

/** Keep an immutable, portable copy outside the worktree before submitting it to the gate. */
function holdTaskSkill(pipelineId: string, taskId: string, id: string, md: string, companions: Companion[]):
    { dir: string; digest: string } {
  // Task ids originate in run specs, so never use an unchecked id as a path component.
  const safe = (value: string) => SKILL_NAME_RE.test(value) ? value : crypto.createHash('sha256').update(value).digest('hex');
  const state = path.resolve(santaworkHome());
  const proposals = path.join(state, 'skill-proposals');
  const root = path.join(proposals, safe(pipelineId), safe(taskId));
  fs.mkdirSync(root, { recursive: true });
  for (const p of [...(process.env.HOME ? [process.env.HOME] : []), state, proposals, path.dirname(root), root]) {
    if (fs.lstatSync(p).isSymbolicLink()) throw new Error(`symlink in held path: ${p}`);
  }
  const tmp = fs.mkdtempSync(path.join(root, `.tmp-${id}-`));
  try {
    fs.writeFileSync(path.join(tmp, 'SKILL.md'), md);
    for (const c of companions) {
      const dest = path.join(tmp, ...c.rel_path.split('/'));
      fs.mkdirSync(path.dirname(dest), { recursive: true });
      fs.writeFileSync(dest, c.content, { mode: c.content.subarray(0, 2).toString() === '#!' ? 0o755 : 0o644 });
    }
    const digest = folderDigest(fs.readFileSync(path.join(tmp, 'SKILL.md'), 'utf8'), readSkillFolder(tmp).companions);
    const dir = path.join(root, `${id}-${digest.slice(0, 12)}`);
    try { fs.renameSync(tmp, dir); }
    catch (e: any) {
      if (e?.code !== 'EEXIST' && e?.code !== 'ENOTEMPTY') throw e;
      const existing = fs.readFileSync(path.join(dir, 'SKILL.md'), 'utf8');
      if (fs.lstatSync(dir).isSymbolicLink() || folderDigest(existing, readSkillFolder(dir).companions) !== digest) throw e;
    }
    return { dir, digest };
  } finally { fs.rmSync(tmp, { recursive: true, force: true }); }
}

/** Propose changed/new folders after exit 0, before releasing the worktree. Failures never fail the task. */
export async function proposeTaskSkills(task: WorkerTask, pipelineId: string, state: TaskSkillState,
                                        resolver: TaskSkillResolver): Promise<void> {
  let entries: fs.Dirent[];
  try { entries = fs.readdirSync(state.folder, { withFileTypes: true }); }
  catch (e: any) {
    if (e?.code !== 'ENOENT') task.liveLog.push(`⚠️ task skills: scan failed: ${reason(e)}`);
    return;
  }
  for (const entry of entries.sort((a, b) => a.name.localeCompare(b.name))) {
    if (!entry.isDirectory()) continue;
    if (!SKILL_NAME_RE.test(entry.name)) {
      task.liveLog.push(`⚠️ task skill ${entry.name} failed: unsafe folder name`);
      continue;
    }
    const file = path.join(state.folder, entry.name, 'SKILL.md');
    try {
      if (!fs.statSync(file).isFile() || fs.lstatSync(file).isSymbolicLink()) continue;
    } catch (e: any) { if (e?.code !== 'ENOENT') task.liveLog.push(`⚠️ task skills: ${entry.name} failed: ${reason(e)}`); continue; }
    let id = entry.name;
    let held: string | undefined;
    try {
      let md = fs.readFileSync(file, 'utf8');
      id = AutoSkillLearner.skillIdFor(file, md);
      if (!SKILL_NAME_RE.test(id)) throw new Error(`unsafe skill id ${JSON.stringify(id)}`);
      const { companions, skipped } = readSkillFolder(path.dirname(file));
      if (folderDigest(md, companions) === state.staged.get(entry.name)) continue;
      if (skipped.length) task.liveLog.push(`⚠️ task skills: ${id} skipped files: ${skipped.map(s => `${s.path} (${s.reason})`).join(', ')}`);
      md = relativeTaskPaths(md, state.folder, entry.name);
      const portable = companions.map(c => ({ rel_path: c.rel_path, content: isText(c.content)
        ? Buffer.from(relativeTaskPaths(c.content.toString('utf8'), state.folder, entry.name)) : c.content }));
      const copy = holdTaskSkill(pipelineId, task.id, id, md, portable);
      held = copy.dir;
      const response = await resolver.proposeTaskSkill(pipelineId, task.id, id, md, held, copy.digest,
        state.staged.has(id) ? 'update' : 'new', portable);
      const proposal = response?.body?.proposals?.[0];
      if (response?.status !== 202 || !Array.isArray(response.body?.proposals) || response.body.proposals.length !== 1
          || typeof proposal?.proposal_id !== 'string' || !/^kp_[0-9a-f]{16}$/.test(proposal.proposal_id)) {
        throw new Error(`Knowledge Gate response invalid (HTTP ${response?.status || 'n/a'}): ${reason(response?.body?.detail || response?.body?.error || 'missing proposal')}`);
      }
      if (proposal.decision?.action === 'auto_reject') {
        fs.rmSync(held, { recursive: true, force: true });
        task.liveLog.push(`🚫 ${id} gated: ${proposal.decision.explanation || 'Knowledge Gate auto_reject'}`);
      } else if (proposal.decision?.action === 'queue_for_boss' || proposal.decision?.action === 'auto_approve') {
        task.liveLog.push(`📨 proposed ${id} -> ${proposal.proposal_id} (queued for boss)`);
      } else throw new Error(`unexpected Knowledge Gate decision ${JSON.stringify(proposal.decision?.action)}`);
    } catch (e) { task.liveLog.push(`❌ ${id} not proposed: ${reason(e)}; held at ${held || '(copy not created)'}`); }
  }
}
