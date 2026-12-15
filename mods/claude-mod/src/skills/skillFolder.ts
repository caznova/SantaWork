import { loadTemplate } from '../harness/harnessRuntime';
import * as crypto from 'crypto';
import * as fs from 'fs';
import * as path from 'path';
import { santaworkHome } from '../supervisor/configBootstrap';

/** A file of a skill folder other than SKILL.md, as the resolver stores and exports it. */
export interface Companion { rel_path: string; content: Buffer }

// Mirrors the resolver's scan rules (central_store.scan_skill_directory) so one stray file is left behind
// instead of failing the whole upload; credential files are never read, let alone sent.
const IGNORED_DIRS = new Set(['__pycache__', '.git', 'node_modules', '.venv', 'venv', '.mypy_cache',
  '.pytest_cache', '.ruff_cache', '.idea', '.vscode', '.tox']);
const IGNORED_SUFFIXES = ['.pyc', '.pyo', '.pyd', '.so', '.o', '.class', '.swp', '~', '.orig', '.rej'];
const SENSITIVE = new Set(['secrets', 'credentials.json', 'token', 'tokens.json', 'state.db', 'sessions',
  'memory', 'memory.json', 'id_rsa', 'id_ed25519']);
const SAFE_BINARY_EXT = new Set(['.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.ico', '.bmp', '.tiff',
  '.pdf', '.mp3', '.wav', '.ogg', '.bin']);
const MAX_FILE_BYTES = 10 * 1024 * 1024;

const isSkillMd = (rel: string) => { const f = rel.toLowerCase(); return f === 'skill.md' || f.endsWith('/skill.md'); };
const isText = (buf: Buffer) => { try { new TextDecoder('utf-8', { fatal: true }).decode(buf); return true; } catch { return false; } };

/** Why the resolver would not take this file, or null when it would. */
function skipReason(rel: string, buf: Buffer): string | null {
  if (buf.length > MAX_FILE_BYTES) return 'file_too_large';
  if (isText(buf)) return null;
  if (!rel.startsWith('assets/')) return 'binary_outside_assets';
  return SAFE_BINARY_EXT.has(path.extname(rel).toLowerCase()) ? null : 'unsupported_binary_extension';
}

/** Every file of a skill folder the resolver accepts as a companion, plus what was left out and why. */
export function readSkillFolder(skillDir: string): { companions: Companion[]; skipped: { path: string; reason: string }[] } {
  const companions: Companion[] = [];
  const skipped: { path: string; reason: string }[] = [];
  const walk = (dir: string) => {
    let entries: fs.Dirent[];
    try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch { return; }
    for (const e of entries.sort((a, b) => a.name.localeCompare(b.name))) {
      const abs = path.join(dir, e.name);
      const rel = path.relative(skillDir, abs).split(path.sep).join('/');
      const lower = e.name.toLowerCase();
      if (e.isSymbolicLink()) { skipped.push({ path: rel, reason: 'symlink' }); continue; }
      if (lower.startsWith('.env') || SENSITIVE.has(lower) || lower.endsWith('.pem') || lower.endsWith('.key')) {
        skipped.push({ path: rel, reason: 'credential_file_not_sent' }); continue;
      }
      if (e.isDirectory()) {
        if (IGNORED_DIRS.has(e.name) || e.name.startsWith('.')) skipped.push({ path: rel + '/', reason: 'ignored_directory' });
        else walk(abs);
        continue;
      }
      if (!e.isFile() || rel === 'SKILL.md') continue;
      if (e.name.startsWith('.') || IGNORED_SUFFIXES.some(s => lower.endsWith(s))) { skipped.push({ path: rel, reason: 'ignored_file' }); continue; }
      if (isSkillMd(rel)) { skipped.push({ path: rel, reason: 'nested_skill_md' }); continue; }
      let buf: Buffer;
      try { buf = fs.readFileSync(abs); } catch { skipped.push({ path: rel, reason: 'unreadable' }); continue; }
      const why = skipReason(rel, buf);
      if (why) skipped.push({ path: rel, reason: why });
      else companions.push({ rel_path: rel, content: buf });
    }
  };
  walk(skillDir);
  return { companions, skipped };
}

const sha256 = (b: Buffer | string) => crypto.createHash('sha256').update(b).digest('hex');

/** One hash for the whole folder: editing only a helper script must still re-sync the skill. `extra` folds in
 *  anything else the result depends on (the source folder name, or how a staged copy was rewritten). */
export function folderDigest(skillMd: string, companions: Companion[], extra = ''): string {
  const h = crypto.createHash('sha256').update(sha256(skillMd)).update('\0');
  for (const c of [...companions].sort((a, b) => (a.rel_path < b.rel_path ? -1 : 1))) {
    h.update(c.rel_path).update('\0').update(sha256(c.content)).update('\0');
  }
  if (extra) h.update('\0extra\0').update(extra);
  return h.digest('hex');
}

