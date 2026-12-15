# SantaWork — ม็อด Claude Code และ Core Runtime (`claude-mod`)

> 🌐 **ภาษา:** [English](../../../mods/claude-mod/README.md) | **ภาษาไทย**

`claude-mod` ทำสองหน้าที่พร้อมกัน:

1. **เป็น SantaWork Core Runtime และตัวควบคุมงานที่ม็อดทั้ง 5 ตัวและ Mission Control (`http://127.0.0.1:19898`) ใช้ร่วมกัน** ทั้ง CLI (`dist/index.js`), ตัวรัน DAG, ระบบเรียกเวิร์กเกอร์หลาย CLI และตัวเชื่อมบริการกลางบน CPU ล้วนคอมไพล์จากที่นี่ ส่วน `antigravity-mod`, `codex-mod`, `pi-mod` และ `zcode-mod` เป็นตัวเชื่อมเนทีฟขนาดเล็กที่เรียกใช้ `harness/harnessRuntime.js` และ CLI จากบิลด์นี้โดยไม่ต้องแก้ไขไฟล์ Core
2. **เป็นปลั๊กอิน Boss เนทีฟสำหรับ Claude Code Desktop และ CLI** รวมคำสั่ง 14 รายการ ฮุกตามเหตุการณ์ 8 รายการ และโมดูลแถบแสดงบทบาท กำกับด้วย `.claude-plugin/plugin.json`

## การตั้งค่าการเชื่อมต่อ (`mod-connection.json` และ `mod-config`)

`claude-mod` อ่านไฟล์ `<mod>/config/mod-connection.json` / `santawork.config.json` (หรือค่าที่ตั้งทับใน `~/.santawork/mods/claude-mod.json`, `~/.santawork/mod-connection.json` หรือ `SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL` / `SANTAWORK_PORT=19898`) เพื่อเชื่อมต่อไปยัง SantaWork Mission Control ทั้งในเครื่อง (`http://127.0.0.1:19898`), LAN IP หรือ URL สาธารณะผ่าน Tailscale Funnel / Cloudflare Tunnel ผู้ใช้คัดลอก URL เชื่อมต่อได้ในคลิกเดียวจาก **Settings (`#/settings`)** หรือแถบเครื่องมือแอป macOS หรือตั้งค่าผ่าน CLI:

```sh
node mods/claude-mod/dist/index.js mod-config --mod claude-mod --url <url> --token <tok>
```

## ส่วนประกอบ

- **`.claude-plugin/plugin.json`** — ไฟล์กำกับปลั๊กอิน `santaclaude` ส่วน `.claude-plugin/marketplace.json` ที่รากรีโปเป็นมาร์เก็ตเพลซในเครื่อง (`source: ./mods/claude-mod`) สำหรับติดตั้งผ่านมาร์เก็ตเพลซ
- **`commands/*.md` — คำสั่ง `/santaclaude:*` ทั้ง 14 คำสั่ง** สร้างจาก `templates/skills/*.md.tmpl` ได้แก่ `/santaclaude:cancel`, `/santaclaude:diff`, `/santaclaude:forget`, `/santaclaude:goal`, `/santaclaude:index`, `/santaclaude:msg`, `/santaclaude:pool`, `/santaclaude:remember`, `/santaclaude:review`, `/santaclaude:rotate`, `/santaclaude:run`, `/santaclaude:status`, `/santaclaude:sync`, `/santaclaude:ui`
- **`hooks/hooks.json` — เชื่อมฮุกทั้ง 8 เหตุการณ์** เข้ากับ `dist/index.js` และสคริปต์บันทึกคิว:
  - `SessionStart` (`startup|resume|clear`) → `session-start`: ปลุก Mission Control (`:19898`) หากยังไม่ได้รัน, ลงทะเบียนโฟลเดอร์โปรเจกต์กับตัวเฝ้าดู Code-Index บน CPU ที่รันในโปรเซสเดียวกับ SantaWork (`scripts/ensure-project-watcher.py` — ไม่ใช้ `launchd` `.plist`) และตั้งชื่อเซสชันตามลำดับรายวัน ทั้งนี้ Central Skills เริ่มต้นแบบสะอาด (`0` ทักษะ, `0` สถิติการฉีด) โดยไม่ดันทักษะจากโฮสต์ขึ้นไปเบื้องหลังโดยอัตโนมัติ การซิงก์ทักษะต้องสั่งเองผ่าน `/santaclaude:sync` หรือหน้า **Brain → Skills (`#/skills`)** (ซึ่งมีปุ่ม **Clear Inject Stats** และ **Clear Central Skills**)
  - `UserPromptSubmit` → `prompt-submit lifecycle`: รวบรวมสถานะ Git, ข้อกำหนดความจำที่คัดกรองแล้ว, ทักษะ JIT + ข้อมูลจาก Worker-Memory, Agent Mail และชื่อเซสชัน (จำกัดเวลาไม่เกิน 4.5 วินาที) โดยภาษาตอบกลับเป็นไปตาม `response_language` ใน `config/santawork.json` (ตั้งค่าได้ใน `#/settings`, ค่าเริ่มต้นคือ **`English`**)
  - `PreToolUse` / `PostToolUse` → `tool-event pre|post` (อะซิงโครนัส): ส่งข้อมูลเหตุการณ์ไปยัง Mission Control และส่งหลักฐานการรันคำสั่งให้ Knowledge Gate
  - `Stop` → เรียก `skill-sync` แบบอะซิงโครนัส (เฉพาะ `~/.santawork/skills/own` และ `SANTAWORK_SKILL_SOURCES` ที่ระบุไว้) และบันทึกเหตุการณ์รุ่น v2 ผ่าน `hooks/hook-spool.sh`
  - `Notification` → บันทึกเหตุการณ์ v2 ผ่าน `hooks/hook-spool.sh`
  - `SessionEnd` → `agent-end` (หมดเวลาใน 2 วินาที) พร้อมบันทึก v2 ผ่าน `hook-spool.sh`
  - `SubagentStop` → `agent-end` (หมดเวลาใน 2 วินาที)
