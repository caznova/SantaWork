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
const file = path.join(dir, 'pi-mod.json');
let cfg = {};
try { cfg = JSON.parse(fs.readFileSync(file, 'utf8')); } catch {}
const out = { mod: 'pi-mod', server_url: url || cfg.server_url || 'http://127.0.0.1:19898', auth_token: token || cfg.auth_token || '', enabled: cfg.enabled !== false };
fs.writeFileSync(file, JSON.stringify(out, null, 2) + '\n', { mode: 0o600 });
try { fs.chmodSync(file, 0o600); } catch {}
NODE
fi
root=$(CDPATH='' cd -P "$(dirname "$0")/.." && pwd)
PI_AGENT_DIR="${PI_CODING_AGENT_DIR:-$HOME/.pi/agent}"
node - "$root" "$PI_AGENT_DIR" <<'NODE'
'use strict';
const fs = require('node:fs');
const path = require('node:path');
const [root, home] = process.argv.slice(2);
const stat = file => fs.lstatSync(file, { throwIfNoEntry: false });
const links = ['extensions/santaclaude', ...fs.readdirSync(path.join(root, 'skills'))
  .filter(name => name.startsWith('santa-')).map(name => path.join('skills', name))];
for (const rel of links) {
  const dst = path.join(home, rel), entry = stat(dst);
  if (entry && !entry.isSymbolicLink()) throw Error(`Refusing to replace ${dst}`);
}
const rules = path.join(home, 'AGENTS.md');
const file = stat(rules) ? fs.realpathSync(rules) : rules;
const original = stat(file) ? fs.readFileSync(file) : Buffer.alloc(0);
const start = '<!-- SANTACLAUDE:START -->', end = '<!-- SANTACLAUDE:END -->';
const block = Buffer.from(`${start}\n${fs.readFileSync(path.join(root, 'AGENTS.md'), 'utf8').trimEnd()}\n${end}`);
const first = original.indexOf(start), last = original.indexOf(end);
let updated;
if (first === -1 && last === -1) {
  const separator = original.length && original.at(-1) !== 10 ? '\n' : '';
  updated = Buffer.concat([original, Buffer.from(separator), block, Buffer.from('\n')]);
} else {
  if (first < 0 || last < first || first !== original.lastIndexOf(start) || last !== original.lastIndexOf(end))
    throw Error('Invalid SantaClaude markers; AGENTS.md left intact');
  updated = Buffer.concat([original.subarray(0, first), block, original.subarray(last + end.length)]);
}
// Stage replacements on the same filesystem, then publish each by rename.
function replace(dest, stage) {
  const dir = fs.mkdtempSync(path.join(path.dirname(dest), '.santa-install-'));
  const tmp = path.join(dir, 'new');
  try { stage(tmp); fs.renameSync(tmp, dest); }
  finally { fs.rmSync(dir, { recursive: true, force: true }); }
}
for (const rel of links) {
  const src = path.join(root, rel), dst = path.join(home, rel);
  fs.mkdirSync(path.dirname(dst), { recursive: true });
  if (!stat(dst)) fs.symlinkSync(src, dst);
  else if (fs.readlinkSync(dst) !== src) replace(dst, tmp => fs.symlinkSync(src, tmp));
}
if (!updated.equals(original)) replace(file, tmp => fs.writeFileSync(tmp, updated, { mode: stat(file)?.mode ?? 0o600 }));
NODE
