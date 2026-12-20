import { childEnv } from './workerSecrets';
import * as childProcess from 'child_process';
import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { randomUUID } from 'crypto';
import { CustomProviderConfig, ModelBadge } from '../types';
import { isAuthFailure, MAX_LIVE_LOG_LINE_CHARS, NdjsonLog, PER_MODEL_CREDENTIAL_ERROR, StreamJsonLog, short, terminalApiError } from './workerOutput';
import { configuredCliPath, customProviderSecret, findCustomProvider, gatewayToken, meshMasterServicesHost, providerServerUrl } from './ninerouterEnv';
import { santaworkHome } from './configBootstrap';

const ORIGINAL_SPAWN = childProcess.spawn;

/** Custom-provider models share a selectable local CLI (pi or maki). */
export type DefaultSwarmCli = 'pi' | 'maki';
/** Native CLIs run only for their own provider id: agy, muse, claude and codex (subscription logins). */
export type NativeCliProvider = 'agy' | 'muse' | 'claude' | 'codex';
export type WorkerCli = DefaultSwarmCli | NativeCliProvider;

/** One parser for engine_policy.default_cli (modelRouter + supervisorBridge): unknown values mean maki. */
export function parseDefaultSwarmCli(value: unknown): DefaultSwarmCli {
  return value === 'pi' ? 'pi' : 'maki';
}

export function cliFor(badge: Pick<ModelBadge, 'provider'>, defaultCli: DefaultSwarmCli = 'maki'): WorkerCli {
  return badge.provider === 'agy' || badge.provider === 'muse' || badge.provider === 'claude' || badge.provider === 'codex'
    ? badge.provider : defaultCli;
}

function executable(file: string): boolean {
  try { fs.accessSync(file, fs.constants.X_OK); return fs.statSync(file).isFile(); } catch { return false; }
}

/**
 * SANTA_<CLI>_BIN, then engine_policy.cli_paths[cli], then PATH, then ~/.local/bin/<cli> (the installer's
 * default). A configured path is authoritative: when it is not executable it is returned as is, so
 * has*Binary reports false instead of silently launching another binary.
 */
function resolveAnyBinary(cli: string, fromEnv: string | undefined, configured: string | undefined, env: NodeJS.ProcessEnv): string {
  if (fromEnv) return path.resolve(fromEnv);
  if (configured) return path.resolve(configured);
  for (const dir of (env.PATH || '').split(path.delimiter).filter(Boolean)) {
    const candidate = path.resolve(dir, cli);
    if (executable(candidate)) return candidate;
  }
  const local = path.join(env.HOME || os.homedir(), '.local', 'bin', cli);
  return executable(local) ? local : cli;
}

function resolveCliBinary(cli: 'pi' | 'maki', env: NodeJS.ProcessEnv): string {
  const fromEnv = cli === 'pi' ? env.SANTA_PI_BIN : env.SANTA_MAKI_BIN;
  return resolveAnyBinary(cli, fromEnv, configuredCliPath(cli, env), env);
}

export function resolveClaudeBinary(env: NodeJS.ProcessEnv = process.env): string {
  return resolveAnyBinary('claude', env.SANTA_CLAUDE_BIN, undefined, env);
}

export function resolveCodexBinary(env: NodeJS.ProcessEnv = process.env): string {
  return resolveAnyBinary('codex', env.SANTA_CODEX_BIN, undefined, env);
}

export function hasCodexBinary(env: NodeJS.ProcessEnv = process.env): boolean {
  const resolved = resolveCodexBinary(env);
  return resolved !== 'codex' && executable(resolved);
}

export function resolvePiBinary(env: NodeJS.ProcessEnv = process.env): string {
  return resolveCliBinary('pi', env);
}

export function hasPiBinary(env: NodeJS.ProcessEnv = process.env): boolean {
  const resolved = resolvePiBinary(env);
  return resolved !== 'pi' && executable(resolved);
}

export function resolveMakiBinary(env: NodeJS.ProcessEnv = process.env): string {
  return resolveCliBinary('maki', env);
}

export function hasMakiBinary(env: NodeJS.ProcessEnv = process.env): boolean {
  const resolved = resolveMakiBinary(env);
  return resolved !== 'maki' && executable(resolved);
}

export function resolveEffectiveDefaultCli(requested: DefaultSwarmCli, env: NodeJS.ProcessEnv = process.env): {
  cli: DefaultSwarmCli; fallbackWarning?: string;
} {
  if (requested === 'maki' && !hasMakiBinary(env) && hasPiBinary(env)) {
    return { cli: 'pi', fallbackWarning: '⚠️ default_cli is maki, but maki binary is not installed on this host; falling back to pi' };
  }
  if (requested === 'pi' && !hasPiBinary(env) && hasMakiBinary(env)) {
    return { cli: 'maki', fallbackWarning: '⚠️ default_cli is pi, but pi binary is not installed on this host; falling back to maki' };
  }
  return { cli: requested };
}

/** Claude Subscription model catalog (badge provider `claude`); override via SANTAWORK_CLAUDE_MODELS. */
export const CLAUDE_SUBSCRIPTION_MODELS: readonly string[] =
  ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2', 'opus', 'sonnet', 'fable', 'haiku'];

export function getClaudeSubscriptionModels(env: NodeJS.ProcessEnv = process.env): string[] {
  const override = (env.SANTAWORK_CLAUDE_MODELS || '').trim();
  return override ? override.split(',').map(s => s.trim()).filter(Boolean) : [...CLAUDE_SUBSCRIPTION_MODELS];
}

export const CODEX_FALLBACK_MODELS: readonly string[] =
  ['gpt-6.3-astra', 'gpt-6.2-astra', 'gpt-6.2-sol', 'gpt-6.1-terra', 'gpt-6.1-sol', 'gpt-6-astra', 'gpt-6-sol', 'gpt-6-luna', 'gpt-5.6-luna'];

export function getCodexSubscriptionModels(env: NodeJS.ProcessEnv = process.env, home?: string): string[] {
  const override = (env.SANTAWORK_CODEX_MODELS || '').trim();
  if (override) return override.split(',').map(s => s.trim()).filter(Boolean);
  const codexDir = (env.CODEX_HOME || '').trim() || path.join(home || env.HOME || os.homedir(), '.codex');
  try {
    const raw = JSON.parse(fs.readFileSync(path.join(codexDir, 'models_cache.json'), 'utf8'));
    const models = (Array.isArray(raw?.models) ? raw.models : [])
      .filter((m: any) => m && m.visibility === 'list' && typeof m.slug === 'string' && /^[A-Za-z0-9][\w.\-\[\]]*$/.test(m.slug.trim()))
      .map((m: any) => m.slug.trim());
    if (models.length) return [...new Set<string>(models)];
  } catch { /* fallback below */ }
  return [...CODEX_FALLBACK_MODELS];
}

