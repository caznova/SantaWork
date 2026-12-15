#!/bin/sh
# Local agent-bus hook fast path. One config test when disabled; no network.
root="${SANTAWORK_HOME:-$HOME/.santawork}/agent-bus"
[ -f "$root/client.json" ] || exit 0
[ "${SANTA_BUS:-}" = 0 ] && exit 0
grep -Eq '"enabled"[[:space:]]*:[[:space:]]*true' "$root/client.json" 2>/dev/null || exit 0

# Hook stdin is one JSON object, normally one line without a final newline. Builtin read avoids a cat process.
LC_ALL=C
payload=
while IFS= read -r line || [ -n "$line" ]; do
  if [ -n "$payload" ]; then
    payload="$payload
$line"
  else
    payload=$line
  fi
done
santa=
if [ "${SANTA_HOOK_V:-}" = 2 ]; then
  orphan=false
  stamp=
  if [ "${SANTA_HOOK_EVENT:-}" = SessionEnd ]; then
    ns=$(date +%s%N 2>/dev/null)
    case "$ns" in ''|*[!0-9]*) ;; *) stamp=",\"ts\":$((ns / 1000000))" ;; esac
    kill -0 "$PPID" 2>/dev/null || orphan=true
  fi
  santa="\"santa\":{\"v\":2,\"pid\":$$,\"ppid\":$PPID,\"orphan\":$orphan$stamp}"
fi

# Extract only plain JSON strings. Escaped/ambiguous values are omitted, never emitted as invalid JSON.
spool_string() {
  value=
  rest=${payload#*\"$1\"}
  [ "$rest" != "$payload" ] || return
  while :; do case "$rest" in [[:space:]]*) rest=${rest#?} ;; *) break ;; esac; done
  case "$rest" in :*) rest=${rest#?} ;; *) return ;; esac
  while :; do case "$rest" in [[:space:]]*) rest=${rest#?} ;; *) break ;; esac; done
  case "$rest" in \"*) rest=${rest#?} ;; *) return ;; esac
  case "$rest" in *\"*) value=${rest%%\"*} ;; *) return ;; esac
  case "$value" in *\\*|*[![:print:]]*) value= ;; esac
}
if [ ${#payload} -ge 4096 ]; then
  minimal="\"hook_event_name\":\"${SANTA_HOOK_EVENT:-unknown}\""
  if [ -n "$santa" ]; then
    spool_string session_id
    case "$value" in ''|*[!a-zA-Z0-9_-]*) ;; *)
      minimal="$minimal,\"session_id\":\"$value\""
      spool_string transcript_path
      [ -z "$value" ] || minimal="$minimal,\"transcript_path\":\"$value\""
      ;;
    esac
  fi
  payload="{$minimal,\"truncated\":true}"
fi
if [ -n "$santa" ]; then
  while :; do case "$payload" in *[[:space:]]) payload=${payload%?} ;; *) break ;; esac; done
  case "$payload" in *\}) payload="${payload%\}},$santa}" ;; esac
fi
printf '%s\n' "$payload" >> "$root/spool.jsonl" 2>/dev/null

# Lifecycle hooks are deliberately spool-only. CLI/desktop delivery is claimed by the
# synchronous UserPromptSubmit hook on the recipient's next prompt, never at turn end.
exit 0
