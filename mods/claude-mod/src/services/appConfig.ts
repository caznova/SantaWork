/**
 * SantaWork per-mod connection config resolver (TypeScript mirror of scripts/mod_config.cjs —
 * keep both in sync). Used by the claude-mod Core services and the shared hook runtime.
 *
 * Resolution precedence for resolveModConnection({ modName, modDir, env, home }):
 *   (a) env: SANTAWORK_SERVER_URL || SANTAWORK_URL, else http://127.0.0.1:<SANTAWORK_PORT || SANTA_DASHBOARD_PORT>
 *       token from SANTAWORK_AUTH_TOKEN
 *   (b) ~/.santawork/mods/<modName>.json, fallback ~/.santawork/mod-config.json
 *   (c) <modDir>/santawork.config.json (checked-in mod default)
 *   (d) { serverUrl: 'http://127.0.0.1:19898', authToken: '', enabled: true }
 * Fields resolve independently; `source` names the origin of serverUrl.
 */
import * as fs from 'node:fs';
import * as os from 'node:os';
import * as path from 'node:path';
import { santaworkHome } from '../supervisor/configBootstrap';

export const DEFAULT_PORT = 19898;
export const DEFAULT_SERVER_URL = `http://127.0.0.1:${DEFAULT_PORT}`;
export const MOD_NAMES = ['claude-mod', 'antigravity-mod', 'codex-mod', 'pi-mod', 'zcode-mod'] as const;
const SAFE_MOD_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

export interface ModConnection {
  serverUrl: string;
  authToken: string;
  enabled: boolean;
  source: 'env' | 'user' | 'shared' | 'mod' | 'default';
}

/** Strip trailing slashes; accept only valid http(s) URLs. Returns null when invalid. */
export function normalizeServerUrl(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const url = raw.trim().replace(/\/+$/, '');
  if (!/^https?:\/\//i.test(url)) return null;
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
    return url;
  } catch {
    return null;
  }
}

function readConfigFile(file: string): Record<string, unknown> | null {
  try {
    const config = JSON.parse(fs.readFileSync(file, 'utf8'));
    return config && typeof config === 'object' && !Array.isArray(config) ? config : null;
  } catch {
    return null;
  }
}

function userModConfigPath(modName: string, home: string): string {
  return path.join(home, 'mods', `${modName}.json`);
}

function sharedUserConfigPath(home: string): string {
  return path.join(home, 'mod-config.json');
}

type Field<T> = { value: T; source: ModConnection['source'] };

function fromFile(config: Record<string, unknown> | null, source: ModConnection['source'])
  : { serverUrl?: Field<string>; authToken?: Field<string>; enabled?: Field<boolean> } {
  const out: { serverUrl?: Field<string>; authToken?: Field<string>; enabled?: Field<boolean> } = {};
  if (!config) return out;
  const url = normalizeServerUrl(config.server_url ?? config.serverUrl);
  if (url) out.serverUrl = { value: url, source };
  const token = typeof config.auth_token === 'string' ? config.auth_token
    : typeof config.authToken === 'string' ? config.authToken : '';
  if (token) out.authToken = { value: token.trim(), source };
  if (typeof config.enabled === 'boolean') out.enabled = { value: config.enabled, source };
  return out;
}

export function resolveModConnection(opts: { modName?: string; modDir?: string; env?: NodeJS.ProcessEnv; home?: string } = {}): ModConnection {
  const { modName = 'claude-mod', modDir = '', env = process.env } = opts;
  if (!SAFE_MOD_NAME.test(String(modName))) throw new Error(`invalid mod name: ${modName}`);
  const userHome = santaworkHome(env, opts.home);
  // Highest precedence first: later fills never overwrite an already-resolved field.
  const found: { serverUrl?: Field<string>; authToken?: Field<string>; enabled?: Field<boolean> } = {};
  const take = (entries: ReturnType<typeof fromFile> | { serverUrl?: Field<string> }) => {
    for (const [key, entry] of Object.entries(entries)) (found as any)[key] ??= entry;
  };
  const portRaw = env.SANTAWORK_PORT || env.SANTA_DASHBOARD_PORT;
  take(fromFile({ server_url: env.SANTAWORK_SERVER_URL || env.SANTAWORK_URL, auth_token: env.SANTAWORK_AUTH_TOKEN }, 'env'));
  if (portRaw) {
    const url = normalizeServerUrl(`http://127.0.0.1:${portRaw}`);
    if (url) take({ serverUrl: { value: url, source: 'env' } });
  }
  take(fromFile(readConfigFile(userModConfigPath(modName, userHome)), 'user'));
  take(fromFile(readConfigFile(sharedUserConfigPath(userHome)), 'shared'));
  if (modDir) take(fromFile(readConfigFile(path.join(modDir, 'santawork.config.json')), 'mod'));
  return {
    serverUrl: found.serverUrl?.value ?? DEFAULT_SERVER_URL,
    authToken: found.authToken?.value ?? '',
    enabled: found.enabled?.value ?? true,
    source: found.serverUrl?.source ?? 'default',
  };
}

