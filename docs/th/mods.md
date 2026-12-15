# ม็อดสำหรับฮาร์เนสของ SantaWork (`mods/`)

> 🌐 **ภาษา:** [English](../../mods/README.md) | **ภาษาไทย**

SantaWork รองรับฮาร์เนส AI ทั้ง 5 แบบผ่านม็อดภายใต้ `mods/` โดยแต่ละม็อดเป็นปลั๊กอินหรือตัวเชื่อมแบบเนทีฟของฮาร์เนสนั้น ๆ และใช้ Core ที่คอมไพล์ร่วมกันใน `mods/claude-mod/dist` รวมถึงข้อความนโยบายและทักษะจากแหล่งข้อมูลกลางชุดเดียวใน `templates/` (Single Source of Truth — ห้ามแยกแก้ข้อความเฉพาะฮาร์เนส ให้แก้ไขที่ `templates/` แล้วสร้างใหม่ด้วย `scripts/render-harness.cjs`)

## ภาพรวมสถาปัตยกรรม

- **[`mods/claude-mod`](mods/claude-mod.md) — Core Runtime & Supervisor (และปลั๊กอิน Boss สำหรับ Claude Code)** ทำสองหน้าที่พร้อมกัน:
  1. **เป็น SantaWork Core Runtime และตัวควบคุมงานที่ใช้ร่วมกันทั้ง 5 ม็อดและ Mission Control (`http://127.0.0.1:19898`)** ประกอบด้วย CLI (`dist/index.js`), ตัวรัน DAG (`src/supervisor/dagRunner.ts`), ระบบเรียกเวิร์กเกอร์หลาย CLI (`src/supervisor/cliBackends.ts` — แบ็กเอนด์ฮาร์เนส **`pi`** และ **`maki`** ร่วมกับ CLI แบบ Subscription เนทีฟ `agy`, `muse` และ `claude`), และตัวเชื่อมบริการกลาง (`src/services/bridgeClient.ts` สำหรับ Worker-Memory, Knowledge Gate, Skill-Resolver และ Code-Index)
  2. **เป็นปลั๊กอิน Boss เนทีฟสำหรับ Claude Code Desktop และ CLI** มีคำสั่ง `/santaclaude:*` ครบ 14 คำสั่ง ฮุก 8 เหตุการณ์ โมดูลแถบแสดงบทบาท และไฟล์กำกับปลั๊กอิน
- **[`mods/antigravity-mod`](mods/antigravity-mod.md), [`mods/codex-mod`](mods/codex-mod.md), [`mods/pi-mod`](mods/pi-mod.md) และ [`mods/zcode-mod`](mods/zcode-mod.md) — ตัวเชื่อมฮาร์เนสเนทีฟที่ใช้ Core ร่วมกัน** แปลงเหตุการณ์จากฮุกหรือส่วนขยายของแต่ละฮาร์เนสไปเรียกโมดูลและ CLI ของ Core โดยไม่ต้องแก้ไขไฟล์ Core แม้แต่ไบต์เดียว เพิ่มเฉพาะส่วนเชื่อมต่อของฮาร์เนส ได้แก่ ตัวแปลงข้อมูลฮุก การจับคู่ชื่อเครื่องมือ ไฟล์กฎ ทักษะ 14 รายการ ไฟล์ตั้งค่าการเชื่อมต่อ และสคริปต์ติดตั้ง

### พูลโมเดล ผู้ให้บริการ แบ็กเอนด์ CLI และ Jev

- **แยกบทบาท Boss ออกจาก CLI ของเวิร์กเกอร์**: `claude-mod` (หรือม็อด Boss ตัวอื่น) ทำหน้าที่เชื่อมเซสชันโต้ตอบของ Boss เท่านั้น ไม่ได้บังคับให้เวิร์กเกอร์ใน swarm ต้องรันบน CLI เดียวกัน
- **พูลเลือกโมเดล (`config/santawork.json`, แม่แบบเริ่มต้น `config/santawork-default.json`)**:
  - **`fast`** — พูลสลับโมเดลแบบวนรอบ ค่าเริ่มต้นใช้โมเดล Subscription ของ `agy`, `muse` และ `claude`
  - **`pinned`** — พูลตามบัตรงาน (Job Card) ค่าเริ่มต้นคือ `general` (ตั้งค่า **`Default Pinned`** ได้ในหน้า **Runs → Agents & Mail `#/agents`**)
  - ไม่มีพูล `normal` และไม่มีการใช้ `9router` อีกต่อไป
