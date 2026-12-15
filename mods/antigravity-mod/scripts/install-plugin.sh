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
const file = path.join(dir, 'antigravity-mod.json');
let cfg = {};
try { cfg = JSON.parse(fs.readFileSync(file, 'utf8')); } catch {}
const out = { mod: 'antigravity-mod', server_url: url || cfg.server_url || 'http://127.0.0.1:19898', auth_token: token || cfg.auth_token || '', enabled: cfg.enabled !== false };
fs.writeFileSync(file, JSON.stringify(out, null, 2) + '\n', { mode: 0o600 });
try { fs.chmodSync(file, 0o600); } catch {}
NODE
fi

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
PLUGIN_SRC="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
TARGET_DIR="${ANTIGRAVITY_PLUGINS_DIR:-$HOME/.gemini/config/plugins}"
TARGET_LINK="$TARGET_DIR/santaclaude"

mkdir -p "$TARGET_DIR"

if [ -e "$TARGET_LINK" ] && [ ! -L "$TARGET_LINK" ]; then
  echo "error: $TARGET_LINK exists and is not a symlink; refusing to overwrite." >&2
  exit 1
fi

ln -sfn "$PLUGIN_SRC" "$TARGET_LINK"
echo "Linked SantaClaude Antigravity plugin: $TARGET_LINK -> $PLUGIN_SRC"
