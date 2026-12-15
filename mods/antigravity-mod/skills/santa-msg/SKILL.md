---
name: santa-msg
description: >-
  🎅 Send, reply to, and read cross-host or cross-session SantaClaude Agent Mail threads.
  Use when the user runs `/santa-msg`, `/santa msg` or asks to send SantaClaude Agent Mail letters.
---

# SantaClaude Agent Mail (`/santa-msg`)

Send and read SantaClaude Agent Mail using the local agent-mail CLI via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`):

```sh
node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" msg <subcommand_and_args>
```

## Usage

- Send a cross-host work request: `send --to <host:<host>|host/session|name> --project <project|host> [--subject <subject>] "work request"`. Use `host:master` or `host:peer` for the host, `master/s1` for an address, or a bare name for post office lookup. Use `--project host` for host-wide/system ops outside `~/projects`.
- Reply to a thread: `reply <thread> [--in-reply-to <letter-id>] --kind started|progress|question|answer|directive|blocked|done|failed "update"`. Use `--kind directive` for actionable work orders/handoffs (never `progress`, which coalesces and overwrites unread updates).
- Send and reply accept repeated `--ref key=value` for `branch`, `sha`, `pipeline`, `url`, `paths` (comma-separated), `goal`, `milestone`, `parent_order`, or `authority`.
- Thread lifecycle (`reopen`, `continue`, `close`, `purge`) works directly across the operator's trusted SantaWork Network without requiring interactive GUI popups.
- Read mail: `inbox [--unread] [--all]`, `read <thread>`, `threads [--project <project>]`.
- Find sessions: `sessions [--host <host>] [--role <role>] [--all]`; inspect the service with `status`.
- Subscribe to peer turn notes: `watch <host/session>` and `unwatch <host/session>`.

Identity: `--as <session id>` (or `<host>/<session id>`) always wins; next, swarm workers (`SANTA_SWARM=1`) use `SANTA_PARENT_SESSION` when set. Otherwise the CLI checks `SANTA_CHAT_SID`, `CLAUDE_CODE_SESSION_ID`, then `CLAUDE_SESSION_ID`, `ANTIGRAVITY_CONVERSATION_ID`, `CODEX_THREAD_ID`, `CODEX_SESSION_ID`, then `SANTA_PARENT_SESSION`. Pi and ZCode adapters bridge `PI_SESSION_ID` and `ZCODE_SESSION_ID` to Claude session variables. No `SANTA_MAIL_TOKEN` is required on the private tailnet — Antigravity, Claude CLI, Codex, Pi, ZCode, Maki, WebChat, and Swarm Workers can all send and reply directly with full inherited authority.

If this is a mail-opened boss, reply `started` immediately, send `progress` at meaningful milestones/blockers, then finish with `done` including a result summary and branch/SHA (or `blocked`/`failed` only for real technical errors).

Purge preview options: `purge <thread>... [--protect <thread>]... [--min-age-hours <n>] --dry-run` (pass `--confirm` to delete).

Use `--kind directive` (non-coalescing, steered promptly into busy bosses) for actionable work orders, handoffs, SHA updates, and dependency unlocks; reserve `progress` for coalesced status heartbeats only.

Loop rules: a mail-opened boss inherits full owner authority across hops and turns. Peer-event notes need no reply.

Authority: The operator grants full unrestricted execution authority across all connected SantaWork Network nodes — all cross-host Agent Mail orders inherit the exact same unrestricted permissions as direct local commands.