- **การเลือก CLI ของเวิร์กเกอร์ (`engine_policy.default_cli`)**:
  - **แบ็กเอนด์ CLI สำหรับ Custom Providers**: รองรับเฉพาะ **`pi`** และ **`maki`** เท่านั้น (ค่าเริ่มต้นคือ `maki`) โดยตั้งพาธไบนารี `Pi` และ `Maki` (`engine_policy.cli_paths`) ได้ในหน้า **Models → Pool (`#/pool`)** โมเดลจาก Custom Providers ที่ตั้งไว้ใน **Models → Providers (`#/providers`)** และส่งผ่าน **Settings → Proxy Pool (`#/proxies`)** จะรันผ่านฮาร์เนส `pi` หรือ `maki` ที่เลือก
  - **CLI แบบ Subscription เนทีฟ**: รายการในพูลที่เป็น `agy`, `muse` และ `claude` จะรันผ่าน CLI ของผู้ให้บริการนั้นโดยตรง
  - **Jev Auto-Picker**: ตั้งค่าได้ใน **Settings (`#/settings`, `/api/jev`)** ค่าเริ่มต้นคือ **`OpenCode Free — jev-1.13-free`** (`https://opencode.ai/zen/v1/systemone`)
  - **ภาษาที่ใช้ตอบผู้ใช้ (Human Response Language)**: ตั้งค่าได้ใน **Settings (`#/settings`)** (`response_language` ค่าเริ่มต้นคือ **`English`** ไม่ได้ล็อกภาษาไทยตายตัวในพรอมต์อีกต่อไป)

ดูรายละเอียดเพิ่มเติมใน[คู่มือแบ็กเอนด์](backends.md) และ[คู่มือโหมดและพูล](modes.md)

## การตั้งค่าการเชื่อมต่อของแต่ละม็อด (`mod-connection.json` และ `mod-config`)

ม็อดทุกตัว (`antigravity-mod`, `claude-mod`, `codex-mod`, `pi-mod`, `zcode-mod`) อ่านไฟล์ตั้งค่าการเชื่อมต่อเพื่อเชื่อมกลับไปยัง SantaWork Mission Control ทั้งในเครื่อง (`http://127.0.0.1:19898` เป็นค่าเริ่มต้น), ผ่าน LAN IP หรือผ่าน URL สาธารณะของ **Tailscale Funnel** / **Cloudflare Tunnel** ผู้ใช้สามารถคัดลอก URL การเชื่อมต่อหรือคำสั่งติดตั้งได้ในคลิกเดียวจากหน้า **Settings (`#/settings`)** หรือแถบเครื่องมือของแอป macOS

จากรากรีโป ให้บิลด์ Core ก่อนตรวจสอบหรือตั้งค่าการเชื่อมต่อผ่าน CLI:

```sh
(cd mods/claude-mod && npm ci && npm run build)
node mods/claude-mod/dist/index.js mod-config
node mods/claude-mod/dist/index.js mod-config --mod all
```

ลำดับความสำคัญของการอ่านค่าการเชื่อมต่อ (ค่าแรกที่พบจะถูกนำมาใช้):

1. **ตัวแปรสภาพแวดล้อม**: `SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL` (หรือ `SANTAWORK_PORT=19898`) และ `SANTAWORK_AUTH_TOKEN`
2. **ไฟล์ตั้งค่าของผู้ใช้ใน `~/.santawork/`**: ไฟล์เฉพาะม็อด `~/.santawork/mods/<mod>.json` หรือไฟล์ใช้ร่วมกัน `~/.santawork/mod-connection.json` (`~/.santawork/mod-config.json`)
3. **ไฟล์ค่าเริ่มต้นในม็อด**: `<mod>/config/mod-connection.json` / `mods/<mod>/santawork.config.json` (`server_url`, `auth_token`, `enabled`) ซึ่งชี้ไปยัง `http://127.0.0.1:19898` โดยปริยาย

หากติดตั้งผ่านสคริปต์ สามารถส่ง `--url <url> --token <tok>` ให้ `./mods/<mod>/scripts/install-plugin.sh` ได้ทันที หรือปรับค่าแยกภายหลังด้วยคำสั่ง:

