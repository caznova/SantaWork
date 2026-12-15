#!/bin/sh
# Join this machine to the agent bus in ONE command: register fresh host and mail keys on the hub over ssh,
# write local client.json, then verify (the SantaWork app runs the dashboard; no LaunchAgent) the bus is up.
# Needs: macOS, Tailscale up, non-interactive `ssh $SANTA_HUB`, this repo, /usr/bin/python3.
# Env overrides: SANTA_HUB (default master), SANTA_JOIN_NO_LAUNCHD=1, SANTA_JOIN_WAIT (default 30),
# SANTA_JOIN_STATUS_URL (default http://127.0.0.1:19898/api/agents/status); the rest goes to `join`.
set -eu

if [ "$(uname -s)" != Darwin ]; then
  printf '%s\n' 'agent_bus_join.sh is for macOS only.' >&2
  exit 1
fi
if [ $# -lt 1 ]; then
  printf 'usage: agent_bus_join.sh <host> [join options...]\n' >&2
  exit 2
fi
host=$1
shift
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)

/usr/bin/python3 "$repo/scripts/agent_bus_provision.py" join --host "$host" --hub "${SANTA_HUB:-master}" "$@"

status_py='import json, sys
line = "host=? enabled=? po_reachable=? authenticated_mail=? watcher.running=?"
ok = False
try:
    s = json.load(sys.stdin)
except ValueError:
    s = None
if isinstance(s, dict):
    w = s.get("watcher")
    ready = s.get("authenticated_mail") is True and s.get("delivery_ready") is True and s.get("mail_error") is None
    line = "host={} enabled={} po_reachable={} authenticated_mail={} watcher.running={}".format(
        sys.argv[1], s.get("enabled") is True, s.get("po_reachable") is True, ready,
        isinstance(w, dict) and w.get("running") is True)
    if not ready:
        reason = s.get("mail_error")
        with open(sys.argv[2], encoding="utf-8") as f:
            errors = json.load(f)["mailErrors"]
        if reason not in errors.values():
            reason = errors["unknown"]
        line += " mail_error: " + reason
    if s.get("host") != sys.argv[1]:
        line += " dashboard host mismatch"
    else:
        ok = ready and s.get("enabled") is True and s.get("po_reachable") is True
print(line)
sys.exit(0 if ok else 3)
'
server_url=${SANTAWORK_SERVER_URL:-${SANTAWORK_URL:-http://127.0.0.1:${SANTAWORK_PORT:-${SANTA_DASHBOARD_PORT:-19898}}}}
status_url=${SANTA_JOIN_STATUS_URL:-${server_url%/}/api/agents/status}
wait_s=${SANTA_JOIN_WAIT:-30}
case $wait_s in '' | *[!0-9]*) wait_s=30 ;; esac
deadline=$(( $(date +%s) + wait_s ))
last=""
while :; do
  out=$(curl -s -m 3 --noproxy '*' -- "$status_url" 2>/dev/null || true)
  rc=0
  if [ -n "$out" ]; then
    line=$(printf '%s' "$out" | /usr/bin/python3 -c "$status_py" "$host" "$repo/templates/prompts.json") || rc=$?
    last=$line
    if [ "$rc" -eq 0 ]; then
      printf '%s\n' "$line"
      exit 0
    fi
  fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    break
  fi
  sleep 1
done
printf 'agent_bus_join.sh: agent mail not ready at %s within %ss (last: %s)\n' \
  "$status_url" "$wait_s" "${last:-no answer}" >&2
exit 1