/** The SantaWork App connection used by Core services (this mod: claude-mod). */
export function resolveAppConnection(env: NodeJS.ProcessEnv = process.env, home?: string): ModConnection {
  const modName = env.SANTA_MOD_NAME || 'claude-mod';
  return resolveModConnection({ modName, modDir: defaultModDir(modName), env, home });
}

function defaultModDir(modName: string): string {
  return path.resolve(__dirname, '../../../../mods', modName);
}

/** Write ~/.santawork/mods/<modName>.json (dir 0700, file 0600). */
export function writeUserModConfig(modName: string, config: { serverUrl: string; authToken?: string; enabled?: boolean },
                                   home: string = process.env.HOME || os.homedir()): string {
  if (!SAFE_MOD_NAME.test(String(modName))) throw new Error(`invalid mod name: ${modName}`);
  const url = normalizeServerUrl(config.serverUrl);
  if (!url) throw new Error(`invalid server_url: ${config.serverUrl}`);
  const authToken = config.authToken ?? '';
  if (typeof authToken !== 'string') throw new Error('auth_token must be a string');
  const santaDir = santaworkHome(process.env, home);
  const dir = path.join(santaDir, 'mods');
  fs.mkdirSync(santaDir, { recursive: true, mode: 0o700 });
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  fs.chmodSync(santaDir, 0o700);
  fs.chmodSync(dir, 0o700);
  const file = userModConfigPath(modName, santaDir);
  fs.writeFileSync(file, JSON.stringify({ mod: modName, server_url: url, auth_token: authToken, enabled: config.enabled !== false }, null, 2) + '\n', { mode: 0o600 });
  fs.chmodSync(file, 0o600);
  return file;
}

/** Headers for SantaWork App requests: sent only when a token is configured. */
export function authHeaders(authToken: string): Record<string, string> {
  return authToken ? { Authorization: `Bearer ${authToken}`, 'X-SantaWork-Token': authToken } : {};
}

const USAGE = 'usage: mod-config [--mod <claude-mod|antigravity-mod|codex-mod|pi-mod|zcode-mod|all>] [--url <http(s)://...>] [--token <tok>] [--json]';

/** CLI subcommand: view or set the SantaWork server URL for one or all mods. */
export function runModConfigCli(args: string[], out: (line: string) => void = console.log): number {
  const opts: { mod: string; url?: string; token?: string; json: boolean } = { mod: 'claude-mod', json: false };
  for (let i = 0; i < args.length; i += 1) {
    const a = args[i];
    if ((a === '--mod' || a === '--url' || a === '--token') && !args[i + 1]) { out(USAGE); return 2; }
    if (a === '--mod') opts.mod = args[++i];
    else if (a === '--url') opts.url = args[++i];
    else if (a === '--token') opts.token = args[++i];
    else if (a === '--json') opts.json = true;
    else { out(USAGE); return 2; }
  }
  const mods = opts.mod === 'all' ? [...MOD_NAMES] : [opts.mod];
  if (mods.some(m => !(MOD_NAMES as readonly string[]).includes(m))) { out(`mod-config: unknown mod "${opts.mod}" (known: ${MOD_NAMES.join(', ')}, all)`); return 2; }
  const home = process.env.HOME || os.homedir();
  const rows: Array<ModConnection & { mod: string; userConfig: string }> = [];
  try {
    for (const mod of mods) {
      const userConfig = userModConfigPath(mod, santaworkHome(process.env, home));
      if (opts.url !== undefined || opts.token !== undefined) {
        const existing = readConfigFile(userConfig) || {};
        const merged = resolveModConnection({ modName: mod, modDir: defaultModDir(mod), env: { SANTAWORK_HOME: process.env.SANTAWORK_HOME }, home });
        writeUserModConfig(mod, {
          serverUrl: opts.url ?? merged.serverUrl,
          authToken: opts.token ?? (typeof existing.auth_token === 'string' ? existing.auth_token : merged.authToken),
          enabled: typeof existing.enabled === 'boolean' ? existing.enabled : merged.enabled,
        }, home);
      }
      rows.push({ mod, userConfig, ...resolveModConnection({ modName: mod, modDir: defaultModDir(mod), env: process.env, home }) });
    }
  } catch (err) {
    out(`mod-config: ${err instanceof Error ? err.message : String(err)}`);
    return 1;
  }
  if (opts.json) out(JSON.stringify({ mods: rows.map(({ mod, serverUrl, authToken, enabled, source, userConfig }) =>
    ({ mod, serverUrl, authToken, enabled, source, userConfig })) }, null, 2));
  else for (const row of rows) out(`${row.mod}\t${row.serverUrl}\t(${row.source}${row.enabled ? '' : ', disabled'})`);
  return 0;
}