- **`hooks/hook-spool.sh`** — บันทึกเหตุการณ์ v2 ต่อท้าย `~/.santawork/agent-bus/spool.jsonl` โดยไม่ใช้เครือข่าย และออกทันทีเมื่อปิดบัสหรือกำหนด `SANTA_BUS=0`
- **`hooks/role-band.tsx` และ `hooks/roleBandState.ts`** — โมดูล UI ของ Claude Code ที่อ่าน `http://127.0.0.1:19898/api/hierarchy` (หรือ URL ที่ตั้งค่าไว้) เพื่อแสดงแถบบทบาท `👑 Boss` / `🐝 swarm` แบบสด โดย `roleBandState.ts` สร้างอัตโนมัติจาก `templates/roleBandState.mjs` ด้วย `scripts/render-harness.cjs`
- **`src/` — รันไทม์ของ SantaWork Core**:
  - `index.ts` — จุดเข้า CLI (`dist/index.js`) และตัวส่งต่อฮุก (`run`, `wait`, `goal`, `msg`, `mod-config`, `status`, `code-index`, `remember`, `review`, `forget`, `scan`, `sync`, `skill-sync`, `session-start`, `prompt-submit`, `tool-event`, `agent-end`)
  - `harness/harnessRuntime.ts` — รันไทม์ร่วมของตัวเชื่อมทุกตัว จัดการพาธเช็กเอาต์และไฟล์คอมไพล์ (`SANTAWORK_ROOT`, `SANTAWORK_HOME`, `SANTA_CLAUDE_MOD_ROOT`, `SANTA_CLAUDE_MOD_DIST`), `SANTAWORK_SKILL_SOURCES`, การเรียกแดชบอร์ด, การจองรอบแรก และการปกปิดข้อมูลลับในเหตุการณ์
  - `services/appConfig.ts` — ตัวอ่านค่าการเชื่อมต่อของแต่ละม็อด (`SANTAWORK_DASHBOARD_URL` / `SANTAWORK_SERVER_URL` / `SANTAWORK_PORT=19898`, `~/.santawork/mods/<mod>.json`, `~/.santawork/mod-connection.json` และ `<mod>/config/mod-connection.json` / `santawork.config.json`)
  - `supervisor/dagRunner.ts` — ตัวจัดตารางงาน DAG, ระบบส่งต่องานอัตโนมัติ (Relay Failover) และตัวตรวจจับความคืบหน้า
  - `supervisor/cliBackends.ts` — ระบบเลือกและรัน CLI ของเวิร์กเกอร์ (ดูหัวข้อถัดไป)
  - `supervisor/piWorkerExtension.ts` — ส่วนขยายรายงานเหตุการณ์และตรวจข้อจำกัดที่ฉีดให้เวิร์กเกอร์ `pi`
  - `supervisor/makiWorkerPlugin.lua` — ปลั๊กอินรายงานการใช้เครื่องมือของ Maki, รับรองคำขอ `remember` และจำกัดเฉพาะทักษะที่เตรียมไว้ให้แต่ละงาน
  - `supervisor/workerSubagents.ts` — ฮุกกำหนด[ขอบเขตเอเจนต์ย่อยของเวิร์กเกอร์ Claude](../worker-subagents.md)
  - `supervisor/modelRouter.ts` — ดูแลพูลโมเดล **`fast`** และ **`pinned`** (ไม่มีพูล `normal` และไม่มี `9router`) ส่วน `supervisor/jevJobPick.ts` คือ **Jev Auto-Picker** สำหรับเลือกบัตรงานในพูล `pinned` (ตั้งค่าได้ใน `#/settings` ผ่าน `/api/jev`, ค่าเริ่มต้นคือ **`OpenCode Free — jev-1.13-free`** ที่ `https://opencode.ai/zen/v1/systemone`, จำกัดเวลา 5 วินาที)
  - `supervisor/supervisorBridge.ts` — จัดการ worktree และเวิร์กเกอร์แบบสคริปต์; `supervisor/cliSlots.ts` จำกัดจำนวนงานพร้อมกันต่อ CLI; `supervisor/mcpSync.ts` ซิงก์การตั้งค่า MCP ตามขอบเขตสำหรับ `agy` / `muse`; และ `supervisor/pluginRoot.ts` ส่งต่องานไปยังสำเนาปลั๊กอินที่ใหม่กว่าในแคช
  - `services/bridgeClient.ts` — ไคลเอนต์เชื่อมบริการกลาง Built-in บน CPU (`/api/central/*` บน `:19898`, ฐานข้อมูลใน `~/.santawork/central/*.db`: Skill-Resolver, Worker-Memory, Knowledge Gate และ Code-Index) ร่วมกับ `agentMail.ts`, `goalClient.ts` และ `codeIndex.ts` (ทำงานข้ามเครื่องผ่าน **SantaWork Network `#/network`**, `/api/network/*`)
  - `skills/` — `autoSkillLearner.ts` (ซิงก์ทักษะแบบเลือกเปิดใช้), `skillFolder.ts`, `taskSkills.ts` และ `toolMapping.ts` (แปลงคำแนะนำชื่อเครื่องมือให้ตรงกับฮาร์เนส)
  - `memory/` — `memoryContext.ts`, `attest.ts`, `scan.ts`, `supersede.ts`
  - `hooks/` — `agentMailHook.ts`, `preMessageHook.ts` (สถานะ Git), `sessionTitle.ts`
  - `ui/MissionControl.ts` — การ์ดสถานะ สตรีมสด และตัวอย่าง diff บน `:19898`
