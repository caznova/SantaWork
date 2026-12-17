import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { CustomProviderConfig } from '../types';
import { resolveAppConnection } from '../services/appConfig';
import { hasSantaConfig, santaConfigPath, santaworkHome } from './configBootstrap';

/**
 * Custom-provider credential and proxy-gateway resolution (replaces the 9router coupling).
 * Secrets live in <SANTAWORK_HOME>/provider-secrets.json (0600):
 *   { "providers": { "<id>": { "api_key": "...", "proxy_auth": "..." } }, "gateway_token": "..." }
 * or in env: SANTAWORK_PROVIDER_KEY_<UPPER_ID> / SANTAWORK_GATEWAY_TOKEN. Values are held only in
 * memory and handed to a worker via SANTA_PI_GATEWAY_KEY / SANTA_MAKI_GATEWAY_KEY — never written to disk.
 */

/** Legacy env names kept for `needs: '9router'` provider-scoped skills (image/TTS) and their MCP servers. */
export interface NinerouterEnv {
  NINEROUTER_URL: string;
  NINEROUTER_KEY: string;
}

export interface ProviderSecretRecord {
  api_key?: string;
  proxy_auth?: string;
}

export interface ProviderSecretsFile {
  providers?: Record<string, ProviderSecretRecord>;
  gateway_token?: string;
}

export function providerSecretsPath(env: NodeJS.ProcessEnv = process.env): string {
  return path.join(santaworkHome(env), 'provider-secrets.json');
}

/** Malformed secrets must fail closed as empty, never with a parse error quoting a credential. */
export function readProviderSecrets(env: NodeJS.ProcessEnv = process.env): ProviderSecretsFile {
  try {
    const raw = JSON.parse(fs.readFileSync(providerSecretsPath(env), 'utf8'));
    return raw && typeof raw === 'object' ? raw : {};
  } catch {
    return {};
  }
}

/** Env first, then provider-secrets.json. */
export function customProviderSecret(id: string, env: NodeJS.ProcessEnv = process.env): ProviderSecretRecord {
  const envKey = (env[`SANTAWORK_PROVIDER_KEY_${id.toUpperCase()}`] || '').trim();
  const record = readProviderSecrets(env).providers?.[id] || {};
  return { api_key: envKey || record.api_key, proxy_auth: record.proxy_auth };
}

export function gatewayToken(env: NodeJS.ProcessEnv = process.env): string | undefined {
  const envToken = (env.SANTAWORK_GATEWAY_TOKEN || '').trim();
  return envToken || readProviderSecrets(env).gateway_token || undefined;
}

/** The SantaWork server that fronts the per-provider proxy gateway and dashboard telemetry. */
export function providerServerUrl(env: NodeJS.ProcessEnv = process.env, home?: string): string {
  return resolveAppConnection(env, home).serverUrl;
}

const CUSTOM_PROVIDER_ID_RE = /^[a-z0-9][a-z0-9_-]{0,39}$/;
const RESERVED_PROVIDER_IDS = new Set(['agy', 'muse', 'claude', 'codex']);

function configFilePath(env: NodeJS.ProcessEnv, home?: string): string {
  const root = env.SANTAWORK_ROOT || env.SANTACLAUDE_ROOT
    || [path.resolve(__dirname, '..', '..', '..', '..'), path.resolve(__dirname, '..', '..', '..'),
        path.join(home || env.HOME || os.homedir(), 'projects', 'SantaWork')]
      .find(hasSantaConfig)
    || path.resolve(__dirname, '..', '..', '..', '..');
  return santaConfigPath(root);
}

/** Configured custom provider for an id from santawork.json (invalid/reserved ids are ignored). */
export function findCustomProvider(id: string, env: NodeJS.ProcessEnv = process.env, home?: string): CustomProviderConfig | null {
  if (!CUSTOM_PROVIDER_ID_RE.test(id) || RESERVED_PROVIDER_IDS.has(id)) return null;
  const raw = readSantaConfig(env, home);
  for (const cp of (Array.isArray(raw?.custom_providers) ? raw.custom_providers : [])) {
    if (cp?.id === id && cp.enabled !== false && typeof cp.base_url === 'string' && cp.base_url) return cp as CustomProviderConfig;
  }
  return null;
}

