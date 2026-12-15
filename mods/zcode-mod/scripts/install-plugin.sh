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
const file = path.join(dir, 'zcode-mod.json');
let cfg = {};
try { cfg = JSON.parse(fs.readFileSync(file, 'utf8')); } catch {}
const out = { mod: 'zcode-mod', server_url: url || cfg.server_url || 'http://127.0.0.1:19898', auth_token: token || cfg.auth_token || '', enabled: cfg.enabled !== false };
fs.writeFileSync(file, JSON.stringify(out, null, 2) + '\n', { mode: 0o600 });
try { fs.chmodSync(file, 0o600); } catch {}
NODE
fi

plugin=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
export ZCODE_HOME="${ZCODE_HOME:-$HOME/.zcode}"
# In 0.17.1 the native marketplace uses STORAGE_DIR, not ZCODE_HOME.
export ZCODE_STORAGE_DIR="$ZCODE_HOME"
mkdir -p "$ZCODE_HOME/skills"
node - "$plugin" "$ZCODE_HOME" <<'NODE'
const fs = require('node:fs');
const path = require('node:path');
const [plugin, home] = process.argv.slice(2);
const rules = path.join(home, 'AGENTS.md');
const start = '<!-- SANTACLAUDE:START -->';
const end = '<!-- SANTACLAUDE:END -->';
const body = fs.readFileSync(path.join(plugin, 'rules/AGENTS.md'), 'utf8').trimEnd();
const old = fs.existsSync(rules) ? fs.readFileSync(rules, 'utf8') : '';
const block = `${start}\n${body}\n${end}`;
const i = old.indexOf(start), j = old.indexOf(end);
let next;
if (i === -1 && j === -1) {
  next = old + (old && !old.endsWith('\n') ? '\n' : '') + block + '\n';
} else {
  if (i < 0 || j < i || i !== old.lastIndexOf(start) || j !== old.lastIndexOf(end))
    throw new Error(`Unbalanced or duplicate SantaClaude markers in ${rules}; no rules changed`);
  next = old.slice(0, i) + block + old.slice(j + end.length);
}
if (next !== old) fs.writeFileSync(rules, next);
let root = path.resolve(plugin, '../..');
for (let dir = plugin; dir !== path.dirname(dir); dir = path.dirname(dir)) {
  if (fs.existsSync(path.join(dir, 'mods', 'claude-mod')) || fs.existsSync(path.join(dir, '.git'))) {
    root = dir;
    break;
  }
}
fs.writeFileSync(path.join(home, 'santawork-root'), root + '\n');
NODE

for skill in "$plugin"/skills/santa-*; do
  test -f "$skill/SKILL.md"
  link="$ZCODE_HOME/skills/${skill##*/}"
  if [ -e "$link" ] && [ ! -L "$link" ]; then
    printf 'Refusing to replace existing skill: %s\n' "$link" >&2
    exit 1
  fi
  ln -sfn "$skill" "$link"
done

if [ "${SANTA_SKIP_CLI_INSTALL:-0}" = 1 ]; then exit 0; fi
ZCODE_CJS="${ZCODE_CJS:-/Applications/ZCode.app/Contents/Resources/glm/zcode.cjs}"
if [ -f "$ZCODE_CJS" ]; then
  zcli() { node "$ZCODE_CJS" "$@"; }
elif command -v zcode >/dev/null 2>&1; then
  zcli() { zcode "$@"; }
else
  printf 'ZCode CLI not found: rules and skills installed; lifecycle hooks not enabled.\n' >&2
  exit 0
fi
# `plugins enable` still hardcodes $HOME/.zcode/cli/config.json. Route that
# path to the selected profile too; never enable a test plugin in a real home.
if [ "$ZCODE_HOME" != "$HOME/.zcode" ]; then
  ZCODE_HOME=$(CDPATH= cd -- "$ZCODE_HOME" && pwd -P)
  export ZCODE_STORAGE_DIR="$ZCODE_HOME"
  cli_home=$(mktemp -d)
  trap 'rm -f "$cli_home/.zcode"; rmdir "$cli_home"' EXIT
  ln -s "$ZCODE_HOME" "$cli_home/.zcode"
  export HOME="$cli_home"
fi
zcli plugins validate "$plugin"
zcli plugins marketplace add "$plugin"
zcli plugins install santaclaude@santaclaude-zcode
zcli plugins enable santaclaude@santaclaude-zcode