/** Exported companions → Companion[], refusing anything that could land outside the skill dir or replace SKILL.md. */
export function decodeCompanions(raw: any): Companion[] {
  if (!Array.isArray(raw)) return [];
  return raw.map((cf: any) => {
    const rel = cf?.rel_path;
    const segs = typeof rel === 'string' ? rel.split('/') : [];
    if (!segs.length || rel.includes('\\') || rel.includes('\0') || rel.startsWith('/')
        || segs.some((s: string) => s === '' || s === '.' || s === '..') || isSkillMd(rel)) {
      throw new Error(`unsafe companion path ${JSON.stringify(rel)}`);
    }
    const content = Buffer.from(String(cf.content_base64 ?? ''), 'base64');
    if (cf.sha256 && sha256(content) !== String(cf.sha256).toLowerCase()) throw new Error(`hash mismatch for ${rel}`);
    return { rel_path: rel, content };
  });
}

const stageRootForHome = () => path.join(santaworkHome(), 'skill-stage');
export const SKILL_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

// Bump when the rewrite rules change: a staged copy made by the old rules must not be reused
const REWRITE_VERSION = '2';
const HOME_RE = String.raw`(?:~|\$HOME|\$\{HOME\}|/Users/[^/\s]+|/home/[^/\s]+)`;
// a name never ends in '.', so "see ~/.claude/skills/foo." keeps the full stop out of the name
const NAME_RE = '[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_-])?';
const END_RE = String.raw`(?=/|\s|$|['"\`),\]>]|\.(?:\s|$))`;
const installPathRe = () => new RegExp(`${HOME_RE}/\\.claude/skills/(${NAME_RE})${END_RE}`, 'g');
const escapeRe = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/** Replace only complete skill install-path prefixes, leaving the rest of each file path intact. */
export function rewriteInstallPaths(text: string, replace: (name: string, original: string) => string): string {
  return text.replace(installPathRe(), (original, name) => replace(name, original));
}

/** Staged dir of each skill a text points into; null = that skill could not be pulled (path left as written). */
export type RefDirs = Map<string, string | null>;

/** Other skills a text points into by install path (~/.claude/skills/<name>/...), not counting its own names. */
export function findSkillRefs(text: string, own: string[]): Set<string> {
  const found = new Set<string>();
  for (const m of text.matchAll(installPathRe())) if (!own.includes(m[1])) found.add(m[1]);
  return found;
}

/** Repoint install paths: the skill's own (by id or source folder) and {SKILL_DIR} → dir; other skills → their staged dir. */
export function rewriteAbsolute(text: string, own: string[], dir: string, refs: RefDirs = new Map()): string {
  return text.replace(installPathRe(), (m, name) => (own.includes(name) ? dir : (refs.get(name) ?? m)))
    .split('{SKILL_DIR}').join(dir);
}

/** Relative mentions of the skill's own files (scripts/x.sh, ./render_ui.sh) → absolute. Only names the skill really
 *  has, and only as a whole token: never inside a longer path or word. */
export function rewriteRelative(text: string, relPaths: string[], dir: string): string {
  if (!relPaths.length) return text;
  const alt = [...relPaths].sort((a, b) => b.length - a.length).map(escapeRe).join('|');
  const re = new RegExp(String.raw`(^|[\s(\[\`'"=<])(?:\./)?(${alt})(?=$|[\s)\]\`'",:;!?>]|\.(?:\s|$))`, 'gm');
  return text.replace(re, (_m, pre, rel) => `${pre}${dir}/${rel}`);
}

/** Where stageSkill puts a skill. `group` stands for the skills its links point at (see stagePulled). */
export function stagedDir(id: string, skillMd: string, companions: Companion[], stageRoot: string,
                          own: string[], group: string): string {
  if (!SKILL_NAME_RE.test(id)) throw new Error(`unsafe skill id ${JSON.stringify(id)}`);
  return path.join(stageRoot, `${id}-${folderDigest(skillMd, companions, [REWRITE_VERSION, ...own, group].join('\n')).slice(0, 12)}`);
}

/**
 * Write a pulled skill under <stageRoot>/<id>-<digest12>/ and return that dir. Content-addressed: a dir that
 * exists is complete (it appears by an atomic rename), so concurrent sessions and workers share it.
 * SKILL.md and every text companion get their install paths repointed (rewriteAbsolute); binaries are copied as is.
 */
export function stageSkill(id: string, skillMd: string, companions: Companion[], stageRoot = stageRootForHome(),
                           opts: { own?: string[]; refs?: RefDirs; group?: string } = {}): string {
  const own = opts.own?.length ? opts.own : [id];
  const refs = opts.refs ?? new Map();
  const dir = stagedDir(id, skillMd, companions, stageRoot, own, opts.group ?? '');
  if (fs.existsSync(dir)) return dir;
  fs.mkdirSync(stageRoot, { recursive: true });
  const tmp = fs.mkdtempSync(path.join(stageRoot, `.tmp-${id}-`));
  try {
    fs.writeFileSync(path.join(tmp, 'SKILL.md'), rewriteAbsolute(skillMd, own, dir, refs));
    for (const c of companions) {
      const dest = path.join(tmp, ...c.rel_path.split('/'));
      fs.mkdirSync(path.dirname(dest), { recursive: true });
      const body = isText(c.content) ? Buffer.from(rewriteAbsolute(c.content.toString('utf8'), own, dir, refs)) : c.content;
      // The store keeps no file modes; a shebang means the SKILL.md runs it directly
      fs.writeFileSync(dest, body, { mode: c.content.subarray(0, 2).toString() === '#!' ? 0o755 : 0o644 });
    }
    fs.renameSync(tmp, dir);
  } catch (e) {
    fs.rmSync(tmp, { recursive: true, force: true });
    if (!fs.existsSync(dir)) throw e;   // lost a race to an identical copy: use that one
  }
  pruneStale(stageRoot, id, dir);
  return dir;
}