function optionalConfig(file: string): any {
  try { return JSON.parse(fs.readFileSync(file, 'utf8')); } catch (err: any) {
    if (err.code === 'ENOENT') return {};
    // Don't include parse errors: their messages may quote a credential from the file.
    throw new Error(`Cannot read Pi worker configuration: ${file}`);
  }
}

type PiApi = 'anthropic-messages' | 'openai-responses' | 'openai-completions';

interface WorkerEndpoint {
  /** model id */
  id: string;
  /** provider slug: the custom provider's id (Pi `--provider`, Maki `<slug>/<model>`) */
  providerSlug: string;
  api: PiApi;
  baseUrl: string;
  gatewayKey?: string;
}

const MAKI_CODEC: Record<PiApi, 'anthropic' | 'openai-responses' | 'openai'> = {
  'anthropic-messages': 'anthropic',
  'openai-responses': 'openai-responses',
  'openai-completions': 'openai',
};

/** api_format auto-detection when a custom provider omits it. */
function detectApiFormat(id: string): PiApi {
  return /^(?:(?:cx|openai)\/)?(?:gpt-|o[134]-|codex)/i.test(id) ? 'openai-responses' : 'anthropic-messages';
}

/**
 * The endpoint a gateway-model worker (pi or maki) talks to. A configured custom provider wins:
 * its proxy routes through SantaWork's per-provider gateway, otherwise its own base_url with the
 * api_key from provider-secrets.json / SANTAWORK_PROVIDER_KEY_<UPPER_ID> (never written to disk).
 * Unconfigured providers keep the legacy settings/env gateway as a fallback.
 */
function resolveWorkerEndpoint(model: ModelBadge, home: string, env: NodeJS.ProcessEnv,
                               opts: { settingsPath?: string; customProvider?: CustomProviderConfig | null }): WorkerEndpoint {
  const id = launchModel(model).model;
  const custom = opts.customProvider ?? findCustomProvider(model.provider, env, home);
  if (custom) {
    const api = custom.api_format || detectApiFormat(id);
    const viaGateway = Boolean((Array.isArray(custom.proxy_ids) && custom.proxy_ids.length > 0)
      || (custom.proxy?.enabled && custom.proxy?.url)) || env.SANTAWORK_USE_PROVIDER_GATEWAY === '1';
    const baseUrl = viaGateway ? `${providerServerUrl(env, home)}/api/provider-gateway/${custom.id}` : custom.base_url;
    const gatewayKey = viaGateway ? gatewayToken(env) : customProviderSecret(custom.id, env).api_key;
    return { id, providerSlug: custom.id, api, baseUrl: String(baseUrl).replace(/\/+$/, ''), gatewayKey };
  }
  const piHome = path.join(home, '.pi', 'agent');
  const settings = optionalConfig(opts.settingsPath || path.join(home, '.claude', 'settings.json'))?.env || {};
  const base = settings.ANTHROPIC_BASE_URL || env.ANTHROPIC_BASE_URL
    || optionalConfig(path.join(piHome, 'models.json'))?.providers?.['9router']?.baseUrl || 'http://127.0.0.1:20128';
  const gatewayKey = settings.ANTHROPIC_AUTH_TOKEN || env.ANTHROPIC_AUTH_TOKEN;
  const api = detectApiFormat(id);
  const cleanBase = String(base).replace(/\/+$/, '').replace(/\/v1$/, '');
  return { id, providerSlug: model.provider || 'a', api, baseUrl: cleanBase + (api === 'anthropic-messages' ? '' : '/v1'), gatewayKey };
}

export function preparePiAgentDir(model: ModelBadge, opts: {
  home?: string; env?: NodeJS.ProcessEnv; mcpConfigPath?: string; settingsPath?: string;
  customProvider?: CustomProviderConfig | null;
} = {}): { agentDir: string; gatewayKey?: string } {
  const env = opts.env || process.env, home = opts.home || env.HOME || os.homedir();
  const piHome = path.join(home, '.pi', 'agent');
  const ep = resolveWorkerEndpoint(model, home, env, opts);
  const provider = { baseUrl: ep.baseUrl, api: ep.api, authHeader: true, apiKey: '$SANTA_PI_GATEWAY_KEY', models: [{ id: ep.id, name: ep.id, reasoning: true, input: ['text', 'image'],
    cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: ep.id.includes('[1m]') ? 1000000 : 200000,
    maxTokens: 32000 }] };
  const parent = path.join(santaworkHome(env, home), 'pi-workers');
  let agentDir = path.join(parent, randomUUID());
  try {
    fs.mkdirSync(parent, { recursive: true, mode: 0o700 });
    fs.mkdirSync(agentDir, { mode: 0o700 });
  } catch {
    agentDir = fs.mkdtempSync(path.join(os.tmpdir(), 'santa-pi-'));
    fs.chmodSync(agentDir, 0o700);
  }
  try {
    fs.writeFileSync(path.join(agentDir, 'models.json'), JSON.stringify({ providers: { [ep.providerSlug]: provider } }), { mode: 0o600 });
    if (opts.mcpConfigPath) {
      const { mcpServers } = JSON.parse(fs.readFileSync(opts.mcpConfigPath, 'utf8'));
      if (!mcpServers || typeof mcpServers !== 'object' || Array.isArray(mcpServers)) throw new Error('Invalid scoped MCP config');
      fs.writeFileSync(path.join(agentDir, 'mcp.json'), JSON.stringify({ mcpServers }), { mode: 0o600 });
    }
    for (const name of ['auth.json', 'bin']) {
      const source = path.join(piHome, name);
      try { if (fs.existsSync(source)) fs.symlinkSync(source, path.join(agentDir, name)); } catch { /* optional host resources */ }
    }
    return { agentDir, gatewayKey: ep.gatewayKey };
  } catch (err) {
    fs.rmSync(agentDir, { recursive: true, force: true });
    throw err;
  }
}

/** JSON string escapes are valid TOML basic-string escapes. */
const tomlString = (value: string): string => JSON.stringify(value);

/** A double-quoted Lua string literal: quotes/backslashes escaped, control bytes as 3-digit decimal escapes. */
function luaQuote(value: string): string {
  let out = '"';
  for (const ch of value) {
    const code = ch.codePointAt(0)!;
    if (ch === '"' || ch === '\\') out += `\\${ch}`;
    else if (code < 0x20 || code === 0x7f) out += `\\${String(code).padStart(3, '0')}`;
    else out += ch; // UTF-8 passes through Lua strings untouched
  }
  return `${out}"`;
}

function tomlKey(name: string): string {
  return /^[A-Za-z0-9_-]+$/.test(name) ? name : tomlString(name);
}

