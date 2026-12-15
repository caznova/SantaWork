#!/bin/sh
set -eu
santa_url=''; santa_token=''
while [ $# -gt 0 ]; do
  case "$1" in
    --url|--server-url) santa_url="${2:?missing value for $1}"; shift 2 ;;
    --token) santa_token="${2:?missing value for $1}"; shift 2 ;;
    *) printf 'unknown option: %s\n' "$1" >&2; exit 1 ;;
  esac
done
if [ -n "$santa_url" ] || [ -n "$santa_token" ]; then
  node - "$santa_url" "$santa_token" <<'NODE'
const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
const [url, token] = process.argv.slice(2);
const dir = path.join(os.homedir(), '.santawork', 'mods');
fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
try { fs.chmodSync(dir, 0o700); } catch {}
const file = path.join(dir, 'codex-mod.json');
let cfg = {};
try { cfg = JSON.parse(fs.readFileSync(file, 'utf8')); } catch {}
const out = { mod: 'codex-mod', server_url: url || cfg.server_url || 'http://127.0.0.1:19898', auth_token: token || cfg.auth_token || '', enabled: cfg.enabled !== false };
fs.writeFileSync(file, JSON.stringify(out, null, 2) + '\n', { mode: 0o600 });
try { fs.chmodSync(file, 0o600); } catch {}
NODE
fi
root=$(CDPATH='' cd -P "$(dirname "$0")/.." && pwd)
export CODEX_HOME="${CODEX_HOME:-$HOME/.codex}"
node - "$root" <<'NODE'
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const root = process.argv[2], home = process.env.CODEX_HOME;
const read = file => fs.readFileSync(file, 'utf8');
const stat = file => fs.lstatSync(file, {throwIfNoEntry: false});
const hooksFile = path.join(home, 'hooks.json'), rulesFile = path.join(home, 'AGENTS.md');
// Follow user-managed configuration symlinks; replace their targets atomically.
function write(file, text) {
  if (stat(file)) {
    file = fs.realpathSync(file);
    if (read(file) === text) return;
  }
  const tmp = file + '.santa-' + process.pid;
  fs.writeFileSync(tmp, text, {flag: 'wx', mode: stat(file)?.mode ?? 0o600});
  try { fs.renameSync(tmp, file); } finally { fs.rmSync(tmp, {force: true}); }
}
const config = stat(hooksFile) ? JSON.parse(read(hooksFile)) : {};
const object = v => v && typeof v === 'object' && !Array.isArray(v);
if (!object(config) || ('hooks' in config && !object(config.hooks))) throw Error('Invalid hooks.json; leaving user configuration alone');
const hooks = config.hooks ??= {};
const template = JSON.parse(read(path.join(root, 'hooks/hooks.template.json')));
const owned = /^node\s+"[^\n]*\/(?:mods\/)?codex-mod\/hooks\/adapter\.cjs"\s+(SessionStart|UserPromptSubmit|PreToolUse|PostToolUse|Stop)$/;
for (const [event, groups] of Object.entries(template.hooks)) {
  hooks[event] = (hooks[event] ?? []).flatMap(group => {
    if (!Array.isArray(group.hooks) || !group.hooks.some(h => owned.test(h.command))) return [group];
    const rest = group.hooks.filter(h => !owned.test(h.command));
    return rest.length ? [{...group, hooks: rest}] : [];
  });
  for (const group of groups) {
    for (const h of group.hooks) h.command = h.command.replace('__CODEX_MOD_ROOT__', () => root.replace(/[\\"$`]/g, '\\$&'));
    hooks[event].push(group);
  }
}
const start = '<!-- SANTACLAUDE:START -->', end = '<!-- SANTACLAUDE:END -->';
const original = stat(rulesFile) ? read(rulesFile) : '';
const block = `${start}\n${read(path.join(root, 'AGENTS.md')).trimEnd()}\n${end}`;
let rules;
if (!original.includes(start) && !original.includes(end)) rules = original + (original && !original.endsWith('\n') ? '\n' : '') + block + '\n';
else {
  if (!original.includes(start) || original.indexOf(end) < original.indexOf(start) || original.split(start).length !== 2 || original.split(end).length !== 2) throw Error('Invalid SantaClaude markers; AGENTS.md left intact');
  rules = original.slice(0, original.indexOf(start)) + block + original.slice(original.indexOf(end) + end.length);
}
const skills = path.join(home, 'skills');
const names = fs.readdirSync(path.join(root, 'skills')).filter(n => n.startsWith('santa-'));
for (const name of names) {
  const dest = path.join(skills, name), entry = stat(dest);
  if (entry && !entry.isSymbolicLink()) throw Error(`Refusing to replace existing skill: ${dest}`);
}
fs.mkdirSync(skills, {recursive: true});
write(hooksFile, JSON.stringify(config, null, 2) + '\n'); write(rulesFile, rules);
for (const name of names) {
  const dest = path.join(skills, name), source = path.join(root, 'skills', name);
  if (stat(dest)) {
    if (fs.readlinkSync(dest) === source) continue;
    const tmp = dest + '.santa-' + process.pid;
    fs.symlinkSync(source, tmp); try { fs.renameSync(tmp, dest); } finally { fs.rmSync(tmp, {force:true}); }
  } else fs.symlinkSync(source, dest);
}
NODE
if [ "${SANTA_SKIP_CLI_INSTALL:-0}" != 1 ]; then
  cli=$(command -v codex || true)
  if [ -z "$cli" ] && [ -x "$HOME/.local/bin/codex" ]; then cli="$HOME/.local/bin/codex"; fi
  if [ -n "$cli" ]; then
    "$cli" plugin marketplace add "$root" || printf '%s\n' 'Warning: local marketplace registration failed' >&2
    "$cli" plugin add santaclaude@santaclaude-codex || printf '%s\n' 'Warning: plugin registration failed' >&2
  fi
fi