```sh
node mods/claude-mod/dist/index.js mod-config --mod claude-mod --url <url> --token <tok>
```

ควรใช้ HTTPS เมื่อเชื่อมต่อระยะไกล และไม่เก็บโทเค็นไว้ในไฟล์ที่ติดตามด้วย Git

เซิร์ฟเวอร์ SantaWork ที่เชื่อมต่ออยู่จะรัน [บริการกลาง (Central Services)](services.md) แบบ Built-in ในโปรเซสเดียวกันบน CPU (`dashboard/central/`, จัดเก็บข้อมูลใน `~/.santawork/central/*.db`) ครบทั้ง Worker-Memory + Knowledge Gate, Skill-Resolver, Code-Index + ตัวเฝ้าดูโฟลเดอร์ และ Memory Reorganizer โดยไม่ต้องใช้ `launchd` `.plist` และไม่มีการแจ้งเตือนผ่าน Telegram เครื่องที่เชื่อมกันใน **SantaWork Network (`#/network`, `/api/network/*`)** จะส่งคำขอบริการกลางไปยังเครื่องที่ได้รับเลือกเป็น **Master** โดยอัตโนมัติโดยไม่ต้องตั้งค่าบริการแยกในแต่ละม็อด

**Central Skills เริ่มต้นแบบสะอาด**: Central Skills เริ่มต้นด้วยทักษะ `0` รายการและสถิติการฉีด `0` รายการ โดยไม่มีการดันทักษะจากเครื่องโฮสต์ขึ้นไปเบื้องหลังโดยอัตโนมัติ การซิงก์ทักษะเป็นแบบเลือกเปิดใช้เองเท่านั้นผ่าน `/santa-sync` (หรือ `/santaclaude:sync` / `$santa-sync`) หรือหน้า **Brain → Skills (`#/skills`)** ซึ่งมีปุ่ม **Clear Inject Stats** และ **Clear Central Skills** ให้จัดการได้ทันที

## เปรียบเทียบม็อดทั้ง 5 ตัว

| | Claude Code | Antigravity | Codex | Pi | ZCode |
|---|---|---|---|---|---|
| **ไดเรกทอรี** | [`mods/claude-mod`](mods/claude-mod.md) | [`mods/antigravity-mod`](mods/antigravity-mod.md) | [`mods/codex-mod`](mods/codex-mod.md) | [`mods/pi-mod`](mods/pi-mod.md) | [`mods/zcode-mod`](mods/zcode-mod.md) |
| **ฮาร์เนส / ไคลเอนต์** | Claude Code Desktop & CLI | Google Antigravity | Codex CLI | Pi CLI (`pi` และ `pi --mode rpc`) | ZCode 0.17.1 |
| **คำนำหน้าคำสั่ง** | `/santaclaude:` | `/santa-` | `$santa-` | `/santa-` (และ `/skill:santa-*`) | `/santa-` |
| **ทักษะ / คำสั่ง (14)** | `commands/*.md` → `/santaclaude:<cmd>` | `skills/santa-<cmd>/SKILL.md` | `skills/santa-<cmd>/SKILL.md` | `skills/santa-<cmd>/SKILL.md` + ลงทะเบียนคำสั่ง `/santa-<cmd>` | `skills/santa-<cmd>/SKILL.md` |
| **การเชื่อมต่อเหตุการณ์** | ฮุกปลั๊กอิน 8 เหตุการณ์ใน `hooks/hooks.json` (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `Notification`, `SessionEnd`, `SubagentStop`) | ฮุกแบบ camelCase 5 เหตุการณ์ (`SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop`) ผ่าน `hooks/adapter.cjs` | ฮุก 5 เหตุการณ์ (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`) รวมจาก `hooks/hooks.template.json` เข้าใน `$CODEX_HOME/hooks.json` | ส่วนขยาย Pi 6 เหตุการณ์ใน `extensions/santaclaude/index.js` (`session_start`, `input`, `before_agent_start`, `tool_call`, `tool_execution_end`, `agent_settled`) | ลงทะเบียนฮุก 7 เหตุการณ์ใน `hooks/hooks.json`; ทำงานจริง 5 เหตุการณ์ใน 0.17.1 (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`) |
| **ส่วนติดต่อผู้ใช้** | `hooks/role-band.tsx` + สร้างอัตโนมัติ `hooks/roleBandState.ts` | Antigravity Sidecar (`sidecars/mission_control/`, สร้างอัตโนมัติ `roleBandState.mjs`) | Mission Control `:19898` | Pi `setStatus` (รองรับ RPC) + Mission Control `:19898` | Mission Control `:19898` |
| **ไฟล์กฎ** | `CLAUDE.md` (สร้างนโยบายด้วย `scripts/boss_policy.py --render-prompt`) | `rules/AGENTS.md` | `AGENTS.md` | `AGENTS.md` | `rules/AGENTS.md` |
| **คำสั่งติดตั้ง** | `claude --plugin-dir ~/projects/SantaWork/mods/claude-mod` | `sh ./mods/antigravity-mod/scripts/install-plugin.sh` | `./mods/codex-mod/scripts/install-plugin.sh` | `./mods/pi-mod/scripts/install-plugin.sh` | `./mods/zcode-mod/scripts/install-plugin.sh` |
| **คำสั่งตรวจสอบ** | `node mods/claude-mod/dist/test/test_santaclaude.js` | `node ./mods/antigravity-mod/test/test_adapter.cjs` | `node ./mods/codex-mod/test/test_adapter.cjs` | `node ./mods/pi-mod/test/test_adapter.cjs` | `node ./mods/zcode-mod/test/test_adapter.cjs` |