function tomlInlineTable(record: Record<string, unknown>): string {
  return `{ ${Object.entries(record).map(([k, v]) => `${tomlKey(k)} = ${tomlString(String(v))}`).join(', ')} }`;
}

/** host:port (or host) of a URL, for Maki's net_hosts / allowed_private_hosts. */
function hostOf(url: string): string | undefined {
  try {
    const u = new URL(url);
    return u.port ? `${u.hostname}:${u.port}` : u.hostname;
  } catch { return undefined; }
}

const MAKI_EFFORTS: readonly string[] = ['minimal', 'low', 'medium', 'high', 'xhigh', 'max'];

/**
 * Maki server names must be ASCII alphanumerics + hyphens (no dots). Map other names deterministically and keep
 * them unique; the original name is lost only for names Maki itself would refuse.
 */
function makiServerName(name: string, used: Set<string>): string {
  const base = name.replace(/[^A-Za-z0-9-]+/g, '-').replace(/^-+|-+$/g, '') || 'server';
  let candidate = base, i = 2;
  while (used.has(candidate)) candidate = `${base}-${i++}`;
  used.add(candidate);
  return candidate;
}

/** Claude-style { mcpServers } → Maki mcp.toml ([mcp.<name>] command/environment or url/headers, timeout). */
export function makiMcpToml(mcpServers: Record<string, any>): string {
  const used = new Set<string>(), sections: string[] = [];
  for (const [name, entry] of Object.entries(mcpServers)) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) throw new Error('Invalid scoped MCP config');
    const lines = [`[mcp.${makiServerName(name, used)}]`];
    const type = typeof entry.type === 'string' ? entry.type : (entry.url ? 'http' : 'stdio');
    if (type === 'stdio') {
      if (typeof entry.command !== 'string' || !entry.command) throw new Error('Invalid scoped MCP config');
      const args = Array.isArray(entry.args) ? entry.args.map(String) : [];
      lines.push(`command = [${[entry.command, ...args].map(tomlString).join(', ')}]`);
      if (entry.env && typeof entry.env === 'object') lines.push(`environment = ${tomlInlineTable(entry.env)}`);
    } else {
      if (typeof entry.url !== 'string' || !entry.url) throw new Error('Invalid scoped MCP config');
      lines.push(`url = ${tomlString(entry.url)}`);
      if (entry.headers && typeof entry.headers === 'object') lines.push(`headers = ${tomlInlineTable(entry.headers)}`);
    }
    const timeout = Number(entry.timeout ?? entry.startup_timeout);
    if (Number.isInteger(timeout) && timeout > 0) lines.push(`timeout = ${timeout}`);
    sections.push(lines.join('\n'));
  }
  return sections.length ? `${sections.join('\n\n')}\n` : '';
}

function makiPluginSource(explicit?: string): string {
  const candidates = [explicit, path.join(__dirname, 'makiWorkerPlugin.lua'),
    path.resolve(__dirname, '..', '..', 'src', 'supervisor', 'makiWorkerPlugin.lua')].filter(Boolean) as string[];
  const found = candidates.find(file => fs.existsSync(file));
  if (!found) throw new Error('Maki worker plugin (makiWorkerPlugin.lua) not found; rebuild claude-mod');
  return found;
}

export interface MakiAgentDir {
  rootDir: string; configHome: string; stateHome: string; dataHome: string; serverUrl: string; gatewayKey?: string; allowedSkills: string[];
}

/**
 * Private per-attempt XDG tree for a Maki worker: cfg/maki/{init.lua,providers.toml,plugin.toml,lua/santa_worker.lua,
 * mcp.toml?,skills/?}. The gateway key is never written: init.lua's auth() reads SANTA_MAKI_GATEWAY_KEY.
 */
