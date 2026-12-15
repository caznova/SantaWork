import { childEnv } from './workerSecrets';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { execFileSync, spawn, ChildProcess } from 'child_process';
import { createHash } from 'crypto';
import { santaworkHome } from './configBootstrap';

export type McpTarget = 'agy' | 'muse';
type Json = Record<string, any>;
export interface McpEntry extends Json { type: string; }
export interface McpSyncOptions { env?: NodeJS.ProcessEnv; }
export interface McpSyncResult { synced: string[]; skipped: string[]; removed: string[]; line: string; }

const object = (value: unknown): value is Json => !!value && typeof value === 'object' && !Array.isArray(value);
const digest = (value: unknown) => createHash('sha256').update(JSON.stringify(value)).digest('hex');
const homeOf = (env: NodeJS.ProcessEnv) => env.HOME || os.homedir();

function readJson(file: string, jsonc = false): Json | null {
  let source: string;
  try { source = fs.readFileSync(file, 'utf8'); }
  catch (err: any) { if (err.code === 'ENOENT') return null; throw err; }
  if (jsonc) source = stripJsonComments(source);
  const parsed: unknown = JSON.parse(source);
  if (!object(parsed)) throw new SyntaxError('invalid JSON object');
  return parsed;
}

// agy's mcp_config.json accepts JSONC. Do not interpret // inside strings (notably URLs).
function stripJsonComments(source: string): string {
  let result = '', quoted = false, escaped = false;
  for (let i = 0; i < source.length; i++) {
    const c = source[i], next = source[i + 1];
    if (quoted) {
      result += c;
      if (escaped) escaped = false;
      else if (c === '\\') escaped = true;
      else if (c === '"') quoted = false;
    } else if (c === '"') { quoted = true; result += c; }
    else if (c === '/' && next === '/') {
      while (i < source.length && source[i] !== '\n') i++;
      result += '\n';
    } else if (c === '/' && next === '*') {
      i += 2;
      while (i < source.length && !(source[i] === '*' && source[i + 1] === '/')) i++;
      i++;
      result += ' ';
    } else result += c;
  }
  let cleaned = '', inString = false, slash = false;
  for (let i = 0; i < result.length; i++) {
    const c = result[i];
    if (inString) {
      cleaned += c;
      if (slash) slash = false;
      else if (c === '\\') slash = true;
      else if (c === '"') inString = false;
    } else if (c === '"') { inString = true; cleaned += c; }
    else if (c === ',' && /^\s*[}\]]/.test(result.slice(i + 1))) { /* trailing comma */ }
    else cleaned += c;
  }
  return cleaned;
}

