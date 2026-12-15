'use strict';
/*
 * SantaWork per-mod connection config resolver (pure Node stdlib, CommonJS).
 *
 * Shared by all 5 mod hook adapters and mirrored by
 * mods/claude-mod/src/services/appConfig.ts (keep both in sync).
 *
 * Resolution precedence for resolveModConnection({ modName, modDir, env, home }):
 *   (a) env: SANTAWORK_SERVER_URL || SANTAWORK_URL, else http://127.0.0.1:<SANTAWORK_PORT || SANTA_DASHBOARD_PORT>
 *       token from SANTAWORK_AUTH_TOKEN
 *   (b) ~/.santawork/mods/<modName>.json, fallback ~/.santawork/mod-config.json
 *   (c) <modDir>/santawork.config.json (checked-in mod default)
 *   (d) { serverUrl: 'http://127.0.0.1:19898', authToken: '', enabled: true }
 * Fields resolve independently; `source` names the origin of serverUrl.
 */
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const DEFAULT_PORT = 19898;
const DEFAULT_SERVER_URL = `http://127.0.0.1:${DEFAULT_PORT}`;
const MOD_NAMES = ['claude-mod', 'antigravity-mod', 'codex-mod', 'pi-mod', 'zcode-mod'];
const SAFE_MOD_NAME = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;

/** Strip trailing slashes; accept only valid http(s) URLs. Returns null when invalid. */
function normalizeServerUrl(raw) {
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

function readConfigFile(file) {
  try {
    const config = JSON.parse(fs.readFileSync(file, 'utf8'));
    return config && typeof config === 'object' && !Array.isArray(config) ? config : null;
  } catch {
    return null;
  }
}

function userModConfigPath(modName, home) {
  return path.join(home, 'mods', `${modName}.json`);
}

function sharedUserConfigPath(home) {
  return path.join(home, 'mod-config.json');
}

function fromFile(config, source) {
  const out = {};
  if (!config) return out;
  const url = normalizeServerUrl(config.server_url ?? config.serverUrl);
  if (url) out.serverUrl = { value: url, source };
  const token = typeof config.auth_token === 'string' ? config.auth_token
    : typeof config.authToken === 'string' ? config.authToken : '';
  if (token) out.authToken = { value: token.trim(), source };
  if (typeof config.enabled === 'boolean') out.enabled = { value: config.enabled, source };
  return out;
}

function resolveModConnection({ modName = 'claude-mod', modDir = '', env = process.env, home } = {}) {
  if (!SAFE_MOD_NAME.test(String(modName))) throw new Error(`invalid mod name: ${modName}`);
  const userHome = env.SANTAWORK_HOME || path.join(home || env.HOME || os.homedir(), '.santawork');
  // Highest precedence first: later fills never overwrite an already-resolved field.
  const found = {};
  const take = (entries) => { for (const [key, entry] of Object.entries(entries)) found[key] ??= entry; };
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

/** Write ~/.santawork/mods/<modName>.json (dir 0700, file 0600). */
function writeUserModConfig(modName, { serverUrl = '', authToken = '', enabled = true } = {}, home = process.env.HOME || os.homedir()) {
  if (!SAFE_MOD_NAME.test(String(modName))) throw new Error(`invalid mod name: ${modName}`);
  const url = normalizeServerUrl(serverUrl);
  if (!url) throw new Error(`invalid server_url: ${serverUrl}`);
  if (typeof authToken !== 'string') throw new Error('auth_token must be a string');
  const state = process.env.SANTAWORK_HOME || path.join(home, '.santawork');
  const dir = path.join(state, 'mods');
  fs.mkdirSync(state, { recursive: true, mode: 0o700 });
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  fs.chmodSync(state, 0o700);
  fs.chmodSync(dir, 0o700);
  const file = userModConfigPath(modName, state);
  fs.writeFileSync(file, JSON.stringify({ mod: modName, server_url: url, auth_token: authToken, enabled: enabled !== false }, null, 2) + '\n', { mode: 0o600 });
  fs.chmodSync(file, 0o600);
  return file;
}

/** Headers for SantaWork App requests: sent only when a token is configured. */
function authHeaders(authToken) {
  return authToken ? { Authorization: `Bearer ${authToken}`, 'X-SantaWork-Token': authToken } : {};
}

module.exports = { DEFAULT_PORT, DEFAULT_SERVER_URL, MOD_NAMES, normalizeServerUrl, resolveModConnection, writeUserModConfig, authHeaders };