export function prepareMakiAgentDir(model: ModelBadge, opts: {
  home?: string; env?: NodeJS.ProcessEnv; mcpConfigPath?: string; settingsPath?: string; skillFolderPath?: string;
  makiPluginPath?: string; customProvider?: CustomProviderConfig | null;
} = {}): MakiAgentDir {
  const env = opts.env || process.env, home = opts.home || env.HOME || os.homedir();
  const ep = resolveWorkerEndpoint(model, home, env, opts);
  const codec = MAKI_CODEC[ep.api];
  const providerBaseUrl = ep.baseUrl;
  const id = ep.id;
  const contextWindow = id.includes('[1m]') ? 1000000 : 200000;
  const effort = launchModel(model).effort;
  const serverUrl = providerServerUrl(env, home);
  const meshHost = meshMasterServicesHost(env, home);
  const serverPort = (() => { try { return new URL(serverUrl).port || '19898'; } catch { return '19898'; } })();
  const meshServerHost = meshHost && meshHost !== '127.0.0.1' && meshHost !== 'localhost' ? `${meshHost}:${serverPort}` : undefined;
  const hosts = [...new Set([hostOf(providerBaseUrl), hostOf(serverUrl), meshServerHost]
    .filter((h): h is string => !!h))];

  const parent = path.join(santaworkHome(env, home), 'maki-workers');
  let rootDir = path.join(parent, randomUUID());
  try {
    fs.mkdirSync(parent, { recursive: true, mode: 0o700 });
    fs.mkdirSync(rootDir, { mode: 0o700 });
  } catch {
    rootDir = fs.mkdtempSync(path.join(os.tmpdir(), 'santa-maki-'));
    fs.chmodSync(rootDir, 0o700);
  }
  const configHome = path.join(rootDir, 'cfg'), stateHome = path.join(rootDir, 'state'), dataHome = path.join(rootDir, 'data');
  const makiDir = path.join(configHome, 'maki');
  const write = (file: string, text: string) => fs.writeFileSync(path.join(makiDir, file), text, { mode: 0o600 });
  try {
    for (const dir of [configHome, makiDir, path.join(makiDir, 'lua'), stateHome, dataHome]) fs.mkdirSync(dir, { mode: 0o700 });
    // Maki only sends plugin auth() credentials over plain HTTP to an origin the user declared here.
    write('providers.toml', `[${tomlKey(ep.providerSlug)}]\nbase_url = ${tomlString(providerBaseUrl)}\n`);
    write('plugin.toml', ['[permissions]', 'env = true', 'fs_read = true', 'run = true', 'session_read = true',
      'session_write = true', 'net = true', `net_hosts = [${hosts.map(tomlString).join(', ')}]`, ''].join('\n'));
    fs.copyFileSync(makiPluginSource(opts.makiPluginPath), path.join(makiDir, 'lua', 'santa_worker.lua'));
    fs.chmodSync(path.join(makiDir, 'lua', 'santa_worker.lua'), 0o600);
    const authHeaders = codec === 'anthropic'
      ? "{ authorization = 'Bearer ' .. token, ['x-api-key'] = token }" : "{ authorization = 'Bearer ' .. token }";
    write('init.lua', [
      '-- Generated by SantaClaude for one swarm worker attempt. No credentials on disk.',
      `local model_id = ${luaQuote(id)}`,
      'maki.provider.register({',
      `  slug = ${luaQuote(ep.providerSlug)},`,
      `  display_name = ${luaQuote(ep.providerSlug)},`,
      `  codec = ${luaQuote(codec)},`,
      `  family = ${luaQuote(codec === 'anthropic' ? 'generic' : 'gpt')},`,
      '  accepts_arbitrary_models = true,',
      `  context_window = ${contextWindow},`,
      '  max_output_tokens = 32000,',
      '  models = {',
      `    { prefixes = { model_id }, supports_vision = true, supports_thinking = true, context_window = ${contextWindow}, max_output_tokens = 32000 },`,
      '  },',
      '  -- The model is fixed per attempt: no discovery round-trip to the gateway at startup.',
      '  list_models = function() return { { id = model_id } } end,',
      '  auth = function()',
      "    local token = maki.uv.os_getenv('SANTA_MAKI_GATEWAY_KEY')",
      "    -- Missing key: send no credentials; the gateway's 401 surfaces as the worker's auth failure.",
      "    if token == nil or token == '' then return { headers = {} } end",
      `    return { headers = ${authHeaders} }`,
      '  end,',
      '})',
      'maki.setup({',
      '  always_yolo = true,',
      ...(MAKI_EFFORTS.includes(effort) ? [`  always_thinking = ${luaQuote(effort)},`] : []),
      '  instructions = { files = {} },',
      `  net = { allowed_private_hosts = { ${hosts.map(luaQuote).join(', ')} } },`,
      '  plugins = { skill = { plugin_dev = false } },',
      '})',
      "require('santa_worker')",
      '',
    ].join('\n'));
    if (opts.mcpConfigPath) {
      const { mcpServers } = JSON.parse(fs.readFileSync(opts.mcpConfigPath, 'utf8'));
      if (!mcpServers || typeof mcpServers !== 'object' || Array.isArray(mcpServers)) throw new Error('Invalid scoped MCP config');
      const toml = makiMcpToml(mcpServers);
      if (toml) write('mcp.toml', toml);
    }
    const allowedSkills: string[] = [];
    if (opts.skillFolderPath && fs.existsSync(opts.skillFolderPath)) {
      const skillsDir = path.join(makiDir, 'skills');
      for (const entry of fs.readdirSync(opts.skillFolderPath, { withFileTypes: true })) {
        const source = path.join(opts.skillFolderPath, entry.name);
        if (!/^[A-Za-z0-9._-]+$/.test(entry.name) || !fs.existsSync(path.join(source, 'SKILL.md'))) continue;
        if (!fs.statSync(source).isDirectory()) continue;
        fs.mkdirSync(skillsDir, { recursive: true, mode: 0o700 });
        fs.symlinkSync(path.resolve(source), path.join(skillsDir, entry.name), 'dir');
        allowedSkills.push(skillName(path.join(source, 'SKILL.md'), entry.name));
      }
    }
    return { rootDir, configHome, stateHome, dataHome, serverUrl, gatewayKey: ep.gatewayKey, allowedSkills };
  } catch (err) {
    fs.rmSync(rootDir, { recursive: true, force: true });
    throw err;
  }
}

/** Maki names a skill by its frontmatter `name:` (else its folder); the allowlist must use the same name. */
function skillName(skillMd: string, fallback: string): string {
  try {
    const text = fs.readFileSync(skillMd, 'utf8');
    const fm = text.match(/^\s*---\n([\s\S]*?)\n---/);
    const m = fm?.[1].match(/^name:\s*['"]?([^'"\n]+?)['"]?\s*$/m);
    return m ? m[1].trim() : fallback;
  } catch { return fallback; }
}

/** Reasoning tier at the end of a legacy agy/muse model id: "gemini-4-argon-medium", "muse-wonder-1.0-high". */
export const NAMED_EFFORT = /-(minimal|low|medium|high|xhigh|max)$/;

/**
 * Every pool stores agy and muse model ids as BASE names without an effort suffix ("gemini-4-argon",
 * "claude-opus-5-5", "muse-wonder-1.0"); claude (`a`) ids are kept as-is.
 */
export function stripEffortSuffix(provider: string, model: string): string {
  return provider === 'agy' || provider === 'muse' ? model.replace(NAMED_EFFORT, '') : model;
}

/**
 * Reconstruct the CLI-specific model argument and effort flag at launch from the base model + effective effort:
 *  - claude (`a`): keeps its id and receives `--effort <e>`
 *  - muse: gets the base id and `--reasoning-effort <e>`
 *  - agy: gets `<base>-<e>`
 */
export function launchModel(badge: Pick<ModelBadge, 'provider' | 'model' | 'effort'>): {
  cli: WorkerCli;
  base: string;
  model: string;
  effort: ModelBadge['effort'];
} {
  const cli = cliFor(badge);
  const base = stripEffortSuffix(badge.provider, badge.model);
  const effort = badge.effort || 'medium';
  const model = cli === 'agy' ? `${base}-${effort}` : base;
  return { cli, base, model, effort };
}

export interface AgyModelsResult {
  ok: boolean;
  models: Set<string>;
  reason?: string;
}

let customAgyModelsLoader: (() => AgyModelsResult) | null = null;
let cachedAgyModels: AgyModelsResult | null = null;
let cachedAgyPath: string | undefined;

export function setAgyModelsForTest(
  loader: (() => AgyModelsResult) | Set<string> | string[] | null,
): void {
  if (loader === null) {
    customAgyModelsLoader = null;
  } else if (typeof loader === 'function') {
    customAgyModelsLoader = loader;
  } else {
    const set = loader instanceof Set ? loader : new Set(loader);
    customAgyModelsLoader = () => ({ ok: true, models: set });
  }
  cachedAgyModels = null;
  cachedAgyPath = undefined;
}

export function resetAgyModelsCache(): void {
  cachedAgyModels = null;
  cachedAgyPath = undefined;
}

export function parseAgyModelsOutput(stdout: string): Set<string> {
  const models = new Set<string>();
  for (const raw of (stdout || '').split(/\r?\n/)) {
    if (raw.includes('\t')) {
      const [mid, label] = raw.split('\t');
      const id = (mid || '').trim();
      if (label && /^[A-Za-z0-9][\w.\-\[\]]*$/.test(id)) models.add(id);
    } else {
      const id = raw.trim();
      if (/^[A-Za-z0-9][\w.\-\[\]]*-(minimal|low|medium|high|xhigh|max)$/.test(id)) {
        models.add(id);
      }
    }
  }
  return models;
}