function mainRepoRoot(repoRoot: string): string[] {
  const roots: string[] = [];
  try {
    // Resolve the main checkout without enumerating mutable sibling worktree admin dirs.
    const common = execFileSync('git', ['rev-parse', '--path-format=absolute', '--git-common-dir'],
      { cwd: repoRoot, env: childEnv(), encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim();
    let main = path.dirname(common);
    try {
      const configured = execFileSync('git', ['--git-dir', common, 'config', '--get', 'core.worktree'],
        { cwd: repoRoot, env: childEnv(), encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim();
      if (configured) main = path.resolve(common, configured);
    } catch { /* ordinary repositories have no core.worktree override */ }
    roots.push(main);
  } catch { /* non-git directory */ }
  try {
    roots.push(path.resolve(execFileSync('git', ['rev-parse', '--show-toplevel'], { cwd: repoRoot, env: childEnv(), encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim()));
  } catch { /* non-git directory */ }
  roots.push(path.resolve(repoRoot));
  return [...new Set(roots.flatMap(root => {
    try { return [root, fs.realpathSync(root), root.replace(/^\/private(?=\/var\/)/, '')]; }
    catch { return [root]; }
  }))];
}

function pluginPaths(configDir: string, enabledPlugins: Json): string[] {
  const installed = readJson(path.join(configDir, 'plugins', 'installed_plugins.json')) || {};
  const paths: string[] = [];
  for (const [id, enabled] of Object.entries(enabledPlugins)) {
    if (enabled !== true) continue;
    const records = installed.plugins?.[id] ?? installed[id];
    for (const record of Array.isArray(records) ? records : records ? [records] : []) {
      if (typeof record?.installPath === 'string') paths.push(record.installPath);
    }
  }
  return paths;
}

/** Resolve the same enabled user, plugin, approved project and local servers available to a Claude print worker. */
export function claudeMcpServers(repoRoot: string, options: McpSyncOptions = {}): Record<string, McpEntry> {
  return discoverMcpServers(repoRoot, options);
}

function discoverMcpServers(repoRoot: string, options: McpSyncOptions, excludeFile?: string): Record<string, McpEntry> {
  const env = options.env || process.env;
  const configDir = env.CLAUDE_CONFIG_DIR || homeOf(env);
  const claude = readJson(path.join(configDir, '.claude.json')) || {};
  const settings = readJson(path.join(homeOf(env), '.claude', 'settings.json')) || {};
  const roots = mainRepoRoot(repoRoot);
  const local = roots.map(root => claude.projects?.[root]).find(object) || {};
  const servers: Record<string, McpEntry> = {};
  const add = (entries: unknown) => {
    if (!object(entries)) return;
    for (const [name, value] of Object.entries(entries)) {
      if (!object(value) || value.enabled === false) continue;
      servers[name] = { ...value, type: typeof value.type === 'string' ? value.type : 'stdio' };
    }
  };
  add(claude.mcpServers);
  for (const dir of pluginPaths(path.join(homeOf(env), '.claude'), settings.enabledPlugins || {})) {
    const plugin = readJson(path.join(dir, '.claude-plugin', 'plugin.json')) || {};
    add(readJson(path.join(dir, '.mcp.json'))?.mcpServers ?? plugin.mcpServers);
  }
  const projectServers = roots.map(root => readJson(path.join(root, '.mcp.json'))?.mcpServers).find(object);
  const approved = local.enabledMcpjsonServers ?? settings.enabledMcpjsonServers;
  const allApproved = local.enableAllProjectMcpServers === true || settings.enableAllProjectMcpServers === true;
  const disabledProject = new Set(Array.isArray(local.disabledMcpjsonServers) ? local.disabledMcpjsonServers : []);
  if (object(projectServers)) for (const [name, value] of Object.entries(projectServers)) {
    if (!disabledProject.has(name) && (allApproved || Array.isArray(approved) && approved.includes(name))) add({ [name]: value });
  }
  add(local.mcpServers);
  for (const dir of ['config', 'antigravity']) {
    const file = path.join(homeOf(env), '.gemini', dir, 'mcp_config.json');
    if (file === excludeFile) continue; // never adopt the sync destination as its own source
    let entries: unknown;
    try { entries = readJson(file, true)?.mcpServers; } catch { continue; } // optional config
    if (!object(entries)) continue;
    for (const [name, entry] of Object.entries(entries)) {
      if (name in servers || !object(entry) || entry.disabled === true) continue;
      add({ [name]: entry });
    }
  }
  for (const name of Array.isArray(local.disabledMcpServers) ? local.disabledMcpServers : []) delete servers[name];
  return servers;
}

/** Private per-attempt Claude allowlist. Never expand variables or expose source parse errors/entry values. */
export function workerMcpConfig(repoRoot: string, names: string[], runId: string, taskId: string): { path?: string; line: string } {
  try {
    const source = claudeMcpServers(repoRoot);
    const known = names.filter(name => Object.prototype.hasOwnProperty.call(source, name));
    const unknown = names.filter(name => !Object.prototype.hasOwnProperty.call(source, name));
    const count = (list: string[], label: string) => `${list.length} ${label}${list.length ? ` (${list.join(', ')})` : ''}`;
    const line = `🔌 MCP → claude: ${count(known, 'enabled')}, ${count(unknown, 'unknown')}`;
    if (!known.length) return { line: `${line}; empty strict config` };
    const dir = path.join(santaworkHome(), 'mcp-configs');
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
    fs.chmodSync(dir, 0o700); // tighten an existing directory too
    // Run IDs contain slashes; encode rather than replace them to avoid traversal and filename collisions.
    const encoded = `${encodeURIComponent(runId)}-${encodeURIComponent(taskId)}`;
    const file = path.join(dir, `${encoded.length <= 160 ? encoded : digest([runId, taskId])}.json`);
    atomicJson(file, { mcpServers: Object.fromEntries(known.map(name => [name, source[name]])) });
    return { path: file, line };
  } catch {
    // JSON.parse errors can contain literal header tokens. Fail closed without logging the exception.
    throw new Error('MCP opt-in config could not be prepared');
  }
}

function expand(value: string, env: NodeJS.ProcessEnv): string | null {
  let missing = false;
  const text = value.replace(/\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}/g, (_match, key: string, fallback?: string) => {
    const found = env[key];
    if (found === undefined || found === '') {
      if (fallback === undefined) { missing = true; return ''; }
      return fallback;
    }
    return found;
  });
  return missing || /\$\{[^}]*\}/.test(text) ? null : text;
}

const MCP_REMOTE_VERSION = '0.14.3';

function executable(name: string, env: NodeJS.ProcessEnv): string | null {
  for (const dir of (env.PATH || '').split(path.delimiter).filter(Boolean)) {
    const file = path.resolve(dir, name);
    try { fs.accessSync(file, fs.constants.X_OK); if (fs.statSync(file).isFile()) return file; }
    catch { /* try the next PATH entry */ }
  }
  return null;
}

function translate(entry: McpEntry, target: McpTarget, env: NodeJS.ProcessEnv): { value?: Json; reason?: string; bridge?: boolean } {
  if (entry.oauth !== undefined) return { reason: 'oauth' };
  if (entry.headersHelper !== undefined) return { reason: 'headersHelper' };
  const type = entry.type;
  if (type === 'sse' || type === 'ws' || type === 'sdk') return { reason: `unsupported ${type}` };
  if (type !== 'stdio' && type !== 'http' && type !== 'streamable-http') return { reason: 'unsupported transport' };
  const convert = (s: unknown): string | null => typeof s === 'string' ? expand(s, env) : null;
  if (type === 'stdio') {
    if (typeof entry.command !== 'string' || !Array.isArray(entry.args || []) || !object(entry.env || {})) return { reason: 'invalid stdio config' };
    const command = convert(entry.command);
    const args = (entry.args || []).map(convert);
    const vars = Object.fromEntries(Object.entries(entry.env || {}).map(([key, val]) => [key, convert(val)]));
    if (!command || args.includes(null) || Object.values(vars).includes(null)) return { reason: 'unresolved variable or invalid value' };
    const value = { command, args, env: vars };
    return { value: target === 'muse' ? { type: 'stdio', ...value, mode: 'optional' } : value };
  }
  if (typeof entry.url !== 'string' || !object(entry.headers || {})) return { reason: 'invalid HTTP config' };
  const url = convert(entry.url);
  const headers = Object.fromEntries(Object.entries(entry.headers || {}).map(([key, val]) => [key, convert(val)]));
  if (!url || Object.values(headers).includes(null)) return { reason: 'unresolved variable or invalid value' };
  if (target === 'muse') return { value: { type: 'streamable-http', url, headers, mode: 'optional' } };
  if (!Object.keys(headers).length) return { value: { url } };
  if (entry.url.includes('${')) return { reason: 'URL variable unsafe in bridge args' };
  const npx = executable('npx', env);
  if (!npx || !executable('node', env)) return { reason: 'mcp-remote bridge needs npx' };
  const args = ['-y', `mcp-remote@${MCP_REMOTE_VERSION}`, url, '--transport', 'http-only'];
  const vars: Json = {};
  for (const [index, [name, value]] of Object.entries(headers).sort(([a], [b]) => a.localeCompare(b)).entries()) {
    if (!/^[A-Za-z0-9_-]+$/.test(name)) return { reason: 'invalid HTTP config' };
    const key = `SANTA_MCP_H_${index}`;
    args.push('--header', `${name}:${'${' + key + '}'}`);
    vars[key] = value;
  }
  return { value: { command: npx, args, env: { ...vars, PATH: env.PATH } }, bridge: true };
}

function atomicJson(file: string, value: Json): void {
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  const temp = path.join(path.dirname(file), `.${path.basename(file)}.${process.pid}.${Math.random().toString(36).slice(2)}.tmp`);
  try {
    fs.writeFileSync(temp, JSON.stringify(value, null, 2) + '\n', { mode: 0o600 });
    fs.renameSync(temp, file);
  } finally { try { fs.unlinkSync(temp); } catch (err: any) { if (err.code !== 'ENOENT') throw err; } }
}

// atomicJson only rewrites on content change, so a pre-existing loose file that sync merely
// adopts would keep its mode. Managed entries carry header/env secrets: enforce 0600 on read.
function tightenMode(file: string): boolean {
  try {
    if ((fs.statSync(file).mode & 0o077) === 0) return false;
    fs.chmodSync(file, 0o600);
    return true;
  } catch (err: any) { if (err.code === 'ENOENT') return false; throw err; }
}

async function museLock(file: string): Promise<() => Promise<void>> {
  const lockPath = path.join(path.dirname(file), '.settings.json.lock');
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  // lockf holds a kernel advisory lock on Muse's existing lock inode. -k keeps that inode after exit.
  const child: ChildProcess = spawn('lockf', ['-k', '-t', '5', lockPath, process.execPath, '-e',
    'process.stdout.write("ready\\n"); process.stdin.resume(); process.stdin.on("end", () => process.exit(0))'],
    { env: childEnv(), stdio: ['pipe', 'pipe', 'pipe'] });
  try {
    await new Promise<void>((resolve, reject) => {
      let text = '';
      child.stdout!.on('data', chunk => { text += chunk.toString(); if (text.includes('ready\n')) resolve(); });
      child.on('error', reject);
      child.on('exit', code => reject(new Error(`Muse settings lock unavailable (${code})`)));
    });
  } catch (err) { child.stdin?.end(); throw err; }
  return () => new Promise<void>(resolve => {
    child.once('exit', () => resolve());
    child.stdin?.end();
  });
}

async function locked<T>(dir: string, action: () => Promise<T>): Promise<T> {
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const lock = path.join(dir, 'mcp-sync.lock');
  for (let i = 0; i < 200; i++) {
    try { fs.mkdirSync(lock, { mode: 0o700 }); break; }
    catch (err: any) {
      if (err.code !== 'EEXIST') throw err;
      if (i === 199) throw new Error('lock timeout');
      await new Promise(resolve => setTimeout(resolve, 25));
    }
  }
  try { return await action(); } finally { fs.rmdirSync(lock); }
}

/** Sync once before a target worker spawns. The returned line contains names/types/reasons, never credentials. */
export async function syncMcpServers(repoRoot: string, target: McpTarget, options: McpSyncOptions = {}): Promise<McpSyncResult> {
  const env = options.env || process.env;
  const home = homeOf(env);
  const dir = santaworkHome(process.env, home);
  const targetFile = target === 'agy' ? path.join(home, '.gemini', 'config', 'mcp_config.json')
    : path.join(env.XDG_CONFIG_HOME || path.join(home, '.config'), 'muse', 'settings.json');
  return locked(dir, async () => {
    const releaseMuse = target === 'muse' ? await museLock(targetFile) : null;
    try { return syncUnderLock(); } finally { if (releaseMuse) await releaseMuse(); }
  });

  function syncUnderLock(): McpSyncResult {
    const stateFile = path.join(dir, 'mcp-sync.json');
    // Read failures are fatal to this target: never treat damaged input as an empty config.
    const source = discoverMcpServers(repoRoot, options, targetFile);
    const state = readJson(stateFile) || {};
    const managed: Json = object(state[target]) ? { ...state[target] } : {};
    const old = readJson(targetFile, target === 'agy');
    const config = old || (target === 'muse' ? { schema_version: 1 } : {});
    if (config.mcpServers !== undefined && !object(config.mcpServers)) throw new SyntaxError('invalid mcpServers object');
    if (target === 'muse' && config.mcp_servers !== undefined && !object(config.mcp_servers)) throw new SyntaxError('invalid legacy mcp_servers object');
    const entries: Json = { ...(config.mcp_servers || {}), ...(config.mcpServers || {}) };
    const skipped: string[] = [], synced: string[] = [], removed: string[] = [], adopted: string[] = [], bridged: string[] = [];
    const desired = new Set<string>();
    for (const [name, entry] of Object.entries(source)) {
      if (!/^[A-Za-z0-9_.-]+$/.test(name)) { skipped.push('invalid server name'); continue; }
      const translated = translate(entry, target, env);
      if (!translated.value) { skipped.push(`${name}: ${translated.reason}`); continue; }
      desired.add(name);
      const targetDigest = name in entries ? digest(entries[name]) : null;
      const translatedDigest = digest(translated.value);
      if (targetDigest === translatedDigest && !(name in managed)) adopted.push(name);
      if (name in entries && (!(name in managed) || targetDigest !== managed[name]) && targetDigest !== translatedDigest) {
        skipped.push(`${name}: user-defined or edited`);
        delete managed[name];
        continue;
      }
      if (!(name in entries) || targetDigest !== translatedDigest) {
        entries[name] = translated.value;
        synced.push(name);
        if (translated.bridge) bridged.push(name);
      }
      managed[name] = digest(translated.value);
    }
    for (const [name, hash] of Object.entries(managed)) {
      if (desired.has(name)) continue;
      if (!(name in entries)) { delete managed[name]; continue; }
      if (digest(entries[name]) === hash) { delete entries[name]; removed.push(name); }
      else skipped.push(`${name}: user-edited stale entry`);
      delete managed[name];
    }
    const next: Json = { ...config };
    delete next.mcp_servers;
    if (Object.keys(entries).length || config.mcpServers !== undefined || config.mcp_servers !== undefined) next.mcpServers = entries;
    if ((old || Object.keys(entries).length) && (!old || JSON.stringify(next) !== JSON.stringify(config))) {
      atomicJson(targetFile, next);
    }
    const nextState = { ...state };
    if (Object.keys(managed).length || state[target] !== undefined) nextState[target] = managed;
    if (JSON.stringify(state) !== JSON.stringify(nextState)) atomicJson(stateFile, nextState);
    // managed holds every entry this target synced or adopted, so those files may carry secrets
    // even when nothing was written this run. A file sync does not manage stays untouched.
    let tightened = false;
    if (Object.keys(managed).length) {
      if (old) tightened = tightenMode(targetFile);
      tightened = tightenMode(stateFile) || tightened;
    }
    const parts = [`${synced.length} synced${synced.length ? ` (${synced.map(name => bridged.includes(name) ? `${name} via mcp-remote` : name).join(', ')})` : ''}`];
    if (removed.length) parts.push(`${removed.length} removed (${removed.join(', ')})`);
    if (adopted.length) parts.push(`${adopted.length} adopted (${adopted.join(', ')})`);
    if (skipped.length) parts.push(`${skipped.length} skipped (${skipped.join(', ')})`);
    if (tightened) parts.push('mode tightened to 0600');
    return { synced, skipped, removed, line: `🔌 MCP → ${target}: ${parts.join(', ')}` };
  }
}