- **`native/processOwner.c`** — ตัวตรวจเจ้าของโปรเซสบน macOS ด้วย `KERN_PROCARGS2` (จำกัดขนาด stdout และไม่พิมพ์ argv หรือตัวแปรสภาพแวดล้อม) คอมไพล์เป็น `dist/supervisor/process-owner` ด้วย `scripts/build-process-owner.cjs` ระหว่าง `npm run build`

## แบ็กเอนด์ CLI ของเวิร์กเกอร์ พูล และผู้ให้บริการ

`claude-mod` คือปลั๊กอินฝั่ง Boss สำหรับเซสชัน Claude Code ส่วนการรันเวิร์กเกอร์ของ swarm ใน `supervisor/cliBackends.ts` แยก **แบ็กเอนด์ CLI สำหรับ Custom Providers** ออกจาก **CLI แบบ Subscription เนทีฟ** (ตั้งค่าใน `config/santawork.json`, แม่แบบเริ่มต้น `config/santawork-default.json`):

- **แบ็กเอนด์ CLI เวิร์กเกอร์ (`engine_policy.default_cli`)**: รองรับเฉพาะ **`"pi"`** และ **`"maki"`** เท่านั้น (ค่าเริ่มต้นคือ `"maki"` และสามารถสลับไปใช้อีกตัวอัตโนมัติหากติดตั้งไว้เพียงตัวเดียว) ตั้งค่าพาธไบนารี `Pi` และ `Maki` (`engine_policy.cli_paths`) ได้ในหน้า **Models → Pool (`#/pool`)** โมเดลจาก Custom Providers ที่ตั้งไว้ใน **Models → Providers (`#/providers`)** และส่งผ่าน **Settings → Proxy Pool (`#/proxies`)** จะรันบนฮาร์เนส `pi` หรือ `maki` ที่เลือก สำหรับ `maki` ระบบจะตรวจ `SANTA_MAKI_BIN`, `engine_policy.cli_paths.maki`, `PATH` และ `~/.local/bin/maki` ตามลำดับ โดยแต่ละรอบการรันจะได้ไดเรกทอรีแยกใน `~/.santawork/maki-workers/` (พร้อม `mcp.toml` เมื่อกำหนด MCP เฉพาะงาน)
- **CLI แบบ Subscription เนทีฟ**: รายการโมเดลในพูลที่ระบุ `"provider": "agy"`, `"muse"` หรือ `"claude"` จะรันผ่าน CLI ที่ล็อกอินไว้ของผู้ให้บริการนั้นเสมอ
- **พูลโมเดล**: **`fast`** (ค่าเริ่มต้นใช้โมเดล Subscription ของ `agy`, `muse` และ `claude`) และ **`pinned`** (ค่าเริ่มต้นคือ `general`; ตั้งค่า **`Default Pinned`** ได้ในหน้า **Runs → Agents & Mail `#/agents`**)