/**
 * Learn agy's available `<base>-<effort>` model ids from `agy models` once per runner process (~10s timeout).
 * Injectable via `setAgyModelsForTest` or `SANTA_AGY_MODELS` for tests.
 */
export function getAgyModels(): AgyModelsResult {
  if (customAgyModelsLoader) {
    if (!cachedAgyModels) cachedAgyModels = customAgyModelsLoader();
    return cachedAgyModels;
  }
  const envOverride = process.env.SANTA_AGY_MODELS;
  if (envOverride !== undefined) {
    if (envOverride === 'FAIL') return { ok: false, models: new Set(), reason: 'SANTA_AGY_MODELS=FAIL' };
    const list = envOverride.split(/[,\n]/).map(s => s.trim()).filter(Boolean);
    return { ok: true, models: new Set(list) };
  }
  if (childProcess.spawn !== ORIGINAL_SPAWN) {
    return { ok: false, models: new Set(), reason: 'in-process spawn mock active' };
  }
  const currentPath = process.env.PATH;
  if (cachedAgyModels && cachedAgyPath === currentPath) {
    return cachedAgyModels;
  }
  cachedAgyPath = currentPath;
  try {
    const res = childProcess.spawnSync('agy', ['models'], { env: childEnv(), encoding: 'utf8', timeout: 10000 });
    if (res.error) {
      cachedAgyModels = { ok: false, models: new Set(), reason: res.error.message };
      return cachedAgyModels;
    }
    if (res.status !== 0) {
      const stderr = (res.stderr || '').trim();
      cachedAgyModels = { ok: false, models: new Set(), reason: stderr || `exit ${res.status}` };
      return cachedAgyModels;
    }
    const models = parseAgyModelsOutput(res.stdout || '');
    if (models.size === 0) {
      cachedAgyModels = { ok: false, models: new Set(), reason: 'no models listed' };
      return cachedAgyModels;
    }
    cachedAgyModels = { ok: true, models };
    return cachedAgyModels;
  } catch (err: any) {
    cachedAgyModels = { ok: false, models: new Set(), reason: err?.message || String(err) };
    return cachedAgyModels;
  }
}

/** Muse has no `models` subcommand (1.4.9). Read only its public provider catalog, never auth/config. */
export function getMuseModels(): AgyModelsResult {
  const dataHome = process.env.XDG_DATA_HOME || path.join(os.homedir(), '.local', 'share');
  const dir = path.join(dataHome, 'muse', 'model-catalog');
  try {
    const files = fs.readdirSync(dir).filter(name => /^6d657461__.*\.json$/.test(name));
    // Do not union profiles: access to one profile's model does not imply access in another.
    if (files.length !== 1) return { ok: false, models: new Set(), reason: 'missing or ambiguous Muse catalog' };
    const catalog = JSON.parse(fs.readFileSync(path.join(dir, files[0]), 'utf8'));
    if (catalog.provider_id !== 'meta' || !Array.isArray(catalog.rows)) {
      return { ok: false, models: new Set(), reason: 'invalid Muse catalog' };
    }
    const models = new Set<string>(catalog.rows.map((row: any) => row.model_id).filter((id: any) => typeof id === 'string'));
    return { ok: models.size > 0, models, reason: models.size ? undefined : 'empty Muse catalog' };
  } catch (err: any) {
    return { ok: false, models: new Set(), reason: `Muse catalog unreadable (${err.code || 'invalid JSON'})` };
  }
}

export function museLaunchModel(badge: Pick<ModelBadge, 'provider' | 'model' | 'effort'>): string {
  const { base, effort } = launchModel(badge);
  const listing = getMuseModels();
  // Older installs expose suffixed ids; current Muse exposes base ids plus --reasoning-effort.
  if (!listing.ok) return base; // Let the provider decide when discovery is unavailable; runner logs this.
  if (listing.models.has(`${base}-${effort}`)) return `${base}-${effort}`;
  if (listing.models.has(base)) return base;
  throw new Error(`muse has no ${base}-${effort} or ${base}; skipping to the next model`);
}

export interface CliBackend {
  cli: WorkerCli;
  command: string;
  args(model: ModelBadge, prompt: string, worktreeDir: string, maxTurns?: number, options?: { mcpConfigPath?: string; promptFilePath?: string; skillFolderPath?: string; piExtensionPath?: string }): string[];
  env(model: ModelBadge): Record<string, string>;
  log(): NdjsonLog;
  /** shown when every model of this CLI is out because its login failed */
  loginHint: string;
}

/** Values `claude --effort` accepts (claude --help: low, medium, high, xhigh, max). */
const CLAUDE_EFFORTS: readonly string[] = ['low', 'medium', 'high', 'xhigh', 'max'];

const PI_EFFORTS: readonly string[] = ['minimal', 'low', 'medium', 'high', 'xhigh', 'max'];

function codexMcpOverrides(mcpConfigPath?: string): string[] {
  const out = ['-c', 'mcp_servers={}'];
  if (!mcpConfigPath) return out;
  try {
    const { mcpServers } = JSON.parse(fs.readFileSync(mcpConfigPath, 'utf8'));
    if (!mcpServers || typeof mcpServers !== 'object' || Array.isArray(mcpServers)) return out;
    for (const [rawName, spec] of Object.entries<any>(mcpServers)) {
      const safe = rawName.replace(/[^A-Za-z0-9_-]/g, '_');
      if (!safe || !spec || typeof spec !== 'object') continue;
      if (typeof spec.url === 'string' && spec.url) {
        out.push('-c', `mcp_servers.${safe}.url=${JSON.stringify(spec.url)}`);
      } else if (typeof spec.command === 'string' && spec.command) {
        out.push('-c', `mcp_servers.${safe}.command=${JSON.stringify(spec.command)}`);
        if (Array.isArray(spec.args)) {
          out.push('-c', `mcp_servers.${safe}.args=${JSON.stringify(spec.args.map(String))}`);
        }
      }
    }
  } catch { /* fall back to empty mcp_servers={} */ }
  return out;
}

const MAKI_DISALLOWED_TOOLS = 'task,task_stop,task_message,question,memory,todo_write';