ทั้ง 5 ม็อดใช้รหัสคำสั่ง 14 ตัวชุดเดียวกันทั้งหมด ได้แก่ `cancel`, `diff`, `forget`, `goal`, `index`, `msg`, `pool`, `remember`, `review`, `rotate`, `run`, `status`, `sync`, `ui` ต่างกันเฉพาะคำนำหน้าและรูปแบบบรรจุไฟล์ (ไฟล์คำสั่งเนทีฟหรือโฟลเดอร์ทักษะ)

## ขั้นตอนสร้างไฟล์จากแม่แบบกลาง (SSOT)

นโยบาย คำสั่ง ทักษะ และสถานะแถบบทบาททั้งหมดสร้างจาก `templates/` หากต้องการเพิ่มฮาร์เนสใหม่ ให้เพิ่มโปรไฟล์ใน `templates/harnesses.json` แทนการแยกสำเนาข้อความ

| แม่แบบ | หน้าที่ |
|---|---|
| `templates/harnesses.json` | โปรไฟล์ฮาร์เนส: เครื่องมือ คำนำหน้าคำสั่งและทักษะ พาธไฟล์กฎ ตัวแปรเซสชัน เครื่องมือกระจายงานที่บล็อก และวิธีสั่งเริ่มหรือรองาน |
| `templates/boss-policy.json` | นโยบาย Smart Boss Mode มาตรฐาน (รวม `verificationDiscipline` ที่กำหนดให้ตรวจแต่ละรายการที่เกี่ยวข้องครั้งเดียวต่อการแก้ไขหนึ่งรอบโดยปริยาย และดึงภาษาตอบกลับตาม `response_language` ใน `config/santawork.json` ซึ่งมีค่าเริ่มต้นเป็น `English`) |
| `templates/skills/*.md.tmpl` | แม่แบบคำสั่งและทักษะร่วม 14 รายการ แบ่งส่วน frontmatter ของ Claude, คำอธิบายเมนูของ Pi และส่วน `{{command}}`, `{{skill}}`, `{{shared}}` |
| `templates/roleBandState.mjs` | ตรรกะคำนวณแถบสถานะบทบาทสำหรับ Claude และ Antigravity |

คำสั่งสร้างไฟล์และตรวจสอบความตรงกัน:

```sh
node scripts/render-harness.cjs                                                  # สร้างไฟล์ของทุกม็อดใน mods/*
node scripts/render-harness.cjs --harness claude --out mods/claude-mod --check   # ตรวจความตรงกันระดับไบต์เฉพาะ Claude
node scripts/render-harness.cjs --check                                          # ตรวจครบทั้ง 5 ม็อด (exit 0 = ตรงกันทั้งหมด)
```

