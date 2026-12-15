---
name: santa-pool
description: >-
  🎯 Display SantaClaude model pools (fast, pinned), active mode ticks, default job/boss, Jev status, and cooldowns.
  Use when the user runs `/santa-pool`, `/santa pool` or asks how SantaClaude swarm models are configured.
---

# SantaClaude Model Pools (`/santa-pool`)

Inspect the `fast` and `pinned` model pools, active mode ticks, default job/boss, Jev routing, and cooldowns.

## Steps

Run `pool` via `run_command` (`WaitMsBeforeAsync: 10000`, `IsDaemon: false`):

```sh
node "${SANTAWORK_ROOT:-$HOME/projects/SantaWork}/mods/claude-mod/dist/index.js" pool
```

Show the output above to the user as-is (code block), then explain in a few lines:

- the `enabled:` line is the operator's ticks (`mode_routes.enabled`); `pinned` is always enabled and `fast` can be toggled on/off. When `fast` is marked `(off)`, a fast request is remapped to `pinned` with a log line like `pool: pinned (requested fast, fast disabled)`.
- **fast** (`effort <e> (set in dashboard)`): plain round-robin — equal turns in config order, any `weight` key ignored. Effort comes from `mode_routes.fast.effort` set in the dashboard (`low` | `medium` | `high`, default `low`; spec `"effort"` is ignored there). The `◀ next` line is the model the next fast worker gets.
- **pinned** (`random per card, skips recently failed`, `effort: per task (spec), default medium`): **job cards** (`mode_routes.pinned.cards`). Each card has a label, one or more job `names` (any name in the card resolves to that card), and a list of base `models`. Each pick draws a model uniformly at random from the card while skipping recently failed (and benched) models; relays stay inside the card without repeating failed models, and list order does not matter. Set `"effort"` in a spec (`low` | `medium` | `high`, default `medium`) **only for pinned tasks**. `jev: on` means Jev picks a job **name** from the task title + first 500 prompt characters + option descriptions (via 9router `/v1/systemone` model `oc/jev-1.13-free` first, falling back to direct TypeSafe); `(default)` marks `mode_routes.pinned.default_job`, and `[default boss]` marks the `mode_routes.pinned.default_boss` card used by Agent Mail boss sessions.
- **Model IDs**: all pools store `agy` and `muse` model IDs as **base names** without an effort suffix, and reconstruct the tier at launch from the effective effort (`claude --effort <e>`, `muse --model <base> --reasoning-effort <e>`, `agy --model <base>-<e>`).
- **Not listed on purpose**: Claude models (`claude-*`, `cc/claude-*`, `anthropic/*`, `vercel/anthropic/*`) are dropped from every pool for provider `a` workers when the backend harness is Claude CLI (they run when backend harness is Pi or Maki).
- **Vercel entries**: LLM/agent/worker must never add `vercel/*` models to any pool — only the operator adds them manually in the dashboard web UI pool editor, stored with the full `vercel/<owner>/<model>` id.
- The `jev: on` line names TypeSafe, but the runner tries 9router first and only then falls back to direct TypeSafe (see above).

Do not invent a "next model" for pinned — only fast has one.