const BACKENDS: Record<WorkerCli, CliBackend> = {
  maki: {
    cli: 'maki', command: 'maki',
    // Isolated XDG config (prepareMakiAgentDir) supplies provider, plugin and skills; stdin carries the prompt.
    // Subagents (task*) would escape the task's telemetry; question has nobody to answer; memory bypasses the
    // Knowledge Gate; todo_write burns extra turns with no TUI reader in headless --print runs. The skill tool
    // stays only when task skills were staged (the plugin enforces the allowlist).
    args: (m, _prompt, _worktreeDir, maxTurns, options) => {
      const l = launchModel(m);
      return ['--print', '--output-format', 'stream-json', '--verbose', '--include-partial-messages', '--yolo', '--no-commands',
        '--model', `${m.provider || 'a'}/${l.model}`, ...(maxTurns === undefined ? [] : ['--max-turns', String(maxTurns)]),
        '--disallowed-tools', options?.skillFolderPath ? MAKI_DISALLOWED_TOOLS : `${MAKI_DISALLOWED_TOOLS},skill`];
    },
    env: () => ({}), log: () => new MakiStreamLog(),
    loginHint: 'Check the gateway URL and credentials in ~/.claude/settings.json or the worker environment',
  },
  pi: {
    cli: 'pi', command: 'pi',
    args: (m, _prompt, _worktreeDir, _maxTurns, options) => {
      const l = launchModel(m);
      // Never merge a trusted checkout's .pi/mcp.json into the task's allowlist.
      return ['--mode', 'json', '--print', '--no-session', '--no-approve', '--no-context-files', '--no-skills',
        ...(options?.skillFolderPath ? ['--skill', options.skillFolderPath] : []),
        ...(options?.mcpConfigPath ? ['-e', 'builtin:mcp'] : ['--no-mcp']), '--no-extensions', '-e',
        options?.piExtensionPath || path.join(__dirname, 'piWorkerExtension.js'), '--provider', m.provider || 'a', '--model', l.model,
        ...(PI_EFFORTS.includes(l.effort) ? ['--thinking', l.effort] : [])];
    },
    env: () => ({}), log: () => new PiStreamLog(),
    loginHint: 'Check the gateway URL and credentials in ~/.claude/settings.json or the worker environment',
  },
  claude: {
    cli: 'claude',
    command: 'claude',
    // no shell → no quoting bugs with prompt text; model passed explicitly
    // stream-json: plain --print stays silent until the end, which the watchdog cannot tell from a hang
    // --disable-slash-commands removes native skills but keeps the SantaClaude plugin hooks and gateway settings.
    // Strict MCP config stays empty by default: inheriting every server adds unused schemas and slow startup.
    // Tasks can opt in by name; the runner passes a private config FILE, never header/env secrets in argv.
    // SantaClaude plugin hooks are not MCP servers and remain enabled in either case.
    // --effort: without it the pool entry's effort was display-only for claude workers (the CLI default ran);
    // `claude --effort` takes low|medium|high|xhigh|max, so an effort it does not know (minimal) is left off.
    args: (m, prompt, _worktreeDir, maxTurns, options) => {
      const l = launchModel(m);
      // Nobody can approve writes/tests in --print. Select the worker policy explicitly instead of
      // inheriting a host's permissions.defaultMode (a remote host may have none; local workstations may default to bypass).
      // This keeps user/plugin hooks enabled; the task worktree is cwd, not an OS sandbox.
      return ['--print', '--model', l.model, '--output-format', 'stream-json', '--verbose',
              '--permission-mode', 'bypassPermissions',
              // Claude Subscription (claude.ai login) only: blank any leftover 3rd-party gateway from
              // ~/.claude/settings.json env; the process env is stripped again at spawn (workerLaunch).
              // Nested worktrees detach delegated changes from the task; scope Agent inputs instead.
              '--settings', JSON.stringify({
                env: { ANTHROPIC_BASE_URL: '', ANTHROPIC_AUTH_TOKEN: '', ANTHROPIC_API_KEY: '' },
                hooks: { PreToolUse: [{ matcher: 'Agent|Task', hooks: [{
                  type: 'command', command: `"${process.execPath}" "${path.join(__dirname, 'workerSubagents.js')}"`,
                  timeout: 5, onFailure: 'block',
                }] }] },
              }),
              '--disallowedTools', 'EnterWorktree,ExitWorktree,Workflow',
              // Wall-clock limits remain task-level; a turn cap is opt-in for exceptional delegation loops.
              ...(maxTurns === undefined ? [] : ['--max-turns', String(maxTurns)]),
              '--include-partial-messages', '--disable-slash-commands',
              '--strict-mcp-config', '--mcp-config', options?.mcpConfigPath ?? '{"mcpServers":{}}',
              ...(CLAUDE_EFFORTS.includes(l.effort) ? ['--effort', l.effort] : [])];
    },
    env: m => ({ ANTHROPIC_MODEL: launchModel(m).model, ANTHROPIC_BASE_URL: '', ANTHROPIC_AUTH_TOKEN: '', ANTHROPIC_API_KEY: '' }),
    log: () => new StreamJsonLog(),
    loginHint: 'run `claude login` in a terminal to sign in with your Claude subscription',
  },
  codex: {
    cli: 'codex',
    command: 'codex',
    args: (m, _prompt, worktreeDir, _maxTurns, options) => {
      const l = launchModel(m);
      return ['exec', '--json', '--dangerously-bypass-approvals-and-sandbox',
              '--ephemeral', '--skip-git-repo-check', '-C', worktreeDir, '-m', l.model,
              '-c', 'notify=[]', ...codexMcpOverrides(options?.mcpConfigPath),
              ...(CLAUDE_EFFORTS.includes(l.effort) ? ['-c', `model_reasoning_effort=${JSON.stringify(l.effort)}`] : []),
              '-'];
    },
    env: () => ({}),
    log: () => new CodexStreamLog(),
    loginHint: 'run `codex login` in a terminal to sign in with your Codex subscription',
  },
  agy: {
    cli: 'agy',
    command: 'agy',
    // Headless agy auto-DENIES every shell command it cannot prompt for (even with --sandbox), so without
    // --dangerously-skip-permissions a worker can edit files but never run a test. Same posture as the claude
    // workers (bypassPermissions); the isolation boundary is the task's own git worktree (= cwd).
    // agy has no supported discovery-off switch; --disable-slash-commands only disables prompt expansion.
    // agy documents NDJSON user messages on stdin with --input-format stream-json.
    args: (m, _prompt) => ['--print=', '--input-format', 'stream-json', '--output-format', 'stream-json', '--model', launchModel(m).model,
                          '--dangerously-skip-permissions', '--disable-slash-commands'],
    env: () => ({}),
    log: () => new AgyStreamLog(),
    loginHint: 'run `agy` once in a terminal to log in',
  },
  muse: {
    cli: 'muse',
    command: 'muse',
    // --approval-mode never: nobody is there to answer a prompt. muse's own sandbox stays ON, so writes are
    // confined to --workspace (the task worktree). After `--` is only a fixed private-file pointer, not task text.
    // --no-foreign-personal-context hides ~/.claude/skills (Muse 1.4.9), but Muse's own user skills remain visible.
    args: (m, _prompt, worktreeDir, _maxTurns, options) => {
      const l = launchModel(m);
      if (!options?.promptFilePath) throw new Error('Muse worker requires a private prompt file');
      return ['exec', '--json', '--model', museLaunchModel(m), '--reasoning-effort', l.effort,
              '--workspace', worktreeDir, '--approval-mode', 'never', '--no-foreign-personal-context', '--',
              `Read and follow the instructions in ${options.promptFilePath}.`];
    },
    env: () => ({}),
    log: () => new MuseEventLog(),
    loginHint: 'run `muse login` in a terminal',
  },
};