/** Raw santawork.json at the path findCustomProvider reads; {} when it is missing or malformed. */
export function readSantaConfig(env: NodeJS.ProcessEnv = process.env, home?: string): any {
  try {
    const file = (env.SANTAWORK_CONFIG || '').trim() || configFilePath(env, home);
    const raw = JSON.parse(fs.readFileSync(file, 'utf8'));
    return raw && typeof raw === 'object' ? raw : {};
  } catch {
    return {};
  }
}

/** engine_policy.cli_paths[cli] from santawork.json with a leading ~ expanded; undefined when unset or blank. */
export function configuredCliPath(cli: 'pi' | 'maki', env: NodeJS.ProcessEnv = process.env): string | undefined {
  const raw = readSantaConfig(env)?.engine_policy?.cli_paths?.[cli];
  const configured = (typeof raw === 'string' ? raw : '').trim();
  if (!configured) return undefined;
  const home = env.HOME || os.homedir();
  return configured === '~' ? home : configured.replace(/^~/, home);
}

/**
 * Language a session answers in, same chain as scripts/render-harness.cjs: SANTAWORK_RESPONSE_LANGUAGE >
 * response_language in the SantaWork config ($SANTAWORK_CONFIG, then ~/.santawork/config.json, then the
 * checkout's santawork.json; same order as render-harness.cjs and boss_policy.py) > English.
 */
export function responseLanguage(env: NodeJS.ProcessEnv = process.env, home?: string): string {
  const language = (value: string) => /^auto$/i.test(value) ? 'auto' : value;
  const fromEnv = (env.SANTAWORK_RESPONSE_LANGUAGE || '').trim();
  if (fromEnv) return language(fromEnv);
  const explicit = (env.SANTAWORK_CONFIG || '').trim();
  for (const file of [explicit, path.join(santaworkHome(env, home), 'config.json'), configFilePath(env, home)].filter(Boolean)) {
    let raw: unknown;
    try { raw = JSON.parse(fs.readFileSync(file, 'utf8'))?.response_language; } catch { /* unreadable: the next source decides */ }
    if (typeof raw === 'string' && raw.trim()) return language(raw.trim());
  }
  return 'English';
}

export function meshMasterServicesHost(env: NodeJS.ProcessEnv = process.env, home?: string): string | undefined {
  const override = (env.SANTAWORK_SERVICES_HOST || env.SANTA_SERVICES_HOST || '').trim();
  if (override) return override;
  try {
    const state = JSON.parse(fs.readFileSync(path.join(santaworkHome(env, home), 'mesh.json'), 'utf8'));
    if (state?.role !== 'master' && state?.role !== 'peer') return undefined;
    const url = new URL(state.master_url || (state.role === 'master' ? state.advertise_url : ''));
    if (url.protocol === 'http:' || url.protocol === 'https:') return url.hostname || undefined;
  } catch {}
  return undefined;
}

export type NinerouterResolverResult = { env: NinerouterEnv } | { error: string };
export type NinerouterResolver = () => Promise<NinerouterResolverResult>;

/**
 * Provider-scoped credentials for `needs: '9router'` skills (image/TTS): the SantaWork per-provider
 * gateway URL with the gateway token (or a configured provider key). No keychain, no 9router host.
 */
export async function resolveNinerouterEnv(): Promise<NinerouterResolverResult> {
  const env = process.env;
  const secrets = readProviderSecrets(env);
  const key = gatewayToken(env)
    || Object.values(secrets.providers || {}).map(p => (p?.api_key || '').trim()).find(Boolean);
  if (!key) return { error: 'provider key unavailable (provider-secrets.json/SANTAWORK_GATEWAY_TOKEN)' };
  return { env: { NINEROUTER_URL: `${providerServerUrl(env)}/api/provider-gateway`, NINEROUTER_KEY: key } };
}