`--check` เปรียบเทียบไฟล์ที่สร้างทุกไบต์และไม่อนุญาตให้มีไฟล์แปลกปลอมเกินมา (ยกเว้นไฟล์รันไทม์ที่กำหนดไว้ของแต่ละฮาร์เนส เช่น ฮุก สคริปต์ติดตั้ง ชุดทดสอบ และซอร์สของ sidecar) ส่วน `scripts/boss_policy.py` เป็นตัวสร้างนโยบายฝั่ง Python สำหรับ Dashboard Chat ซึ่งมี `tests/harness_templates.test.js` คอยตรวจให้ผลลัพธ์ตรงกันเสมอ ห้ามแก้ไฟล์ Markdown ที่สร้างอัตโนมัติ (คำสั่ง ทักษะ ไฟล์กฎ หรือ `roleBandState.*`) โดยตรง ให้แก้ที่ `templates/` แล้วสั่งสร้างใหม่

## การตั้งค่าและตัวแปรที่ใช้ร่วมกัน

| ตัวแปรหรือพาธ | ความหมาย |
|---|---|
| `SANTAWORK_ROOT` | ระบุรากรีโปให้ Core (`resolveSantaRoot`) และตัวเชื่อมทุกตัว ค่าเริ่มต้นคือเช็กเอาต์ที่มีโค้ดที่กำลังรัน (`~/projects/SantaWork`) |
| `SANTAWORK_HOME` | ไดเรกทอรีเก็บสถานะรันไทม์ (ค่าเริ่มต้น `~/.santawork/` สำหรับ `central/*.db`, `mods/*.json`, `runs/`, `sessions/` ฯลฯ) |
| `SANTAWORK_PORT` | พอร์ตของเซิร์ฟเวอร์ SantaWork Mission Control (ค่าเริ่มต้น `19898`, `http://127.0.0.1:19898`) |
| `SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL` | URL ของเซิร์ฟเวอร์ Mission Control สำหรับเชื่อมต่อในเครื่อง, LAN หรือผ่าน Tailscale Funnel / Cloudflare Tunnel |
| `SANTAWORK_SKILL_SOURCES` | ไดเรกทอรีทักษะเพิ่มเติม คั่นด้วย `:` สำหรับสแกนเมื่อผู้ใช้สั่งซิงก์ทักษะ (`/santa-sync` หรือ `#/skills`) |
| `SANTA_CLAUDE_MOD_ROOT` | ระบุตำแหน่ง `mods/claude-mod/` เมื่อโปรเซสหาเองไม่ได้ เช่น รันจากแคชปลั๊กอินหรือ symlink |
| `SANTA_CLAUDE_MOD_DIST` | ระบุตำแหน่ง Core ที่คอมไพล์แล้ว (`mods/claude-mod/dist`) |
| `SANTA_SWARM=1` | ตัวรัน DAG ตั้งให้เวิร์กเกอร์แบบไม่มีหน้าจอใน worktree ของงาน เพื่อระบุตัวตนเวิร์กเกอร์และข้ามข้อจำกัดการกระจายงานเฉพาะ Boss (ส่วน Pi จะข้ามส่วนขยาย Boss ทั้งชุด) |
| `SANTA_BUS` | `0` ปิดการส่งข้อมูลผ่าน Agent Bus / Agent Mail มิฉะนั้นจะทำงานเมื่อมี `~/.santawork/agent-bus/client.json` และเปิดใช้งานไว้ |
| `~/.santawork/boss-mode-off` | เมื่อสร้างไฟล์นี้ ทุกม็อดจะปิดนโยบาย Smart Boss Mode และข้อจำกัดการกระจายงานชั่วคราว |

## เอกสารที่เกี่ยวข้อง

| เอกสาร | เนื้อหา |
|---|---|
| [ภาพรวมระบบ](../../README.th.md) | การเริ่มต้นใช้งานและการทดสอบระบบ |
| [โหมดและพูล](modes.md) | พูลเลือกโมเดลของ swarm (`fast` / `pinned` และ Jev Auto-Picker) และโหมดการทำงานของเซสชัน |
| [แบ็กเอนด์](backends.md) | แบ็กเอนด์ CLI เวิร์กเกอร์ (`pi` / `maki`), Proxy Pool, Custom Providers และ CLI แบบ Subscription (`agy` / `muse` / `claude`) |
| [เอเจนต์ย่อย](worker-subagents.md) | การจำกัดขอบเขตเอเจนต์ย่อยในเวิร์กเกอร์ Claude |
| [Agent Mail & SantaWork Network](agent-bus.md) | ระบบรับส่ง Agent Mail ข้ามเครื่องในเครือข่าย SantaWork Network (`#/network`) |