export function backendFor(badge: Pick<ModelBadge, 'provider'>, defaultCli: DefaultSwarmCli = 'maki'): CliBackend {
  return BACKENDS[cliFor(badge, defaultCli)];
}

/**
 * Maki --print --output-format stream-json is Claude Code's format (system init, stream_event deltas, assistant,
 * user tool_result, result). Maki reports gateway auth failures as an error result ("authentication failed, run
 * `maki auth login` or check your API key"); like PiStreamLog, such a failure marks the whole CLI as dead.
 */
export class MakiStreamLog extends StreamJsonLog {
  private static readonly AUTH = /authentication failed|check your API key/i;
  private authSeen = false;

  private authFailure(texts: unknown[]): boolean {
    const lines = texts.filter(v => v != null).map(v => typeof v === 'string' ? v : JSON.stringify(v));
    return isAuthFailure(lines) || lines.some(l => !PER_MODEL_CREDENTIAL_ERROR.test(l) && MakiStreamLog.AUTH.test(l));
  }

  protected override render(line: string): string[] {
    const out = super.render(line);
    let ev: any;
    try { ev = JSON.parse(line); } catch { return out; }
    const failedResult = ev?.type === 'result' && (ev.is_error || /^error(?:_|$)/.test(String(ev.subtype || '')));
    const errorEvent = ev?.type === 'error' || (ev?.type === 'system' && /^(?:api_error|error)$/.test(String(ev.subtype || '')));
    if ((failedResult || errorEvent) && this.authFailure([ev.result, ev.error, ev.errors, ev.message])) {
      this.authSeen = true;
    }
    if (this.authSeen && this.verdict && !this.verdict.ok) this.verdict.auth = true;
    return out;
  }
}

/** Pi --mode json: message_end completes a turn; agent_settled completes the run. */
export class PiStreamLog extends NdjsonLog {
  public sawActivity = false;
  private lastStopReason?: string;
  private lastErrorMessage?: string;
  private lastAssistantText?: string;

  public override flush(): string[] {
    const lines = super.flush(); // The buffered last line may itself be a message_end.
    if (!this.resultEvent && this.lastStopReason === 'stop' && this.lastAssistantText !== undefined) {
      this.finalAnswer = this.lastAssistantText;
    }
    return lines;
  }

  protected render(line: string): string[] {
    let ev: any;
    try { ev = JSON.parse(line); } catch { return [short(line, MAX_LIVE_LOG_LINE_CHARS)]; }
    switch (ev?.type) {
      case 'session':
        if (typeof ev.id === 'string') this.sessionId = ev.id;
        return [`🤖 pi ${String(ev.id || '?').slice(0, 8)}`];
      case 'message_update': {
        const update = ev.assistantMessageEvent;
        if (update?.type === 'text_delta' && typeof update.delta === 'string') this.appendTextDelta(update.delta);
        return [];
      }
      case 'tool_execution_end': {
        this.sawActivity = true;
        const name = ev.toolName || 'tool', content = ev.result?.content;
        const text = Array.isArray(content) ? content.filter(c => c?.type === 'text').map(c => c.text).join('\n')
          : typeof content === 'string' ? content : JSON.stringify(ev.result ?? '');
        return [...this.takeText(), ev.isError ? `❌ ${name}: ${short(text, 300)}` : `🔧 ${name}: ${short(text.split('\n')[0], 200)}`];
      }
      case 'message_end': {
        const message = ev.message;
        if (message?.role !== 'assistant') return [];
        this.lastStopReason = message.stopReason;
        this.lastErrorMessage = message.errorMessage;
        if (this.lastStopReason === 'error' || this.lastStopReason === 'aborted' || this.lastErrorMessage) {
          const reason = String(this.lastErrorMessage || this.lastStopReason);
          this.diagnostic(reason);
          this.terminalError ||= terminalApiError(reason);
        }
        const joined = Array.isArray(message.content)
          ? message.content.filter((c: any) => c?.type === 'text').map((c: any) => c.text).join('') : '';
        if (!joined) {
          this.resetStreamedText();
          return [];
        }
        this.lastAssistantText = joined;
        this.finishStreamedMessage(joined); // P1: assistant prose → repetition detector (unsent tail only)
        this.sawActivity = true;
        return [joined];
      }
      case 'agent_settled': {
        if (this.lastAssistantText !== undefined) this.finalAnswer = this.lastAssistantText;
        this.resultEvent = true;
        const failed = Boolean(ev.aborted) || this.lastStopReason === 'error' || this.lastStopReason === 'aborted';
        const errMsg = this.lastErrorMessage || '';
        this.verdict = { ok: !failed,
          reason: failed ? String(errMsg || (ev.aborted ? 'aborted' : `stopReason ${this.lastStopReason}`)) : 'completed',
          auth: failed && !PER_MODEL_CREDENTIAL_ERROR.test(errMsg)
            && /Invalid API key|authentication_error|Unauthorized|401|No active credentials/i.test(errMsg) };
        return this.takeText();
      }
      default: return [];
    }
  }
}

/**
 * `agy --print= --input-format stream-json --output-format stream-json` (one user record on stdin):
 *   {"event":"init","conversation_id":…,"init":{"model","cwd","permission_mode"}}
 *   {"event":"step_update","step_update":{"step_index","state":"ACTIVE|DONE|ERROR","step_type":"agent_response|tool",
 *     "text_delta"?, "tool_name"?, "tool_info":{"name","parameters",error?:{message}}}}
 *   {"event":"result","result":{"status":"SUCCESS|ERROR|…","response","denied_actions"?}}
 */