/** Older versions of the same skill, untouched for a day (a running worker may still read a recent one). */
function pruneStale(stageRoot: string, id: string, keep: string): void {
  const dayAgo = Date.now() - 24 * 3600 * 1000;
  for (const name of fs.readdirSync(stageRoot)) {
    const p = path.join(stageRoot, name);
    if (p === keep || !name.startsWith(`${id}-`) || !/^[0-9a-f]{12}$/.test(name.slice(id.length + 1))) continue;
    try { if (fs.statSync(p).mtimeMs < dayAgo) fs.rmSync(p, { recursive: true, force: true }); } catch { /* raced */ }
  }
}

/** A skill as the resolver exports it. */
export interface PulledSkill { skill_md: string; companion_files?: any[]; source_dir?: string | null }

// An index skill (9router) links to 7 others, each linking back; past this it is a link farm, not a dependency
export const MAX_LINKED = 16;

interface Member { id: string; md: string; companions: Companion[]; own: string[] }

function member(id: string, exp: PulledSkill): Member {
  return { id, md: exp.skill_md, companions: decodeCompanions(exp.companion_files),
           own: [id, ...(exp.source_dir && SKILL_NAME_RE.test(exp.source_dir) ? [exp.source_dir] : [])] };
}

function linksOf(m: Member): Set<string> {
  const found = new Set<string>();
  for (const t of [m.md, ...m.companions.filter(c => isText(c.content)).map(c => c.content.toString('utf8'))]) {
    for (const n of findSkillRefs(t, m.own)) found.add(n);
  }
  return found;
}

/**
 * Stage a pulled skill and every skill reachable through its links, and return the SKILL.md text to inject with all
 * paths pointing at the staged copies. Every copy is rewritten against the same map, so a link followed from a
 * linked skill (9router-chat → 9router → 9router-image) also lands on a staged copy. A skill with nothing to
 * repoint is returned untouched and stages nothing.
 */
export async function stagePulled(id: string, exp: PulledSkill, fetchSkill: (id: string) => Promise<PulledSkill | null>,
                                  stageRoot = stageRootForHome()): Promise<{ content: string; dir?: string; missing: string[] }> {
  const root = member(id, exp);
  const members = new Map<string, Member>([[id, root]]);
  let frontier = [...linksOf(root)];
  const seen = new Set<string>([id, ...frontier]);
  while (frontier.length && members.size <= MAX_LINKED) {
    const batch = frontier.slice(0, MAX_LINKED + 1 - members.size);
    frontier = [];
    await Promise.all(batch.map(async n => {
      try {
        const e = await fetchSkill(n);
        if (!e?.skill_md) return;
        const m = member(n, e);
        members.set(n, m);
        for (const l of linksOf(m)) if (!seen.has(l)) { seen.add(l); frontier.push(l); }
      } catch { /* not in the store, or unsafe: stays missing */ }
    }));
  }
  const missing = [...seen].filter(n => !members.has(n));
  const prompts = loadTemplate('prompts');
  const note = missing.length ? prompts.skillMissing.replace('{missing}', () => missing.join(', ')) : '';
  if (members.size === 1 && !root.companions.length && rewriteAbsolute(root.md, root.own, '\0') === root.md) {
    return { content: note + root.md, missing };
  }
  // Links may form cycles (9router <-> 9router-chat), so a dir name cannot hash the dirs it points at. It hashes the
  // content of the whole linked group instead: any change anywhere gives every copy a new dir, none left stale.
  const group = sha256([...members.values()].map(m => `${m.id}:${folderDigest(m.md, m.companions)}`).sort().join('\n'));
  const refs: RefDirs = new Map(missing.map(n => [n, null]));
  for (const m of members.values()) refs.set(m.id, stagedDir(m.id, m.md, m.companions, stageRoot, m.own, group));
  for (const m of members.values()) stageSkill(m.id, m.md, m.companions, stageRoot, { own: m.own, refs, group });
  const dir = refs.get(id)!;
  const rels = root.companions.map(c => c.rel_path);
  const shown = rels.length > 12 ? `${rels.slice(0, 12).join(', ')}, +${rels.length - 12} more` : rels.join(', ');
  const head = prompts.skillStaged.replace('{files}', () => rels.length ? ` (${shown})` : '').replace('{folder}', () => dir) + note;
  return { dir, missing, content: head + rewriteRelative(rewriteAbsolute(root.md, root.own, dir, refs), rels, dir) };
}