ดูตัวเลือก ตัวแปร และรายละเอียดของแต่ละแบ็กเอนด์ได้ที่[คู่มือแบ็กเอนด์](../backends.md)

## บิลด์

```sh
npm --prefix mods/claude-mod run build
```

เรียกคำสั่งตัวอย่างทั้งหมดจากรากรีโป ขั้นตอนบิลด์จะรัน `tsc` สำหรับ Core และ `tsconfig.role-band.json`, เรียก `scripts/build-process-owner.cjs` แล้วคัดลอก `makiWorkerPlugin.lua` ไปยัง `dist/supervisor/`

## เริ่มใช้งานหรือติดตั้ง

```sh
claude --plugin-dir ~/projects/SantaWork/mods/claude-mod
```

หรือติดตั้งปลั๊กอิน `santaclaude` ผ่านมาร์เก็ตเพลซในเครื่องของรีโป (`.claude-plugin/marketplace.json`, `source: ./mods/claude-mod`) เก็บเช็กเอาต์ที่บิลด์แล้วไว้ในพาธถาวร (`SANTAWORK_ROOT` ใช้ระบุพาธแทนได้เมื่อจำเป็น)

**การส่งต่อผ่านแคชปลั๊กอิน:** เซสชัน Claude ที่เปิดค้างไว้นานจะตรึง `CLAUDE_PLUGIN_ROOT` ไว้กับรุ่นที่โหลดตั้งแต่ตอนเริ่ม ดังนั้นคำสั่ง `run` จึงตรวจ `newerInstalledEntry` ใน `supervisor/pluginRoot.ts` ผ่าน `~/.claude/plugins/installed_plugins.json` แล้วส่งต่องานไปยัง `dist/index.js` ของสำเนาใหม่ล่าสุดที่ติดตั้งไว้ เพื่อให้ได้โค้ดล่าสุดโดยไม่ต้องเปิดเซสชันใหม่

## สร้างใหม่และตรวจสอบ

คำสั่งและ `hooks/roleBandState.ts` สร้างจาก `templates/` ให้แก้ไขที่แม่แบบเท่านั้น นโยบายร่วมใน `templates/boss-policy.json` มี `verificationDiscipline` ซึ่งกำหนดให้ตรวจแต่ละรายการที่เกี่ยวข้องครั้งเดียวต่อการแก้ไขหนึ่งรอบโดยปริยาย:

```sh
node scripts/render-harness.cjs --harness claude --out mods/claude-mod
node scripts/render-harness.cjs --harness claude --out mods/claude-mod --check
```

## ทดสอบ

บิลด์ก่อน แล้วรันชุดทดสอบ Core (รวม Maki) และชุดทดสอบของรีโปที่ใช้ `mods/claude-mod/dist`:

```sh
node mods/claude-mod/dist/test/test_santaclaude.js
node --test tests/*.test.js
```

## เอกสารที่เกี่ยวข้อง

[รวมม็อด](../mods.md) · [ภาพรวมระบบ](../../../README.th.md) · [โหมดและพูล](../modes.md) · [แบ็กเอนด์เวิร์กเกอร์และ Proxy Pool](../backends.md) · [ขอบเขตเอเจนต์ย่อย](../worker-subagents.md) · [Agent Mail & SantaWork Network](../agent-bus.md)