export class AgyStreamLog extends NdjsonLog {
  protected render(line: string): string[] {
    let ev: any;
    try { ev = JSON.parse(line); } catch { return [short(line, MAX_LIVE_LOG_LINE_CHARS)]; }
    const p = ev?.[ev?.event] || {};
    if (ev?.event === 'init') {
      if (typeof ev.conversation_id === 'string') this.sessionId = ev.conversation_id;
      return [`🤖 agy ${p.model || '?'} · conversation ${String(ev.conversation_id || '?').slice(0, 8)}`];
    }
    if (ev?.event === 'step_update' && p.step_type === 'agent_response') {
      if (typeof p.text_delta === 'string') this.appendTextDelta(p.text_delta);
      return p.state === 'ACTIVE' ? [] : this.takeText();
    }
    if (ev?.event === 'step_update' && p.step_type === 'tool') {
      const name = p.tool_name || p.tool_info?.name || 'tool';
      const err = p.tool_info?.error?.message || p.error?.message;
      if (err || p.state === 'ERROR' || p.state === 'FAILED') return [`❌ ${name}: ${short(String(err || p.state), 300)}`];
      if (p.state === 'DONE') return [`🔧 ${name}: ${short(JSON.stringify(p.tool_info?.parameters ?? {}), 200)}`];
      return [];
    }
    if (ev?.event === 'result') {
      if (typeof p.response === 'string') this.finalAnswer = p.response;
      const denied = Array.isArray(p.denied_actions) && p.denied_actions.length
        ? p.denied_actions.map((d: any) => d?.action || d?.display_name || '?') : null;
      const ok = p.status === 'SUCCESS' && !denied;
      if (p.status === 'ERROR') this.diagnostic(p.error, p.response);
      this.verdict = { ok, reason: denied ? `denied permission: ${denied.join(', ')}` : `status ${p.status}` };
      return [...this.takeText(), ...(ok ? [] : [`❌ agy turn ended: ${this.verdict.reason}`])];
    }
    return [];
  }
}

/**
 * `muse exec --json` (verified on Muse Code 1.4.2 and 1.4.3): one record per line,
 *   {"payload_type": "...", "payload": {...}} — the ones that matter here:
 *   run.model.configured {provider_id, model_id} · run.output.delta {text}
 *   tool.result {text, correlation_facts:{tool_name, outcome}, edit_facts?:{path}}
 *   run.terminal.<x> {terminal: "completed"|…, text, reason}
 * Everything else (task lifecycle chatter) still counts as activity for the watchdog but is not a log line.
 */
export class MuseEventLog extends NdjsonLog {
  protected render(line: string): string[] {
    let ev: any;
    try { ev = JSON.parse(line); } catch { return [short(line, MAX_LIVE_LOG_LINE_CHARS)]; }
    const type = String(ev?.payload_type || '');
    const p = ev?.payload || {};
    if (type === 'run.model.configured') return [`🤖 muse ${p.provider_id || '?'}/${p.model_id || '?'}`];
    if (type === 'run.output.delta') { this.appendTextDelta(String(p.text || '')); return []; }
    if (type === 'tool.result') {
      const facts = p.correlation_facts || {};
      const name = facts.tool_name || 'tool';
      const text = String(p.text || '');
      if (facts.outcome && facts.outcome !== 'success') return [...this.takeText(), `❌ ${name}: ${short(text, 300)}`];
      let detail = p.edit_facts?.path;
      if (!detail) { try { detail = JSON.parse(text).command; } catch { /* plain text result */ } }
      return [...this.takeText(), `🔧 ${name}: ${short(String(detail || text.split('\n')[0]), 200)}`];
    }
    if (type.startsWith('run.terminal.')) {
      const ok = p.terminal === 'completed';
      if (!ok) this.diagnostic(p.reason);
      const reason = p.reason == null ? String(p.terminal) : `${p.terminal}: ${typeof p.reason === 'string' ? p.reason : JSON.stringify(p.reason)}`;
      this.verdict = { ok, reason, auth: !ok && /authRequired|logged in|login|credential/i.test(reason) };
      this.finalAnswer = typeof p.text === 'string' && p.text.trim() ? p.text : this.text;
      if (!this.text.trim() && typeof p.text === 'string') {
        this.resetStreamedText();
        this.text = p.text;
      }
      return [...this.takeText(), ...(ok ? [] : [`❌ muse run ended: ${short(reason, 300)}`])];
    }
    return [];
  }
}

export class CodexStreamLog extends NdjsonLog {
  private lastAssistantText?: string;
  private lastError?: string;

  public override flush(): string[] {
    const lines = super.flush();
    if (!this.resultEvent && !this.lastError && this.lastAssistantText !== undefined) {
      this.finalAnswer = this.lastAssistantText;
    }
    return lines;
  }

  protected render(line: string): string[] {
    let ev: any;
    try { ev = JSON.parse(line); } catch { return [short(line, MAX_LIVE_LOG_LINE_CHARS)]; }
    const type = String(ev?.type || '');
    if (type === 'thread.started') {
      if (typeof ev.thread_id === 'string') this.sessionId = ev.thread_id;
      return [`🤖 codex ${String(ev.thread_id || '?').slice(0, 8)}`];
    }
    if (type === 'item.completed' && ev.item && typeof ev.item === 'object') {
      const item = ev.item;
      const itype = String(item.type || '');
      if (itype === 'agent_message' && typeof item.text === 'string' && item.text.trim()) {
        this.lastAssistantText = item.text;
        this.emitAssistantText(item.text);
        return [item.text];
      }
      if (itype === 'command_execution') {
        const cmd = String(item.command || '').split('\n')[0];
        const code = item.exit_code;
        const failed = (typeof code === 'number' && code !== 0) || item.status === 'failed';
        const out = String(item.aggregated_output || '').trim();
        return failed
          ? [`❌ shell (exit ${code ?? '?'}): ${short(cmd || out, 300)}`]
          : [`🔧 shell: ${short(cmd || out, 200)}`];
      }
      if (itype === 'file_change') {
        const paths = Array.isArray(item.changes) ? item.changes.map((c: any) => c?.path).filter(Boolean).join(', ') : '';
        return [`🔧 apply_patch: ${short(paths || 'updated files', 200)}`];
      }
      if (itype === 'mcp_tool_call') {
        const label = [item.server, item.tool].filter(Boolean).join('.') || 'mcp';
        if (item.error) return [`❌ ${label}: ${short(String(item.error?.message || item.error), 300)}`];
        return [`🔧 ${label}`];
      }
      return [];
    }
    if (type === 'turn.completed' && !this.lastError) {
      if (this.lastAssistantText !== undefined) this.finalAnswer = this.lastAssistantText;
      this.resultEvent = true;
      this.verdict = { ok: true, reason: 'completed' };
      return this.takeText();
    }
    if (type === 'turn.failed' || type === 'error') {
      const msg = String(ev?.error?.message || ev?.message || ev?.error || 'codex turn failed');
      this.lastError = msg;
      this.diagnostic(msg);
      this.terminalError ||= terminalApiError(msg);
      this.resultEvent = true;
      const auth = !PER_MODEL_CREDENTIAL_ERROR.test(msg)
        && (isAuthFailure([msg]) || /not logged in|codex login|authentication|unauthorized|401|auth\.json/i.test(msg));
      this.verdict = { ok: false, reason: msg, auth };
      return [...this.takeText(), `❌ codex error: ${short(msg, 300)}`];
    }
    return [];
  }
}
